import json
import os
from dataclasses import asdict
import sys
import shlex
import tempfile
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlparse

import typer
from rich.console import Console
from rich.markup import escape
from rich import box
from rich.table import Table
from packaging.utils import canonicalize_name, parse_wheel_filename, InvalidWheelFilename
from packaging.version import Version, InvalidVersion
from drift_check.env import EnvironmentDetector
from drift_check.dependencies import BaselineResolver, BaselineStatus , DependencyDeclarationResolver
from drift_check.pypi import PyPIResolver, latest_release
from drift_check.scanner import ProjectScanner
from drift_check.analyzer import ASTAnalyzer
from drift_check.signatures import SignatureResolver, SandboxError
from drift_check import cireport, importnames, probe as probe_mod, pythoncheck
from drift_check import findsafe, testrun, typecheck as typecheck_mod
from drift_check.fullenv import ProjectSandbox, project_pythonpath
from drift_check.rules import RuleEngine, suppress_consequences
from drift_check.reporter import Reporter
from drift_check.models import Finding
import importlib.metadata

app = typer.Typer()
console = Console()

# Exit codes: 0 = safe (warnings allowed), 1 = breaking changes found, 2 = tool/setup error
EXIT_BREAKING = 1
EXIT_TOOL_ERROR = 2


def normalize_name(name: str) -> str:
    return canonicalize_name(name)


def validate_local_wheel(path: str, package: str, to_version: str) -> str:
    """Ensures the wheel exists and matches the package and --to version. Returns the wheel's version."""
    if not os.path.isfile(path):
        console.print(f"[bold red]❌ Error:[/bold red] Local wheel not found: {path}")
        raise typer.Exit(code=EXIT_TOOL_ERROR)
    try:
        wheel_name, wheel_version, _, _ = parse_wheel_filename(os.path.basename(path))
    except InvalidWheelFilename:
        console.print(f"[bold red]❌ Error:[/bold red] Not a valid wheel file name: {os.path.basename(path)}")
        raise typer.Exit(code=EXIT_TOOL_ERROR)

    if wheel_name != normalize_name(package):
        console.print(
            f"[bold red]❌ Error:[/bold red] Wheel is for '{wheel_name}', but you asked to upgrade '{package}'."
        )
        raise typer.Exit(code=EXIT_TOOL_ERROR)
    try:
        matches = Version(to_version) == wheel_version
    except InvalidVersion:
        matches = False
    if not matches:
        console.print(
            f"[bold red]❌ Error:[/bold red] --to {to_version} does not match the wheel's version ({wheel_version})."
        )
        raise typer.Exit(code=EXIT_TOOL_ERROR)
    return str(wheel_version)


def version_callback(value: bool):
    if value:
        print(f"drift-check {importlib.metadata.version('py-drift-check')}")
        raise typer.Exit()
# Installed version found by establish_baseline, per package (used in reports)
BASELINE_VERSIONS = {}


def establish_baseline(package: str) -> str:
    """
    Confirms the package is declared and that the installed version matches the declaration.
    Returns the project's Python executable. Exits with code 2 otherwise.
    """
    project_python = EnvironmentDetector(".").find_python_executable()
    console.print("[dim]Verifying environment baseline...[/dim]")

    declared_specifier = DependencyDeclarationResolver(".").find(package)
    if not declared_specifier:
        console.print(
            f"[bold red]❌ Error:[/bold red] Package '{package}' is not declared in "
            f"requirements.txt, pyproject.toml or uv.lock."
        )
        raise typer.Exit(code=EXIT_TOOL_ERROR)

    baseline = BaselineResolver(project_python).resolve(package, declared_specifier)
    if baseline.status == BaselineStatus.NOT_INSTALLED:
        console.print(f"[bold red]❌ Error:[/bold red] Package '{package}' is not installed in the target environment.")
        raise typer.Exit(code=EXIT_TOOL_ERROR)
    if baseline.status == BaselineStatus.INVALID_DECLARATION:
        console.print(f"[bold red]❌ Error:[/bold red] Unparsable requirement declaration for '{package}'.")
        raise typer.Exit(code=EXIT_TOOL_ERROR)
    if baseline.status == BaselineStatus.MISMATCH:
        console.print(
            f"[bold red]❌ Error: Environment mismatch.[/bold red]\n"
            f"  Declared:  {baseline.declared_specifier}\n"
            f"  Installed: {baseline.installed_version}\n"
            f"Please sync your environment before analyzing upgrades."
        )
        raise typer.Exit(code=EXIT_TOOL_ERROR)

    console.print(f"[green]✓ Baseline established:[/green] {package} == {baseline.baseline_version}")
    BASELINE_VERSIONS[package] = baseline.baseline_version
    return project_python


def resolve_target(package: str, to_version: str, local_wheel: Optional[str]) -> str:
    """Normalizes --to against PyPI, or validates the local wheel. Returns the exact version."""
    if local_wheel:
        resolved = validate_local_wheel(local_wheel, package, to_version)
        console.print(f"\n[dim]Bypassing PyPI, using local wheel {local_wheel}...[/dim]")
    else:
        console.print(f"\n[dim]Resolving target version '{to_version}' on PyPI...[/dim]")
        if to_version.strip().lower() == "latest":
            resolved = latest_release(package)
            if not resolved:
                console.print(f"[bold red]❌ Error:[/bold red] Could not look up the latest release of "
                              f"'{package}' on PyPI. Pass --to <version>.")
                raise typer.Exit(code=EXIT_TOOL_ERROR)
        else:
            resolved = PyPIResolver(package).resolve(to_version)
    console.print(f"[green]✓ Target resolved:[/green] {resolved}")
    return resolved


def run_find_safe(package: str, target: str, project_python: str, call_sites, verbose: bool,
                  json_report: Optional[str]):
    """drift-check upgrade <pkg> --find-safe: newest release up to `target` that keeps your calls working."""
    installed = BASELINE_VERSIONS.get(package)
    releases = pythoncheck.pypi_release_files(package)
    candidates = findsafe.upgrade_candidates(releases, installed, target)
    if not candidates or Version(target) <= Version(installed):
        console.print(f"[yellow]{target} is not newer than the installed {installed}: nothing to search.[/yellow]")
        return
    console.print(f"\n[dim]{len(candidates)} release line(s) between {installed} and {target}; "
                  f"checking a few of them (binary search)...[/dim]")

    def check(version: str) -> findsafe.VersionResult:
        try:
            found = check_calls(package, version, None, project_python, call_sites, verbose)
        except SandboxError as e:
            first = str(e).splitlines()[0] if str(e) else "setup error"
            return findsafe.VersionResult(version, None, note=first)
        errors = sum(1 for f in found if f.severity == "ERROR")
        warnings = sum(1 for f in found if f.severity == "WARNING")
        return findsafe.VersionResult(version, errors > 0, errors, warnings, findings=found)

    def log(r: findsafe.VersionResult):
        if r.breaking is None:
            console.print(f"  {package} {r.version}: [yellow]not checked[/yellow] ({escape(r.note)})")
        elif r.breaking:
            console.print(f"  {package} {r.version}: [red]❌ {r.errors} breaking[/red]")
        else:
            extra = f", {r.warnings} warning(s)" if r.warnings else ""
            console.print(f"  {package} {r.version}: [green]✓ no API breaks{extra}[/green]")

    safe, first_breaking, results = findsafe.newest_safe(candidates, check, log)

    console.print()
    safe_result = next((r for r in results if r.version == safe), None)
    warn_note = ""
    if safe_result and safe_result.warnings:
        warn_note = (f" It has {safe_result.warnings} warning(s) to review (deprecations): "
                     f"run `drift-check upgrade {package} --to {safe}` to see them.")
    if safe == target:
        console.print(f"[bold green]✓ {package} {target} does not break your calls.[/bold green]"
                      + (f"[yellow]{warn_note}[/yellow]" if warn_note else
                         " [green]You can upgrade straight to it.[/green]"))
    elif safe:
        console.print(f"[bold green]✓ Newest safe upgrade: {package} {safe}[/bold green] "
                      f"[dim](from {installed}; no API breaks in your calls)[/dim]"
                      + (f"[yellow]{warn_note}[/yellow]" if warn_note else ""))
    else:
        console.print(f"[bold red]No newer release of {package} up to {target} keeps your calls working.[/bold red]")
    if first_breaking:
        console.print(f"[dim]First release line that breaks your calls: {first_breaking}. "
                      f"What to change to go past it:[/dim]")
        breaking = next((r for r in results if r.version == first_breaking), None)
        if breaking and breaking.findings:
            Reporter().generate_console_report(
                [f for f in breaking.findings if f.severity == "ERROR"], label=f"{package} {first_breaking}")
        elif breaking and breaking.breaking is None:
            console.print(f"[yellow]{first_breaking} could not be installed or checked: {escape(breaking.note)}[/yellow]")

    if json_report:
        data = {
            "package": package, "installed": installed, "target": target,
            "newest_safe": safe, "first_breaking": first_breaking,
            "checked": [{"version": r.version, "breaking": r.breaking, "errors": r.errors,
                         "warnings": r.warnings, "note": r.note} for r in results],
            "findings": [asdict(f) for r in results if r.version == first_breaking for f in r.findings],
        }
        with open(json_report, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        console.print(f"[dim]JSON report saved to {json_report}[/dim]")

    if not safe:
        raise typer.Exit(code=EXIT_BREAKING)


def exact_pin(spec: str) -> Optional[str]:
    """'numpy==1.2.3' / '==1.2.3' -> '1.2.3'; None for ranges, wildcards and unpinned."""
    from packaging.requirements import InvalidRequirement, Requirement
    text = (spec or "").strip()
    if text[:1] in "=<>!~":
        text = "x" + text
    try:
        specifiers = list(Requirement(text).specifier)
    except InvalidRequirement:
        return None
    if len(specifiers) == 1 and specifiers[0].operator in ("==", "===") \
            and "*" not in specifiers[0].version:
        return specifiers[0].version
    return None


def import_fallback(package: str) -> str:
    return importnames.fallback_name(package)


def collect_call_sites(package: str, project_python: str):
    """(import names of the package, calls/imports into it found in this project)."""
    modules = importnames.import_names(project_python, package)
    py_files, _ = ProjectScanner(".").scan()
    wanted = set(modules)
    calls = [c for c in ASTAnalyzer(py_files, root=Path(".")).analyze() if c.package_name in wanted]
    return modules, calls


def check_calls(package: str, version: str, local_wheel: Optional[str], project_python: str,
                call_sites, verbose: bool = False, sandbox_python: Optional[str] = None):
    """Builds the target sandbox and evaluates every call site. Raises SandboxError."""
    sig_resolver = SignatureResolver(
        project_python_exec=project_python,
        target_version=version,
        package_to_sandbox=package,
        local_wheel=local_wheel,
        verbose=verbose,
        sandbox_python=sandbox_python,
    )
    rule_engine = RuleEngine()
    findings = []
    # One interpreter run for all lookups in the target version, and one in today's version
    sig_resolver.prefetch("target", [(c.package_name, c.method_name) for c in call_sites])
    sig_resolver.prefetch("baseline", [
        (c.package_name, c.method_name) for c in call_sites
        if RuleEngine.needs_baseline(c, sig_resolver.resolve(c.package_name, c.method_name))
    ])
    for call in call_sites:
        sig = sig_resolver.resolve(call.package_name, call.method_name)
        baseline = None
        # Compare with the installed version only when the target shows a problem
        if RuleEngine.needs_baseline(call, sig):
            baseline = sig_resolver.resolve_baseline(call.package_name, call.method_name)
        findings.extend(rule_engine.evaluate(call, sig, baseline))
    return suppress_consequences(findings)


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=version_callback,
        is_eager=True,
        help="Show the installed Drift Check version."
    )
):
    """Drift Check: catch breaking API changes before you upgrade (upgrade) or deploy (probe)."""
    pass

@app.command()
def upgrade(
    package: str = typer.Argument(..., help="The package to analyze (e.g., openai)"),
    to_version: str = typer.Option(
        "latest",
        "--to",
        help="Target version to check against (e.g. 2.0). Default: the latest release."
    ),
    find_safe: bool = typer.Option(
        False,
        "--find-safe",
        help="Find the newest version up to --to that does not break your calls."
    ),
    local_wheel: str = typer.Option(
        None,
        "--local-wheel",
        help="Local wheel to use instead of downloading the target package from PyPI"
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="Show detailed diagnostic information."
    ),
    json_report: str = typer.Option(
        None, "--json-report", help="Also write the findings to this JSON file (for CI)."
    ),
    sarif: str = typer.Option(
        None, "--sarif", help="Also write a SARIF file, for GitHub code scanning."
    ),
):
    """
    Check your code against a future version of a package, before you upgrade.

    Flags methods and keyword arguments your code uses that no longer exist in the target version.
    """
    console.print(f"[bold blue]Starting Upgrade Analysis for {package} -> {to_version}...[/bold blue]")
    
    project_python = establish_baseline(package)

    console.print("[dim]Scanning codebase for API calls...[/dim]")
    modules, call_sites = collect_call_sites(package, project_python)
    public = [m for m in modules if not m.startswith("_")]
    if public and public != [import_fallback(package)]:
        console.print(f"[dim]'{package}' is imported as: {', '.join(public)}[/dim]")

    if not call_sites:
        console.print(f"[green]✓ No calls to '{package}' found in this project. Nothing to check.[/green]")
        Reporter().report([], json_path=json_report, sarif_path=sarif, quiet=True,
                          meta={"package": package, "from": BASELINE_VERSIONS.get(package), "to": to_version})
        return

    resolved_target = resolve_target(package, to_version, local_wheel)

    if find_safe:
        if local_wheel:
            console.print("[bold red]❌ Error:[/bold red] --find-safe checks releases from PyPI; "
                          "it cannot be combined with --local-wheel.")
            raise typer.Exit(code=EXIT_TOOL_ERROR)
        run_find_safe(package, resolved_target, project_python, call_sites, verbose, json_report)
        return

    console.print(f"\n[dim]Building isolated sandbox for {package}=={resolved_target}...[/dim]")
    n_imports = sum(1 for c in call_sites if c.kind == "import")
    console.print(f"[dim]Checking {len(call_sites) - n_imports} call(s) and {n_imports} import(s)...[/dim]")
    try:
        all_findings = check_calls(package, resolved_target, local_wheel, project_python, call_sites, verbose)
    except SandboxError as e:
        console.print(f"[bold red]❌ Error:[/bold red] {e}")
        raise typer.Exit(code=EXIT_TOOL_ERROR)

    # 6. Report Generation
    Reporter().report(all_findings, json_path=json_report, sarif_path=sarif,
                      meta={"package": package, "from": BASELINE_VERSIONS.get(package), "to": resolved_target})
    
    # 7. CI/CD Exit Code Enforcement
    has_breaking_changes = any(f.severity == "ERROR" for f in all_findings)
    if has_breaking_changes:
        console.print("\n[bold red]Build Failed:[/bold red] Incompatible API calls detected in target version.")
        raise typer.Exit(code=EXIT_BREAKING)

@app.command()
def outdated(
    only: List[str] = typer.Option(
        None, "--only", help="Only check these packages (repeat the option for several)."
    ),
    details: bool = typer.Option(False, "--details", help="Also print every finding for each package."),
    pinned: bool = typer.Option(
        False, "--pinned",
        help="Check the versions pinned in your requirements (==) that are newer than what is "
             "installed, instead of the latest releases. For pre-commit hooks and pin-bump PRs."
    ),
    json_report: str = typer.Option(
        None, "--json-report", help="Also write all findings to this JSON file (for CI)."
    ),
    sarif: str = typer.Option(
        None, "--sarif", help="Also write a SARIF file, for GitHub code scanning."
    ),
):
    """
    Check every outdated dependency at once: which upgrades are safe for your code, and which break it.

    For each declared dependency with a newer release on PyPI, runs the same check as `upgrade`
    against the latest version and prints one summary table. With --pinned, checks the pins you
    raised in requirements files against the versions still installed.
    """
    console.print("[bold blue]Checking your " + ("raised pins" if pinned else "outdated dependencies")
                  + "...[/bold blue]")
    project_python = EnvironmentDetector(".").find_python_executable()
    declared = DependencyDeclarationResolver(".").declared()
    if only:
        wanted = {normalize_name(o) for o in only}
        declared = {name: spec for name, spec in declared.items() if normalize_name(name) in wanted}
    if not declared:
        console.print("[bold red]❌ Error:[/bold red] No dependencies found in requirements.txt or pyproject.toml.")
        raise typer.Exit(code=EXIT_TOOL_ERROR)

    py_files, _ = ProjectScanner(".").scan()
    all_calls = ASTAnalyzer(py_files, root=Path(".")).analyze()
    baseline_resolver = BaselineResolver(project_python)

    rows, all_findings, per_package = [], [], {}
    up_to_date = 0
    for name in sorted(declared):
        spec = declared[name]
        if pinned:
            pin = exact_pin(spec)
            installed = baseline_resolver.get_installed_version(name) if pin else None
            if not pin or not installed:
                if pin:
                    rows.append((name, "-", pin, "-", "[yellow]skipped: not installed[/yellow]"))
                continue
            try:
                raised = Version(pin) > Version(installed)
            except InvalidVersion:
                raised = False
            if not raised:
                up_to_date += 1
                continue
            latest = pin
        else:
            with console.status(f"[dim]{name}: looking up versions...[/dim]"):
                baseline = baseline_resolver.resolve(name, spec)
                installed = baseline.installed_version
                if baseline.status == BaselineStatus.NOT_INSTALLED:
                    rows.append((name, "-", "-", "-", "[yellow]skipped: not installed[/yellow]"))
                    continue
                if baseline.status != BaselineStatus.MATCH:
                    rows.append((name, installed or "-", "-", "-",
                                 "[yellow]skipped: installed version does not match the declaration[/yellow]"))
                    continue
                latest = latest_release(name)
        if latest is None:
            rows.append((name, installed, "?", "-", "[yellow]skipped: PyPI lookup failed[/yellow]"))
            continue
        try:
            newer = Version(latest) > Version(installed)
        except InvalidVersion:
            newer = latest != installed
        if not newer:
            up_to_date += 1
            continue

        modules = set(importnames.import_names(project_python, name))
        calls = [c for c in all_calls if c.package_name in modules]
        if not calls:
            rows.append((name, installed, latest, "0", "[green]✓ not used in your code[/green]"))
            continue

        with console.status(f"[dim]{name}: checking {len(calls)} call(s) against {latest}...[/dim]"):
            try:
                findings = check_calls(name, latest, None, project_python, calls)
            except SandboxError as e:
                first_line = str(e).splitlines()[0] if str(e) else "sandbox failed"
                rows.append((name, installed, latest, str(len(calls)), f"[yellow]skipped: {escape(first_line)}[/yellow]"))
                continue
        errors = sum(1 for f in findings if f.severity == "ERROR")
        warnings = sum(1 for f in findings if f.severity == "WARNING")
        if errors:
            result = f"[bold red]❌ {errors} breaking[/bold red]" + (f", {warnings} warning(s)" if warnings else "")
        elif warnings:
            result = f"[yellow]⚠ no API breaks, {warnings} warning(s)[/yellow]"
        else:
            result = "[green]✓ no API breaks[/green]"
        rows.append((name, installed, latest, str(len(calls)), result))
        per_package[name] = findings
        all_findings.extend(findings)

    table = Table(box=box.ROUNDED, title="Raised pins" if pinned else "Outdated dependencies",
                  header_style="bold magenta")
    for column in ("Package", "Installed", "Pinned" if pinned else "Latest", "Calls", "Result"):
        table.add_column(column)
    for row in rows:
        table.add_row(*[str(c) if c.startswith("[") else escape(str(c)) for c in row])
    if rows:
        console.print(table)
    if pinned:
        if not rows:
            console.print("[green]✓ No pin is newer than the installed version: nothing to check.[/green]")
    else:
        console.print(f"[dim]{up_to_date} dependenc{'y is' if up_to_date == 1 else 'ies are'} "
                      f"already up to date.[/dim]")

    if details:
        for name, findings in per_package.items():
            if findings:
                console.print(f"\n[bold]{escape(name)}[/bold]")
                Reporter().generate_console_report(findings, label=f"{name} upgrade")

    Reporter().report(all_findings, label="Outdated check", json_path=json_report, sarif_path=sarif, quiet=True)
    if any(f.severity == "ERROR" for f in all_findings):
        console.print("\n[bold red]Some upgrades break your code.[/bold red] Run with --details to see where, "
                      "or `drift-check upgrade <package> --find-safe` for the newest version that works.")
        raise typer.Exit(code=EXIT_BREAKING)


@app.command()
def probe(
    model: str = typer.Option(
        None, "--model", "-m",
        help="Model to test. Overrides model= literals in the code (needed when the model comes from config)."
    ),
    base_url: str = typer.Option(
        None, "--base-url",
        help="OpenAI-compatible API base URL. Defaults to $OPENAI_BASE_URL or https://api.openai.com/v1."
    ),
    api_key_env: str = typer.Option(
        "OPENAI_API_KEY", "--api-key-env",
        help="Name of the environment variable holding the API key."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the requests that would be sent, without sending anything."
    ),
    max_requests: int = typer.Option(
        20, "--max-requests", help="Safety cap on the number of unique requests sent."
    ),
    json_report: str = typer.Option(
        None, "--json-report", help="Also write the findings to this JSON file (for CI)."
    ),
    sarif: str = typer.Option(
        None, "--sarif", help="Also write a SARIF file, for GitHub code scanning."
    ),
    offline: bool = typer.Option(
        False, "--offline", help="Check against built-in rules for known server changes. No API key, nothing sent."
    ),
    rules: str = typer.Option(
        None, "--rules", help="Extra rules file (JSON) for --offline, in the same format as the built-in rules."
    ),
):
    """
    Check your chat.completions.create() calls against the LIVE server (or known rules with --offline).

    Sends one tiny request per unique (model, parameters) combination, directly from
    this machine to the provider, using your own API key. Catches server-side rejections
    the Python SDK cannot see, e.g. 'max_tokens' not supported -> use 'max_completion_tokens'.
    """
    base_url = base_url or os.environ.get("OPENAI_BASE_URL") or probe_mod.DEFAULT_BASE_URL
    host = urlparse(base_url).netloc or base_url

    console.print("[bold blue]Probing OpenAI-compatible calls against the live server...[/bold blue]")
    console.print("[dim]Scanning codebase for chat.completions.create() calls...[/dim]")
    py_files, _ = ProjectScanner(".").scan()
    call_sites = ASTAnalyzer(py_files, root=Path(".")).analyze()

    if offline:
        try:
            rule_list = probe_mod.load_rules(rules)
        except (OSError, ValueError, KeyError) as e:
            console.print(f"[bold red]❌ Error:[/bold red] Could not load rules: {e}")
            raise typer.Exit(code=EXIT_TOOL_ERROR)
        findings = probe_mod.offline_findings(call_sites, rule_list, model_override=model)
        console.print(f"[dim]Checked against {len(rule_list)} offline rule(s). Nothing was sent.[/dim]")
        Reporter().report(findings, label="Offline rule check", json_path=json_report, sarif_path=sarif)
        if any(f.severity == "ERROR" for f in findings):
            console.print("\n[bold red]Build Failed:[/bold red] Calls match known server-side rejections.")
            raise typer.Exit(code=EXIT_BREAKING)
        return

    cases, unprobeable = probe_mod.build_cases(call_sites, model_override=model)

    findings = [
        probe_mod.Finding("WARNING", c.file_path, c.line_number, c.package_name, c.method_name, reason)
        for c, reason in unprobeable
    ]

    if not cases:
        reporter = Reporter()
        if findings:
            reporter.report(findings, label="Server probe", json_path=json_report, sarif_path=sarif)
        else:
            console.print("[green]✓ No chat.completions.create() calls found. Nothing to probe.[/green]")
        return

    if len(cases) > max_requests:
        console.print(
            f"[bold red]❌ Error:[/bold red] {len(cases)} unique requests needed, above --max-requests {max_requests}."
        )
        raise typer.Exit(code=EXIT_TOOL_ERROR)

    if dry_run:
        console.print(f"\n[bold]Dry run:[/bold] {len(cases)} request(s) would be sent to {host}\n")
        for case in cases:
            sites = ", ".join(f"{Path(c.file_path).name}:{c.line_number}" for c in case.call_sites)
            console.print(f"  • model={case.model} params={case.params}  [dim]({sites})[/dim]")
            if case.skipped_params:
                console.print(f"    [yellow]not probed (no literal value):[/yellow] {', '.join(case.skipped_params)}")
        return

    api_key = os.environ.get(api_key_env)
    if not api_key:
        console.print(
            f"[bold red]❌ Error:[/bold red] ${api_key_env} is not set. "
            f"Set it, point --api-key-env at the variable holding your key, "
            f"or use --offline to check known rules without a key."
        )
        raise typer.Exit(code=EXIT_TOOL_ERROR)

    console.print(f"[dim]Sending {len(cases)} minimal request(s) to {host} with your API key...[/dim]")
    for case in cases:
        for sent_case, result in probe_mod.run_case(base_url, api_key, case):
            if result.status == "AUTH_ERROR":
                console.print(
                    f"[bold red]❌ Error:[/bold red] {host} rejected your API key "
                    f"(HTTP {result.http_status}): {result.message}"
                )
                raise typer.Exit(code=EXIT_TOOL_ERROR)
            if result.status == "NETWORK_ERROR":
                console.print(f"[bold red]❌ Error:[/bold red] Could not reach {host}: {result.message}")
                raise typer.Exit(code=EXIT_TOOL_ERROR)
            findings.extend(probe_mod.findings_for(sent_case, result))

    Reporter().report(findings, label="Server probe", json_path=json_report, sarif_path=sarif)
    if any(f.severity == "ERROR" for f in findings):
        console.print("\n[bold red]Build Failed:[/bold red] The server rejects calls made by this code.")
        raise typer.Exit(code=EXIT_BREAKING)


@app.command()
def typecheck(
    package: str = typer.Argument(..., help="The package to analyze (e.g., pydantic)"),
    to_version: str = typer.Option(..., "--to", help="Target version to check against"),
    local_wheel: str = typer.Option(None, "--local-wheel", help="Local wheel to use instead of PyPI"),
    json_report: str = typer.Option(None, "--json-report", help="Also write the findings to this JSON file."),
    sarif: str = typer.Option(
        None, "--sarif", help="Also write a SARIF file, for GitHub code scanning."
    ),
):
    """
    Type-check your project before and after the upgrade, and report only NEW type errors.

    Catches what the call-site check cannot see, such as methods on your own subclasses of the
    package's classes. Needs your project's dependencies installed (they are copied to a sandbox).
    """
    console.print(f"[bold blue]Type-check diff for {package} -> {to_version}...[/bold blue]")
    project_python = establish_baseline(package)
    resolved_target = resolve_target(package, to_version, local_wheel)

    console.print("\n[dim]Building a sandbox with your project's packages and the new version "
                  "(this can take a minute)...[/dim]")
    sandbox = None
    try:
        sandbox = ProjectSandbox(project_python, package, resolved_target, local_wheel).build()
        findings = typecheck_mod.check(sandbox.uv, project_python, sandbox.python, Path(".").resolve(), package,
                                       log=lambda m: console.print(f"[dim]{m}[/dim]"))
    except (SandboxError, typecheck_mod.TypeCheckError) as e:
        console.print(f"[bold red]❌ Error:[/bold red] {e}")
        raise typer.Exit(code=EXIT_TOOL_ERROR)
    finally:
        if sandbox:
            sandbox.cleanup()

    Reporter().report(findings, label="Type-check diff", json_path=json_report, sarif_path=sarif)
    if any(f.severity == "ERROR" for f in findings):
        console.print("\n[bold red]Build Failed:[/bold red] The upgrade introduces new type errors.")
        raise typer.Exit(code=EXIT_BREAKING)


@app.command("test")
def test_command(
    package: str = typer.Argument(..., help="The package to analyze (e.g., openai)"),
    to_version: str = typer.Option(..., "--to", help="Target version to check against"),
    local_wheel: str = typer.Option(None, "--local-wheel", help="Local wheel to use instead of PyPI"),
    pytest_args: str = typer.Option("", "--pytest-args", help='Extra pytest arguments, e.g. "tests/unit -x"'),
    coverage_risk: bool = typer.Option(
        True, "--coverage-risk/--no-coverage-risk",
        help="Also list calls into the package that no test runs."
    ),
    json_report: str = typer.Option(None, "--json-report", help="Also write the findings to this JSON file."),
    sarif: str = typer.Option(
        None, "--sarif", help="Also write a SARIF file, for GitHub code scanning."
    ),
):
    """
    Run your tests with the upgraded package and compare with today.

    Reports tests that start failing, new deprecation warnings, and calls into the package
    that no test executes (where a break would go unnoticed).
    """
    console.print(f"[bold blue]Test run for {package} -> {to_version}...[/bold blue]")
    project_python = establish_baseline(package)
    resolved_target = resolve_target(package, to_version, local_wheel)
    root = Path(".").resolve()
    pythonpath = project_pythonpath(root)
    args = shlex.split(pytest_args)

    baseline_run = None
    if testrun.has_pytest(project_python):
        console.print("\n[dim]Running your tests with your current versions...[/dim]")
        baseline_run = testrun.run_pytest(project_python, root, pythonpath, args)
    else:
        console.print("\n[yellow]pytest is not installed in your environment, so there is no baseline run. "
                      "Failures are reported without checking whether they also fail today.[/yellow]")

    console.print("[dim]Building a sandbox with your project's packages and the new version...[/dim]")
    sandbox = None
    try:
        extras = ["pytest", "coverage"] if coverage_risk else ["pytest"]
        sandbox = ProjectSandbox(project_python, package, resolved_target, local_wheel, extras).build()
        console.print("[dim]Running your tests with the upgraded version...[/dim]")
        with tempfile.TemporaryDirectory(prefix="drift-check-cov-") as tmp:
            cov_file = Path(tmp) / ".coverage" if coverage_risk else None
            target_run = testrun.run_pytest(sandbox.python, root, pythonpath, args, coverage_file=cov_file)
            executed = testrun.coverage_json(sandbox.python, cov_file, root) if coverage_risk else None
    except SandboxError as e:
        console.print(f"[bold red]❌ Error:[/bold red] {e}")
        raise typer.Exit(code=EXIT_TOOL_ERROR)
    finally:
        if sandbox:
            sandbox.cleanup()

    if not target_run.ran:
        console.print("[bold red]❌ Error:[/bold red] pytest did not run in the sandbox.\n" + target_run.output)
        raise typer.Exit(code=EXIT_TOOL_ERROR)

    call_sites = []
    if coverage_risk:
        _, call_sites = collect_call_sites(package, project_python)

    console.print(f"[dim]{target_run.total} test(s) run with the upgraded version"
                  + (f", {baseline_run.total} with your current version." if baseline_run else ".") + "[/dim]")
    findings = testrun.build_findings(package, baseline_run, target_run, root, call_sites, executed)
    Reporter().report(findings, label="Test run", json_path=json_report, sarif_path=sarif)
    if any(f.severity == "ERROR" for f in findings):
        console.print("\n[bold red]Build Failed:[/bold red] Tests break with the upgraded version.")
        raise typer.Exit(code=EXIT_BREAKING)


def _configure_streams():
    """
    Windows consoles and CI logs are often not UTF-8 (cp1252). Printing ✓/❌ there would
    crash, so unsupported characters are replaced instead.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def run():
    """Console entry point: like app(), but an unexpected crash exits 2 (tool error), never 1."""
    _configure_streams()
    try:
        app()
    except SystemExit:
        raise
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception:
        import traceback
        traceback.print_exc()
        print("\ndrift-check crashed (this is a bug in drift-check, not in your code). "
              "Please report it at https://github.com/IshankGera/drift-check/issues", file=sys.stderr)
        sys.exit(EXIT_TOOL_ERROR)


@app.command("python")
def python_command(
    to: str = typer.Option(..., "--to", help="Python version to upgrade to, e.g. 3.13"),
    skip_packages: bool = typer.Option(
        False, "--skip-packages", help="Only check your code against the standard library (faster)."
    ),
    json_report: str = typer.Option(
        None, "--json-report", help="Also write the findings to this JSON file (for CI)."
    ),
    sarif: str = typer.Option(
        None, "--sarif", help="Also write a SARIF file, for GitHub code scanning."
    ),
):
    """
    Check what breaks when you upgrade Python itself.

    Finds standard library modules and functions your code uses that the new Python removed,
    and pinned packages that no longer install on it (with the oldest release that does, and
    whether moving to it breaks your calls).
    """
    project_python = EnvironmentDetector(".").find_python_executable()
    current = pythoncheck.python_info(project_python)
    console.print(f"[bold blue]Python upgrade check: {current.version} -> {to}...[/bold blue]")

    target = pythoncheck.TargetPython(to)
    try:
        with console.status(f"[dim]Creating a Python {to} sandbox (uv downloads it if needed)...[/dim]"):
            target.create()
        target_info = pythoncheck.python_info(target.python)
        console.print(f"[green]✓ Sandbox ready:[/green] Python {target_info.version}")
        if Version(target_info.version) <= Version(current.version):
            console.print(f"[yellow]Note: Python {target_info.version} is not newer than your current "
                          f"{current.version}.[/yellow]")

        root = Path(".").resolve()
        py_files, _ = ProjectScanner(".").scan()
        stdlib = pythoncheck.stdlib_names(current, target_info) - pythoncheck.local_top_level_names(py_files, root)
        findings = []

        # 1. Removed standard library modules
        imports = pythoncheck.module_imports(py_files)
        used = [m for m in imports if m.split(".")[0] in stdlib]
        with console.status("[dim]Checking standard library modules...[/dim]"):
            removed = pythoncheck.missing_modules(target.python, used) - pythoncheck.missing_modules(project_python, used)
        for module in sorted(removed):
            for file_path, line in imports[module]:
                findings.append(Finding("ERROR", file_path, line, module.split(".")[0], module,
                                        f"Module '{module}' is not available in Python {target_info.short} "
                                        f"(it is in {current.short} today).", kind="import"))
        removed_tops = {m.split(".")[0] for m in removed if "." not in m}

        # 2. Removed or changed standard library functions
        all_calls = ASTAnalyzer(py_files, root=Path(".")).analyze()
        std_calls = [c for c in all_calls if c.package_name in stdlib and c.package_name not in removed_tops]
        resolver = SignatureResolver(project_python_exec=project_python)
        engine = RuleEngine()
        std_findings = []
        with console.status(f"[dim]Checking {len(std_calls)} standard library call(s)...[/dim]"):
            resolver.prefetch_in(target.python, [(c.package_name, c.method_name) for c in std_calls])
            resolver.prefetch_in(project_python, [
                (c.package_name, c.method_name) for c in std_calls
                if RuleEngine.needs_baseline(c, resolver.resolve_in(target.python, c.package_name, c.method_name))
            ])
            for call in std_calls:
                sig = resolver.resolve_in(target.python, call.package_name, call.method_name)
                baseline = resolver.resolve_in(project_python, call.package_name, call.method_name) \
                    if RuleEngine.needs_baseline(call, sig) else None
                std_findings.extend(f for f in engine.evaluate(call, sig, baseline)
                                    if f.severity == "ERROR" or f.message.startswith("Deprecated"))
        findings.extend(suppress_consequences(std_findings))

        # 3. Pinned packages on the new Python
        package_results = []
        if not skip_packages:
            declared = DependencyDeclarationResolver(".").declared()
            installed = {}
            baseline_resolver = BaselineResolver(project_python)
            for name in declared:
                version = baseline_resolver.get_installed_version(name)
                if version:
                    installed[name] = version

            def calls_for(name):
                modules = set(importnames.import_names(project_python, name))
                return [c for c in all_calls if c.package_name in modules]

            def run_check(name, version, calls):
                return check_calls(name, version, None, project_python, calls, sandbox_python=to)

            with console.status("[dim]Checking your packages...[/dim]") as status:
                package_results = pythoncheck.check_packages(
                    target, target_info, installed, calls_for, run_check,
                    log=lambda m: status.update(f"[dim]{escape(m)}[/dim]"))

            req_file = "requirements.txt" if Path("requirements.txt").exists() else "pyproject.toml"
            for r in package_results:
                if r.installs:
                    continue
                if r.minimum is None:
                    findings.append(Finding("ERROR", str(root / req_file), 1, r.name, r.name,
                                            f"{r.name} {r.installed} does not install on Python {target_info.short} "
                                            f"({r.reason}), and no newer release was found that does."))
                else:
                    findings.append(Finding("WARNING", str(root / req_file), 1, r.name, r.name,
                                            f"{r.name} {r.installed} does not install on Python {target_info.short} "
                                            f"({r.reason}). Oldest release that does: {r.minimum}."))
                    findings.extend(r.findings)
    except SandboxError as e:
        console.print(f"[bold red]❌ Error:[/bold red] {e}")
        raise typer.Exit(code=EXIT_TOOL_ERROR)
    finally:
        target.cleanup()

    # Summary
    if package_results:
        table = Table(box=box.ROUNDED, title=f"Your packages on Python {target_info.short}", header_style="bold magenta")
        for column in ("Package", "Installed", f"On Python {target_info.short}", "Your code"):
            table.add_column(column)
        for r in package_results:
            if r.installs:
                row = ("[green]✓ installs[/green]", "-")
            elif r.minimum:
                errors = sum(1 for f in r.findings if f.severity == "ERROR")
                code = (f"[bold red]❌ {errors} breaking at {r.minimum}[/bold red]" if errors
                        else ("[green]✓ no API breaks[/green]" if r.calls else "[green]✓ not used[/green]"))
                if r.note:
                    code = f"[yellow]not checked: {escape(r.note)}[/yellow]"
                row = (f"[yellow]⚠ needs ≥ {r.minimum}[/yellow]", code)
            else:
                row = ("[bold red]❌ no release installs[/bold red]", "-")
            table.add_row(escape(r.name), escape(r.installed), *row)
        console.print(table)

    Reporter().report(findings, label=f"Python {current.short} -> {target_info.short} check",
                      json_path=json_report, sarif_path=sarif)
    if any(f.severity == "ERROR" for f in findings):
        console.print(f"\n[bold red]Build Failed:[/bold red] Your project is not ready for Python {target_info.short}.")
        raise typer.Exit(code=EXIT_BREAKING)


@app.command("ci-report", hidden=True)
def ci_report(
    results: Path = typer.Argument(..., help="File with one 'package<TAB>version<TAB>exit code' line per upgrade."),
    report_dir: Path = typer.Option(Path("."), "--report-dir", help="Folder with the drift-check-<package>.json files."),
    comment: bool = typer.Option(False, "--comment", help="Post or update a comment on the pull request."),
    output: Path = typer.Option(None, "--output", help="Also write the Markdown report to this file."),
):
    """Summarize upgrade checks for CI: job summary, and optionally one pull request comment."""
    body = cireport.render_markdown(cireport.load_results(results, report_dir))
    if output:
        output.write_text(body, encoding="utf-8")
    for message in cireport.publish(body, post_comment=comment):
        print(message)


if __name__ == "__main__":
    run()