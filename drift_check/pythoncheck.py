"""
`drift-check python --to 3.13`: what breaks in your project when you upgrade Python itself.

Three checks, all against a sandbox running the TARGET Python:
  1. Standard library modules your code imports that no longer exist (distutils, imp, cgi, ...)
  2. Standard library functions/classes your code calls that were removed or changed
     (inspect.getargspec, asyncio.coroutine, configparser.SafeConfigParser, ...)
  3. Your pinned packages: does the installed version still install on the new Python?
     If not, the oldest release that does, and whether moving to it breaks your calls.
"""
import ast
import json
import os
import subprocess
import tempfile
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from drift_check.models import CallSite, Finding
from drift_check.signatures import SandboxError, find_uv

# Modules removed from the standard library in recent versions. Only used when the current
# interpreter is older than 3.10 and cannot list its own standard library.
_REMOVED_MODULES = {
    "asynchat", "asyncore", "smtpd", "distutils", "imp",                       # 3.12
    "aifc", "audioop", "cgi", "cgitb", "chunk", "crypt", "imghdr", "mailcap",  # 3.13 (PEP 594)
    "msilib", "nis", "nntplib", "ossaudiodev", "pipes", "sndhdr", "spwd",
    "sunau", "telnetlib", "uu", "xdrlib", "lib2to3", "tkinter.tix",
}

_PY_INFO = r'''
import json, sys
names = sorted(getattr(sys, "stdlib_module_names", ()))
print(json.dumps({"version": "%d.%d.%d" % sys.version_info[:3], "stdlib": names}))
'''

_FIND_SPECS = r'''
import importlib.util, json, sys, warnings
warnings.simplefilter("ignore")
found = {}
for name in json.loads(sys.argv[1]):
    try:
        found[name] = importlib.util.find_spec(name) is not None
    except Exception:
        found[name] = False
print(json.dumps(found))
'''


# ---------------------------------------------------------------- interpreters

@dataclass
class PythonInfo:
    executable: str
    version: str
    stdlib: Set[str]

    @property
    def short(self) -> str:
        return ".".join(self.version.split(".")[:2])


def python_info(executable: str) -> PythonInfo:
    out = subprocess.run([executable, "-c", _PY_INFO], capture_output=True, text=True, timeout=60)
    data = json.loads(out.stdout.strip().splitlines()[-1])
    return PythonInfo(executable, data["version"], set(data["stdlib"]))


class TargetPython:
    """A disposable virtual environment on the target Python version (downloaded by uv if needed)."""

    def __init__(self, version: str):
        self.requested = version
        self.uv = find_uv()
        if not self.uv:
            raise SandboxError("'uv' was not found. Install it with `pip install uv` and try again.")
        self._tmp = tempfile.TemporaryDirectory(prefix="drift-check-python-")
        self.dir = Path(self._tmp.name)
        self.python = str(self.dir / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))

    def create(self) -> "TargetPython":
        proc = subprocess.run([self.uv, "venv", "--python", self.requested, str(self.dir / ".venv")],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise SandboxError(f"Could not create a Python {self.requested} environment.\n"
                               f"{(proc.stderr or proc.stdout).strip()}")
        return self

    def install(self, requirement: str) -> Tuple[bool, str]:
        """Installs one package without its dependencies. (ok, short reason on failure)."""
        proc = subprocess.run([self.uv, "pip", "install", "--python", self.python, "--no-deps", requirement],
                              capture_output=True, text=True)
        if proc.returncode == 0:
            return True, ""
        return False, failure_reason(proc.stderr or proc.stdout)

    def cleanup(self):
        try:
            self._tmp.cleanup()
        except Exception:
            pass


def failure_reason(output: str) -> str:
    """One readable line out of an installer error."""
    lines = [l.strip() for l in output.splitlines() if l.strip()]
    for needle in ("requires-python", "Requires-Python", "No solution found", "Failed to build",
                   "error:", "Because"):
        for line in lines:
            if needle in line:
                line = line.lstrip("×╰─▶ ").strip()
                return line[:160]
    return (lines[-1][:160] if lines else "installation failed")


# ---------------------------------------------------------------- standard library

def stdlib_names(current: PythonInfo, target: PythonInfo) -> Set[str]:
    names = current.stdlib | target.stdlib
    if not current.stdlib:
        names |= _REMOVED_MODULES
    return {n for n in names if not n.startswith("_") or n in ("__future__",)}


def local_top_level_names(py_files: List[Path], root: Path) -> Set[str]:
    """Top-level names of the project's own modules (a local `cgi.py` is not the stdlib cgi)."""
    names = set()
    for f in py_files:
        try:
            rel = f.resolve().relative_to(root.resolve())
        except ValueError:
            continue
        parts = rel.parts
        if parts[0] == "src" and len(parts) > 1:
            parts = parts[1:]
        names.add(parts[0][:-3] if parts[0].endswith(".py") else parts[0])
    return names


def module_imports(py_files: List[Path]) -> Dict[str, List[Tuple[str, int]]]:
    """{dotted module imported: [(file, line), ...]} for absolute imports, e.g. distutils.core."""
    found: Dict[str, List[Tuple[str, int]]] = {}
    for f in py_files:
        try:
            tree = ast.parse(f.read_text(encoding="utf-8-sig"), filename=str(f))
        except Exception:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    found.setdefault(alias.name, []).append((str(f), node.lineno))
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.setdefault(node.module, []).append((str(f), node.lineno))
    return found


def missing_modules(python_exec: str, modules: List[str]) -> Set[str]:
    if not modules:
        return set()
    out = subprocess.run([python_exec, "-c", _FIND_SPECS, json.dumps(sorted(modules))],
                         capture_output=True, text=True, timeout=120)
    found = json.loads(out.stdout.strip().splitlines()[-1])
    return {m for m, ok in found.items() if not ok}


# ---------------------------------------------------------------- packages on the new Python

@dataclass
class PackageResult:
    name: str
    installed: str
    installs: bool = True
    reason: str = ""
    minimum: Optional[str] = None      # oldest newer release that installs on the target Python
    calls: int = 0
    findings: List[Finding] = field(default_factory=list)
    note: str = ""


def pypi_release_files(name: str, timeout: float = 30.0) -> Dict[str, list]:
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/json", timeout=timeout) as resp:
            return json.loads(resp.read().decode()).get("releases", {})
    except Exception:
        return {}


def wheel_fits(filename: str, short_version: str) -> bool:
    """Whether a wheel file name looks installable on Python X.Y (any platform)."""
    if not filename.endswith(".whl"):
        return False
    tag = "cp" + short_version.replace(".", "")
    py_tags = filename[:-4].split("-")[-3:]
    python_tag, abi_tag = py_tags[0], py_tags[1]
    return (tag in python_tag.split(".") or "py3" in python_tag.split(".")
            or (abi_tag == "abi3" and python_tag.startswith("cp3")))


def candidate_versions(releases: Dict[str, list], installed: str, target: str) -> List[str]:
    """
    Newer stable releases that claim to support the target Python, oldest first. Releases with a
    wheel for the target come first, because a source-only release may still fail to build.
    """
    target_v = Version(target)
    short = ".".join(target.split(".")[:2])
    with_wheel, source_only = [], []
    for version, files in releases.items():
        try:
            v = Version(version)
            if v <= Version(installed) or v.is_prerelease or v.is_devrelease:
                continue
        except InvalidVersion:
            continue
        files = [f for f in files if not f.get("yanked")]
        if not files:
            continue
        requires = next((f.get("requires_python") for f in files if f.get("requires_python")), None)
        if requires:
            try:
                if target_v not in SpecifierSet(requires):
                    continue
            except InvalidSpecifier:
                pass
        if any(wheel_fits(f.get("filename", ""), short) for f in files):
            with_wheel.append((v, version))
        else:
            source_only.append((v, version))
    return [s for _, s in sorted(with_wheel)] + [s for _, s in sorted(source_only)]


def check_packages(target: TargetPython, target_info: PythonInfo, packages: Dict[str, str],
                   calls_for: Callable[[str], List[CallSite]],
                   check_calls: Callable[[str, str, List[CallSite]], List[Finding]],
                   max_attempts: int = 6, log=None) -> List[PackageResult]:
    """packages: {name: installed version}."""
    results = []
    for name in sorted(packages):
        installed = packages[name]
        if log:
            log(f"{name} {installed}: installing on Python {target_info.short}...")
        result = PackageResult(name, installed)
        ok, reason = target.install(f"{name}=={installed}")
        if ok:
            results.append(result)
            continue

        result.installs, result.reason = False, reason
        if log:
            log(f"{name}: looking for the oldest release that installs on Python {target_info.short}...")
        for version in candidate_versions(pypi_release_files(name), installed, target_info.version)[:max_attempts]:
            if target.install(f"{name}=={version}")[0]:
                result.minimum = version
                break

        if result.minimum:
            calls = calls_for(name)
            result.calls = len(calls)
            if calls:
                if log:
                    log(f"{name}: checking your {len(calls)} call(s) against {result.minimum}...")
                try:
                    result.findings = check_calls(name, result.minimum, calls)
                except SandboxError as e:
                    result.note = str(e).splitlines()[0] if str(e) else "could not check calls"
        results.append(result)
    return results
