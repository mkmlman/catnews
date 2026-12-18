# Contributing / repo ops

Public repo, only the owner (`mkmlman`) has write access; everyone else can only
clone, fork, and open PRs.

**Branch ruleset — "protect main"** (Settings → Rules, or REST):
- `main` requires changes to come through a PR; branch deletion and force-push are blocked.
- Owner (admin role) bypasses everything; the GitHub Actions bot does **not** bypass —
  PR merges are used instead so no token is needed.

**Key gotchas learned:**
- `GITHUB_TOKEN` cannot push to a PR-protected branch on a personal repo, and it
  cannot be added to a ruleset bypass list. To archive digests automatically, the
  workflow pushes to a `digest-*` branch and `gh pr merge --squash` it — a PR merge
  satisfies the "changes via PR" rule, so no PAT is required.
- The `gh` CLI in workflows needs `env: GH_TOKEN: ${{ github.token }}`.
- "Allow GitHub Actions to create and approve pull requests" (Settings → Actions →
  General → Workflow permissions) is **off by default** for personal repos and must
  be enabled, or the bot's PR creation fails with
  `GitHub Actions is not permitted to create or approve pull requests`.
- The workflow commit step is gated with `if: github.event_name != 'push'` so the
  PR merge's own push-triggered run doesn't re-commit (prevents infinite loops).
- Wiki is disabled; Issues and forking remain enabled.
- PRs run the `lint` job via the `pull_request` trigger, except data-only PRs
  (`data/**`), which are skipped with `paths-ignore`. Digest/linkcheck PRs are
  created and merged with `GITHUB_TOKEN`; when GitHub does create a run for
  them it is parked as `action_required` with zero jobs (a false-looking
  failure), so excluding `data/**` keeps those PRs quiet. **Do not add required
  status checks to the `protect main` ruleset**: digest/linkcheck PRs are created
  with `GITHUB_TOKEN`, and its events can't produce normal checks, while the
  Actions bot can't be a ruleset bypass actor — a required check would block
  those auto-merges forever. Merge green PRs (including Dependabot's) manually.
- Automated PR branches include the run number and attempt
  (`digest-<run>-<attempt>`, `linkcheck-<run>-<attempt>`) so workflow re-runs
  don't collide, and a failure step closes the PR and deletes the branch.
- Every job has `timeout-minutes`; production concurrency queues runs instead of
  cancelling them mid-deploy/merge. Failed production runs open/update an issue
  named `CI failure: <workflow>`, closed by the next green run.
