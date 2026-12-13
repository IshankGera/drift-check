# drift-check 🔎

[![PyPI version](https://img.shields.io/pypi/v/py-drift-check)](https://pypi.org/project/py-drift-check/)
[![Monthly downloads](https://img.shields.io/pypi/dm/py-drift-check)](https://pypistats.org/packages/py-drift-check)
[![Total downloads](https://static.pepy.tech/badge/py-drift-check)](https://pepy.tech/projects/py-drift-check)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**Know which lines of your Python code an upgrade will break, before you upgrade: a dependency, or Python itself.**

```bash
uvx py-drift-check outdated          # no install needed: run it in your project folder
```

![drift-check outdated: one table showing which dependency upgrades break your code](https://raw.githubusercontent.com/IshankGera/drift-check/master/docs/demo-outdated.png)

Changelogs list every change in a release. Linters and type checkers only see the versions you already have installed. `drift-check` answers one question: *"If I upgrade this package (or Python) right now, what in **my** code breaks?"*

It builds a throwaway sandbox with the new version, compares it with the code you actually use, and reports only what affects you. New features and changes to things you never call are ignored. It checks APIs (functions, arguments, imports), not behaviour, so keep your tests in the loop (`drift-check test` runs them against the new version for you).

## 📦 Installation

The PyPI package is **`py-drift-check`**. The command is **`drift-check`** (`py-drift-check` works too).

```bash
uvx py-drift-check outdated       # run once, nothing installed (needs uv)
uv tool install py-drift-check    # install the drift-check command
pipx install py-drift-check       # or with pipx
pip install py-drift-check        # or into an environment
```

Run it from your project folder, with the project's virtual environment present (`.venv`, `venv`, `env`, or an activated one). `uv` is installed automatically as a dependency and builds the sandboxes.

## 🧰 Common upgrades

### Check which dependency upgrades are safe

```bash
uvx py-drift-check outdated
```

Every declared dependency with a newer release, checked against your code in one run.

### Check if upgrading Python (e.g. to 3.13) breaks your code

```bash
uvx py-drift-check python --to 3.13
```

Finds standard library modules and functions you use that the new Python removed (`distutils`, `imp`, `cgi`, `inspect.getargspec`, `asyncio.coroutine`, ...), pinned packages that no longer install on it, the oldest release of each that does, and whether moving to that release breaks your calls.

### Upgrade the OpenAI SDK safely (0.x → 1.x and later)

```bash
uvx py-drift-check upgrade openai --to 1.50.0
```

Flags calls such as `openai.ChatCompletion.create` that were removed, through clients created anywhere in your code (`self.client`, imported clients, chained calls). For server-side changes the SDK cannot see, such as `max_tokens` on reasoning models, see [`probe`](#-probe-server-side-checks-for-llm-apps-optional).

### Upgrade Pydantic v1 → v2 safely

```bash
uvx py-drift-check upgrade pydantic --to 2.9.2    # removed and deprecated module-level APIs
uvx py-drift-check test pydantic --to 2.9.2       # runs your tests on v2: failures and deprecation warnings
```

`upgrade` reports module-level functions and decorators that v2 removed or deprecated, such as `parse_obj_as` and `@validator`. Methods on **your own** models (`User.parse_obj(...)`, `.dict()`) still work in v2 but are deprecated, and are not reported yet. Run your tests in v2 with `drift-check test`, and read the Pydantic migration guide alongside.

### Check any package before upgrading

```bash
uvx py-drift-check upgrade <package> --to <version>
```

Works for any package on PyPI, or a local wheel with `--local-wheel` for internal packages.

## 🧭 Checks, from fastest to deepest

| Command | What it checks | Needs |
|---|---|---|
| `drift-check upgrade` | Your calls against the new version's API: removed methods and imports, removed/renamed keyword arguments, new required arguments, positional-argument changes, deprecations | Nothing extra. Fast, never runs your code |
| `drift-check python` | Upgrading Python itself: removed standard library modules and functions you use, pinned packages that no longer install (and the oldest release that does), and whether moving to it breaks your calls | Nothing extra. `uv` downloads the target Python |
| `drift-check outdated` | Every dependency with a newer release, in one run: which upgrades break your calls and which do not | Nothing extra |
| `drift-check typecheck` | Runs a type checker before and after the upgrade and reports **only new** type errors. Catches cases the call check cannot see, such as methods on your own subclasses of the package's classes | Your project's dependencies (copied into a sandbox) |
| `drift-check test` | Runs your tests with the new version and compares with today: newly failing tests, new deprecation warnings, and calls into the package that **no test runs** | `pytest` tests |
| `drift-check probe` | Optional add-on for LLM apps: checks `chat.completions.create()` calls against the provider's server, or against built-in rules with `--offline` | An API key, except with `--offline` |

All commands share the same exit codes, so they drop straight into CI:

| Code | Meaning |
|---|---|
| `0` | No breaking changes found (warnings may be present) |
| `1` | Breaking changes found |
| `2` | Setup error: package not declared/installed, version not found, invalid wheel, or sandbox build failed |

## 💻 All commands

To point at a different interpreter than the project's virtual environment, set `DRIFT_CHECK_PYTHON=/path/to/python`.

```bash
drift-check python --to 3.13
drift-check outdated
drift-check upgrade openai --to 2.0.0
drift-check typecheck pydantic --to 2.9.2
drift-check test openai --to 2.0.0 --pytest-args "tests/unit"
drift-check probe --offline
```

Test against an internal or unpublished package with a local wheel:

```bash
drift-check upgrade my-sdk --to 2.0.0 --local-wheel ./dist/my_sdk-2.0.0-py3-none-any.whl
```

The baseline (your current version) is read from `requirements.txt`, `pyproject.toml` (`[project]` dependencies, optional dependencies and `[dependency-groups]`), or `uv.lock`, and must match what is installed.

## 🐍 `python`: upgrading Python itself

A new Python version can break a project in two ways at once: the standard library removes things your code uses, and old pins of your packages stop installing, so they have to move too. `drift-check python` checks both in a sandbox running the target Python:

```text
$ drift-check python --to 3.13                      # project currently on Python 3.9

            Your packages on Python 3.13
┃ Package ┃ Installed ┃ On Python 3.13  ┃ Your code              ┃
│ openai  │ 0.28.0    │ ✓ installs      │ -                      │
│ pyyaml  │ 5.4.1     │ ⚠ needs ≥ 6.0.2 │ ❌ 1 breaking at 6.0.2 │

│ ❌ ERROR │ app.py:6  │ Module 'distutils.version' is not available in Python 3.13 (it is in 3.9 today).
│ ❌ ERROR │ app.py:3  │ Module 'imp' is not available in Python 3.13 (it is in 3.9 today).
│ ❌ ERROR │ app.py:13 │ Method 'getargspec' no longer exists in the target version.
│ ❌ ERROR │ app.py:24 │ 'coroutine' no longer exists in the target version (used as a decorator or base class).
│ ❌ ERROR │ app.py:18 │ Required parameter 'Loader' is not passed (it is required in the target version).
```

1. **Standard library modules:** every module you import is looked up in the target Python. Modules removed since your version (`distutils`, `imp`, `cgi`, `telnetlib`, ...) are errors. Your own modules with the same name are not confused with them.
2. **Standard library calls:** functions, classes, decorators and base classes you use are checked with the same rules as `upgrade` (removed, changed arguments, deprecated), comparing your current Python with the target.
3. **Packages:** each pinned package is installed on the target Python. If it does not install, the oldest newer release that does is found (wheels for the target first), and your calls into it are checked against that release.

`--skip-packages` checks only the standard library, in a few seconds. Deprecations in functions written in C (such as `datetime.utcnow`) are not visible statically; `drift-check test` reports them when your tests run.

## 📋 `outdated`: every upgrade at once

```text
╭──────────┬───────────┬────────┬───────┬───────────────────────────────╮
│ Package  │ Installed │ Latest │ Calls │ Result                        │
├──────────┼───────────┼────────┼───────┼───────────────────────────────┤
│ openai   │ 0.28.0    │ 3.68.0 │ 1     │ ❌ 1 breaking                 │
│ pydantic │ 1.10.13   │ 2.14.4 │ 3     │ ⚠ no API breaks, 1 warning(s) │
│ requests │ 2.32.5    │ 2.34.2 │ 0     │ ✓ not used in your code       │
╰──────────┴───────────┴────────┴───────┴───────────────────────────────╯
```

Checks every declared dependency against its latest stable release. `--only NAME` limits it to some packages, and `--details` prints every finding. Exits `1` if any upgrade breaks your code.

## 🔬 `upgrade`: how it works

1. **Baseline check:** confirms the installed version matches your declared dependency.
2. **Import names:** finds the modules the package provides from its own metadata, so `pyyaml` is matched to `import yaml`, `pillow` to `PIL`, `beautifulsoup4` to `bs4`, and so on.
3. **AST scan:** reads your code without running it and records every call into the package: module functions, `from pkg import fn` imports, aliased and deep imports, constructors, and client objects (`client = OpenAI()`, `self.client`, clients imported from another module, and chained calls).
4. **Sandbox:** installs the target version into a temporary virtual environment with `uv`.
5. **Signature check:** inspects the real signatures in the sandbox, following type hints through chains like `client.chat.completions.create`, including lazily imported types.
6. **Compare with today:** argument problems are reported only if your current version accepts the call and the new one does not, so nothing that is already broken (or misread) shows up as noise.

```text
│ ❌ ERROR │ app.py:1 │ mock_sdk │ Import 'old_method' from 'mock_sdk' no longer exists in the target version.
│ ❌ ERROR │ app.py:4 │ mock_sdk │ Required parameter 'region' is not passed (it is required in the target version).
│ ⚠ WARN   │ app.py:7 │ pydantic │ Deprecated in the target version: `parse_obj_as` is deprecated. Use
│          │          │          │ `pydantic.TypeAdapter.validate_python` instead.
```

## 🤖 CI: GitHub Action with a pull request comment

The **Python Upgrade Impact (drift-check)** Action checks the upgrades in a pull request and posts **one comment** with the result, updated in place on every new push:

> ## 🔎 drift-check: upgrade impact on your code
> **1 of 2 upgrade(s) break calls in your code.**
>
> | Package | Upgrade | Result |
> |---|---|---|
> | `openai` | 0.28.0 → 1.50.0 | ❌ 1 breaking |
> | `rich` | 13.7.0 → 14.0.0 | ✅ No API breaks in your calls |
>
> ❌ `app.py:3` Method 'ChatCompletion.create' no longer exists in the target version.

```yaml
permissions:
  contents: read
  pull-requests: write        # for the comment

steps:
  - uses: IshankGera/drift-check@v0.7.1
    with:
      updates: |
        openai==2.0.0
        pydantic==2.9.2
```

| Input | Default | |
|---|---|---|
| `updates` | (required) | One `name==version` per line |
| `comment` | `true` | Post/update the pull request comment. The same report is always added to the job summary |
| `fail-on-breaking` | `true` | Fail the job when an upgrade breaks your code. Set to `false` to only comment |
| `working-directory` | `.` | Project folder |
| `drift-check-version` | latest | Pin the drift-check version |

Findings also appear as inline annotations on the changed files. Pull requests from forks get the job summary but no comment, because GitHub's default token is read-only for them.

Ready-made workflows (both install the **old** versions as the baseline and check your code against the **new** ones):

- [`examples/requirements-pr-drift-check.yml`](examples/requirements-pr-drift-check.yml): any pull request that changes pinned versions in `requirements.txt`, whoever opened it.
- [`examples/dependabot-drift-check.yml`](examples/dependabot-drift-check.yml): Dependabot pull requests, using Dependabot's own metadata.

[`examples/demo-project`](examples/demo-project) is a tiny project to try it on a real pull request in a few minutes.

Every command also accepts `--json-report report.json` and `--sarif report.sarif`. Inside GitHub Actions, findings are printed as `::error` / `::warning` annotations automatically.

To see findings in the repository's **Security → Code scanning** tab, upload the SARIF files the Action writes:

```yaml
- uses: IshankGera/drift-check@v0.7.1
  with:
    updates: openai==2.0.0
- uses: github/codeql-action/upload-sarif@v3
  if: always()
  with:
    sarif_file: .
    category: drift-check
```

## 🌐 `probe`: server-side checks for LLM apps (optional)

The Python SDK can accept a parameter that the **server** rejects at runtime. For example, OpenAI's reasoning models reject `max_tokens` and ask for `max_completion_tokens`, while the SDK still accepts both. No static check can see this, so `probe` offers two modes:

```bash
drift-check probe --offline                         # built-in rules, no key, nothing sent
drift-check probe --offline --rules my_rules.json   # add your own rules
drift-check probe --dry-run                         # show what a live probe would send
export OPENAI_API_KEY=sk-...
drift-check probe                                   # live: one tiny request per unique model + parameters
drift-check probe --base-url https://api.groq.com/openai/v1 --api-key-env GROQ_API_KEY
```

**Live mode:** requests go directly from your machine or CI runner to the provider, with your own key. Nothing is sent unless you run `probe` without `--offline` or `--dry-run`. The key is never printed. `--max-requests` (default 20) caps the number of requests. In CI, a project-scoped key with a small spending limit is recommended.

**Probe limits:** chat completions only, OpenAI-style `Bearer` auth (Azure OpenAI is not supported yet), and one base URL per run. Offline rules only know what is in the rules file.

## ⚠️ Known limitations

This tool is an alpha.

* **Dynamic code:** calls built with `getattr`, dictionaries passed as `**kwargs`, or `*args` cannot be checked statically (`typecheck` and `test` help here).
* **Objects passed around:** clients passed in as function arguments or returned from functions are not traced by `upgrade` (`typecheck` covers them).
* **Behaviour changes:** a function that keeps its signature but behaves differently is only caught by `test`.
* **Deprecations:** detected from `@deprecated` markers and unconditional `warnings.warn(..., DeprecationWarning)` calls. Warnings raised only for some arguments are not reported by `upgrade` (they show up in `test`).

## License

MIT
