"""v0.7.0: `drift-check python` (upgrading Python itself)."""
import sys
import textwrap
from pathlib import Path

import pytest

from drift_check import pythoncheck
from drift_check.analyzer import ASTAnalyzer
from drift_check.models import CallSite, SignatureDefinition
from drift_check.rules import RuleEngine


def test_python_info_lists_stdlib():
    info = pythoncheck.python_info(sys.executable)
    assert info.version.startswith(f"{sys.version_info[0]}.{sys.version_info[1]}")
    if sys.version_info >= (3, 10):
        assert {"os", "json", "asyncio"} <= info.stdlib


def test_stdlib_names_fallback_for_old_python():
    current = pythoncheck.PythonInfo("py39", "3.9.0", set())  # 3.9 cannot list its stdlib
    target = pythoncheck.PythonInfo("py313", "3.13.0", {"os", "json", "_private"})
    names = pythoncheck.stdlib_names(current, target)
    assert {"os", "json", "distutils", "imp", "cgi"} <= names and "_private" not in names


def test_missing_modules():
    assert pythoncheck.missing_modules(sys.executable, ["json", "os.path", "no_such_module_xyz"]) == {"no_such_module_xyz"}


def test_module_imports_and_local_names(tmp_path):
    (tmp_path / "app.py").write_text("import json, os.path\nfrom distutils.version import LooseVersion\nfrom . import x\n")
    (tmp_path / "cgi.py").write_text("")
    (tmp_path / "src" / "mypkg").mkdir(parents=True)
    (tmp_path / "src" / "mypkg" / "__init__.py").write_text("")
    files = [tmp_path / "app.py", tmp_path / "cgi.py", tmp_path / "src" / "mypkg" / "__init__.py"]
    imports = pythoncheck.module_imports(files)
    assert set(imports) == {"json", "os.path", "distutils.version"}
    assert imports["distutils.version"] == [(str(tmp_path / "app.py"), 2)]
    assert pythoncheck.local_top_level_names(files, tmp_path) == {"app", "cgi", "mypkg"}


@pytest.mark.parametrize("filename,short,fits", [
    ("PyYAML-6.0.2-cp313-cp313-manylinux_2_17_x86_64.whl", "3.13", True),
    ("PyYAML-5.4.1-cp39-cp39-win_amd64.whl", "3.13", False),
    ("rich-13.7.0-py3-none-any.whl", "3.13", True),
    ("cryptography-43.0.0-cp39-abi3-manylinux_2_28_x86_64.whl", "3.13", True),
    ("pkg-1.0.tar.gz", "3.13", False),
])
def test_wheel_fits(filename, short, fits):
    assert pythoncheck.wheel_fits(filename, short) is fits


def test_candidate_versions_prefer_wheels_and_respect_requires_python():
    releases = {
        "5.4.1": [{"filename": "p-5.4.1-cp39-cp39-x.whl"}],
        "6.0": [{"filename": "p-6.0.tar.gz"}],                                        # source only
        "6.0.1": [{"filename": "p-6.0.1-cp312-cp312-x.whl"}],                         # no 3.13 wheel
        "6.0.2": [{"filename": "p-6.0.2-cp313-cp313-x.whl"}],
        "6.0.3": [{"filename": "p-6.0.3-cp313-cp313-x.whl", "yanked": True}],
        "7.0": [{"filename": "p-7.0-py3-none-any.whl", "requires_python": ">=3.14"}],
        "7.1rc1": [{"filename": "p-7.1rc1-py3-none-any.whl"}],
    }
    assert pythoncheck.candidate_versions(releases, "5.4.1", "3.13.1") == ["6.0.2", "6.0", "6.0.1"]


def test_failure_reason():
    out = "Resolved 1 package\n  × Failed to build `pyyaml==5.4.1`\n  ├─▶ The build backend returned an error\n"
    assert pythoncheck.failure_reason(out) == "Failed to build `pyyaml==5.4.1`"


class FakeTarget:
    def __init__(self, installable):
        self.installable = installable
        self.tried = []

    def install(self, req):
        self.tried.append(req)
        return (req in self.installable, "" if req in self.installable else "Failed to build")


def test_check_packages(monkeypatch):
    monkeypatch.setattr(pythoncheck, "pypi_release_files", lambda name: {
        "6.0.1": [{"filename": f"{name}-6.0.1-cp312-cp312-x.whl"}],
        "6.0.2": [{"filename": f"{name}-6.0.2-cp313-cp313-x.whl"}],
    })
    target = FakeTarget({"ok==1.0", "old==6.0.2"})
    info = pythoncheck.PythonInfo("t", "3.13.0", set())
    calls = {"old": [CallSite("a.py", 1, "old", "load", [], False)]}
    checked = []

    def check(name, version, cs):
        checked.append((name, version))
        return []

    results = {r.name: r for r in pythoncheck.check_packages(
        target, info, {"ok": "1.0", "old": "5.4.1", "dead": "1.0"}, lambda n: calls.get(n, []), check)}
    assert results["ok"].installs
    assert (results["old"].installs, results["old"].minimum, results["old"].calls) == (False, "6.0.2", 1)
    assert results["dead"].minimum is None
    assert checked == [("old", "6.0.2")]


# ---------- decorators and base classes ----------

def test_decorator_and_base_references(tmp_path):
    (tmp_path / "a.py").write_text(textwrap.dedent("""
        import asyncio, configparser, functools

        @asyncio.coroutine
        def old():
            yield

        @functools.lru_cache(maxsize=1)
        def cached():
            pass

        class Cfg(configparser.SafeConfigParser):
            pass
    """))
    calls = ASTAnalyzer([tmp_path / "a.py"], root=tmp_path).analyze()
    refs = sorted((c.package_name, c.method_name) for c in calls if c.kind == "reference")
    assert refs == [("asyncio", "coroutine"), ("configparser", "SafeConfigParser")]
    assert ("functools", "lru_cache", "call") in {(c.package_name, c.method_name, c.kind) for c in calls}


def test_reference_rules():
    ref = CallSite("a.py", 4, "asyncio", "coroutine", [], False, kind="reference")
    missing = SignatureDefinition("asyncio", "coroutine", [], True, False, "METHOD_NOT_FOUND")
    ok = SignatureDefinition("asyncio", "coroutine", ["func"], False)
    [f] = RuleEngine().evaluate(ref, missing, baseline=ok)
    assert f.severity == "ERROR" and "decorator or base class" in f.message
    assert RuleEngine().evaluate(ref, missing, baseline=missing) == []
    assert RuleEngine().evaluate(ref, ok) == []  # existing reference: no argument checks
