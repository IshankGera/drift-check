"""v0.8.0: user subclasses, module attribute references, factory return types, baseline-compared warnings."""
import ast
import subprocess
import sys
import textwrap
from pathlib import Path

from drift_check.analyzer import CallSiteVisitor
from drift_check.models import CallSite, SignatureDefinition
from drift_check.rules import RuleEngine
from drift_check.signatures import INLINE_WORKER, _results


def sites(src):
    v = CallSiteVisitor("app.py")
    v.visit(ast.parse(textwrap.dedent(src)))
    return [(c.kind, c.package_name, c.method_name) for c in v.call_sites if c.kind != "import"]


# ---------- user subclasses of package classes ----------

def test_classmethod_on_user_subclass_resolves_to_package_class():
    found = sites("""
        from pydantic import BaseModel
        class User(BaseModel):
            name: str
        User.parse_obj({})
    """)
    assert ("call", "pydantic", "BaseModel.parse_obj") in found


def test_instance_of_user_subclass_and_own_methods_are_skipped():
    found = sites("""
        from pydantic import BaseModel
        class User(BaseModel):
            def custom(self):
                return self.json()
        u = User(name="a")
        u.dict()
        u.custom()
    """)
    assert ("call", "pydantic", "BaseModel.dict") in found
    assert ("call", "pydantic", "BaseModel.json") in found      # self.json() inside the class
    assert not any(m.endswith("custom") for _, _, m in found)   # the user's own method
    assert not any(k == "constructor" for k, _, _ in found)     # User(...) has the user's __init__


def test_subclass_of_subclass_keeps_own_names():
    found = sites("""
        from pydantic import BaseModel
        class Base(BaseModel):
            def helper(self): ...
        class Admin(Base):
            pass
        Admin.helper()
        Admin.model_validate({})
    """)
    assert ("call", "pydantic", "BaseModel.model_validate") in found
    assert not any(m.endswith("helper") for _, _, m in found)


def test_mixed_bases_are_not_traced():
    found = sites("""
        from pydantic import BaseModel
        class Mixin: ...
        class User(Mixin, BaseModel): ...
        User.anything()
    """)
    assert not any(m.endswith("anything") for _, _, m in found)


# ---------- module attributes used without a call ----------

def test_module_attribute_references_are_recorded_once():
    found = sites("""
        import numpy as np
        x = np.array([1], dtype=np.float_)
        y = np.linalg.norm(x) + np.NaN
    """)
    assert ("reference", "numpy", "float_") in found
    assert ("reference", "numpy", "NaN") in found
    assert ("call", "numpy", "linalg.norm") in found
    # the callee is not also recorded as a reference
    assert ("reference", "numpy", "linalg.norm") not in found
    assert ("reference", "numpy", "array") not in found


def test_attribute_on_instances_and_stores_are_not_references():
    found = sites("""
        import numpy as np
        from openai import OpenAI
        client = OpenAI()
        k = client.api_key
        np.custom = 1
    """)
    assert not any(k == "reference" for k, _, _ in found)


def test_except_clause_attribute_is_reference():
    found = sites("""
        import openai
        try:
            pass
        except openai.APIError:
            pass
    """)
    assert ("reference", "openai", "APIError") in found


# ---------- factory functions ----------

def test_factory_function_return_is_tracked():
    found = sites("""
        from sqlalchemy import create_engine
        import sqlalchemy as sa
        engine = create_engine("sqlite://")
        engine.execute("x")
        sa.create_engine("x").connect()
    """)
    assert ("call", "sqlalchemy", "create_engine().execute") in found
    assert ("call", "sqlalchemy", "create_engine().connect") in found


def run_worker(tmp_path, package, method):
    out = subprocess.run([sys.executable, "-c", INLINE_WORKER, package, method],
                         capture_output=True, text=True, cwd=tmp_path)
    return _results(out.stdout)[-1]


def test_worker_follows_return_hint_and_removal_hint(tmp_path):
    pkg = tmp_path / "facsdk"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(textwrap.dedent("""
        class Engine:
            def connect(self, timeout=None): ...
        def create_engine(url) -> "Engine":
            return Engine()
        def untyped(url):
            return Engine()
        def __getattr__(name):
            if name == "float_":
                raise AttributeError("`np.float_` was removed. Use `np.float64` instead.")
            raise AttributeError(f"module 'facsdk' has no attribute '{name}'")
    """), encoding="utf-8")
    ok = run_worker(tmp_path, "facsdk", "create_engine().connect")
    assert ok["status"] == "SUCCESS" and ok["valid_parameters"] == ["timeout"]
    assert run_worker(tmp_path, "facsdk", "create_engine().execute")["status"] == "METHOD_NOT_FOUND"
    assert run_worker(tmp_path, "facsdk", "untyped().connect")["status"] == "UNRESOLVED"
    removed = run_worker(tmp_path, "facsdk", "float_")
    assert removed["status"] == "METHOD_NOT_FOUND" and "np.float64" in removed["hint"]
    assert run_worker(tmp_path, "facsdk", "nothing")["hint"] is None


def test_worker_batch_mode(tmp_path):
    out = subprocess.run([sys.executable, "-c", INLINE_WORKER, "--batch"],
                         input='[["json", "dumps"], ["json", "nope"]]',
                         capture_output=True, text=True, cwd=tmp_path)
    a, b = _results(out.stdout)
    assert a["status"] == "SUCCESS" and b["status"] == "METHOD_NOT_FOUND"


# ---------- rules ----------

def call(kind="call", kwargs=()):
    return CallSite("app.py", 1, "pkg", "fn", list(kwargs), False, kind=kind)


def test_removed_reference_reports_library_hint():
    target = SignatureDefinition("pkg", "float_", [], True, error_code="METHOD_NOT_FOUND",
                                 removal_hint="Use `np.float64` instead.")
    [f] = RuleEngine().evaluate(call("reference"), target, baseline=SignatureDefinition("pkg", "float_", []))
    assert f.severity == "ERROR" and "np.float64" in f.message


def test_uninspectable_in_both_versions_is_not_reported():
    unavailable = SignatureDefinition("pkg", "fn", [], True, error_code="SIGNATURE_UNAVAILABLE")
    assert RuleEngine.needs_baseline(call(), unavailable)
    assert RuleEngine().evaluate(call(), unavailable, baseline=unavailable) == []
    # still reported when it was inspectable today
    assert RuleEngine().evaluate(call(), unavailable, baseline=SignatureDefinition("pkg", "fn", []))


def test_unchanged_kwargs_passthrough_is_not_reported():
    open_sig = SignatureDefinition("pkg", "fn", ["url"], accepts_kwargs=True)
    assert RuleEngine().evaluate(call(kwargs=["timeout"]), open_sig, baseline=open_sig) == []
    # was an explicit parameter today, only **kwargs after: still worth a warning
    explicit = SignatureDefinition("pkg", "fn", ["url", "timeout"])
    [f] = RuleEngine().evaluate(call(kwargs=["timeout"]), open_sig, baseline=explicit)
    assert f.severity == "WARNING"


# ---------- --find-safe ----------

from drift_check.findsafe import VersionResult, newest_safe, upgrade_candidates

F = [{"filename": "x.whl"}]


def test_candidates_newest_patch_per_minor_line():
    releases = {"1.0.0": F, "1.1.0": F, "1.1.3": F, "1.2.0rc1": F, "1.2.0": F,
                "1.2.1": [{"filename": "x.whl", "yanked": True}], "2.0.0": F, "2.0.1": F, "2.1.0": F}
    assert upgrade_candidates(releases, "1.0.0", "2.0.1") == ["1.1.3", "1.2.0", "2.0.1"]
    assert upgrade_candidates(releases, "1.0.0", "2.1.0") == ["1.1.3", "1.2.0", "2.0.1", "2.1.0"]


def search(candidates, breaks_from):
    checked = []

    def check(v):
        checked.append(v)
        return VersionResult(v, candidates.index(v) >= breaks_from)
    safe, first, _ = newest_safe(candidates, check)
    return safe, first, checked


def test_newest_safe_binary_search():
    c = [f"1.{i}" for i in range(10)]
    safe, first, checked = search(c, 6)
    assert (safe, first) == ("1.5", "1.6") and len(checked) <= 5
    assert search(c, 10)[:2] == ("1.9", None)     # latest is fine: one check
    assert len(search(c, 10)[2]) == 1
    assert search(c, 0)[:2] == (None, "1.0")      # nothing newer is safe


def test_unchecked_version_counts_as_breaking():
    def check(v):
        return VersionResult(v, None if v == "3" else False)
    safe, first, _ = newest_safe(["1", "2", "3"], check)
    assert (safe, first) == ("2", "3")


# ---------- --pinned and the pre-commit environment ----------

from drift_check.cli import exact_pin


def test_exact_pin():
    assert exact_pin("numpy==2.2.0") == "2.2.0"
    assert exact_pin("==1.0") == "1.0"
    assert exact_pin("requests[socks]==2.32.3 ; python_version >= '3.8'") == "2.32.3"
    assert exact_pin("numpy>=1.26") is None
    assert exact_pin("numpy==1.*") is None
    assert exact_pin("numpy") is None


def test_own_virtualenv_does_not_hide_project_venv(tmp_path, monkeypatch):
    import os
    from drift_check.env import EnvironmentDetector
    bindir = "Scripts" if os.name == "nt" else "bin"
    exe = tmp_path / ".venv" / bindir / ("python.exe" if os.name == "nt" else "python")
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.delenv("DRIFT_CHECK_PYTHON", raising=False)
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)   # e.g. the pre-commit hook's environment
    assert EnvironmentDetector(str(tmp_path)).find_python_executable() == str(exe)
