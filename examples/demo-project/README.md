# drift-check demo project

A tiny project pinned to old versions (`openai==0.28.0`, `rich==13.7.0`), used to try the
[drift-check](https://github.com/IshankGera/drift-check) GitHub Action on a real pull request.

## Try it

1. Copy this folder into a **new public GitHub repository**. Also copy [`../requirements-pr-drift-check.yml`](../requirements-pr-drift-check.yml) into it as `.github/workflows/drift-check.yml`. Push to `main`.
2. Create a branch, change `requirements.txt` to `openai==1.50.0` and `rich==14.0.0`, and open a pull request.
3. The **drift-check** check runs and posts one comment on the pull request:
   - `openai`: ❌ 1 breaking (`openai.ChatCompletion.create` was removed in 1.x)
   - `rich`: ✅ No API breaks in your calls
4. Push another commit to the same pull request: the comment is updated in place, not duplicated.

The workflow runs on any pull request that changes `requirements.txt`, including ones opened by Dependabot or Renovate.
