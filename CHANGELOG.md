# Changelog

## 0.8.0

New:

- `drift-check upgrade PACKAGE --find-safe`: the newest release you can upgrade to without breaking your calls, and what to change to go past it. Checks a few releases (newest patch of each minor line, binary search), not every one.
- `--to` is optional: `drift-check upgrade numpy` checks the latest release.
- `drift-check outdated --pinned`: checks the pins you raised in requirements files against the versions still installed.
- pre-commit hook `drift-check-pins`: blocks a commit that raises a pin your code is not ready for.

Catches more:

- Your own subclasses of a package's classes: `class User(BaseModel)` → `User.parse_obj()`, `user.dict()`, `self.json()` are checked against Pydantic's `BaseModel`. Methods your class defines itself are skipped.
- Attributes used without a call: `np.float_`, `np.NaN`, `except openai.APIError`. Removals come with the library's own hint when it has one ("Use `np.float64` instead.").
- Objects returned by factory functions, through their return type hints: `engine = create_engine(...)` → `engine.execute()` (removed in SQLAlchemy 2.0).

Less noise:

- "Signature unavailable" (C functions such as `np.array`) and "could not be verified through **kwargs" warnings are only shown when your current version does not have the same limitation.

Faster:

- All signature lookups for one version run in a single interpreter (one import of the package, not one per call).

Other:

- Example workflows use Node 24 versions of the actions (`actions/checkout@v6`, `actions/setup-python@v6`, `github/codeql-action/upload-sarif@v4`, `dependabot/fetch-metadata@v3`).
- When drift-check runs inside its own virtual environment (pre-commit, pipx), the project's `.venv` is used as the baseline.
