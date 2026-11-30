# DriftGuard

**Track:** Developer Workflow  
**Pitch:** Deterministically audits PR diffs, config key changes, and test outputs to classify review readiness (`READY_TO_REVIEW`, `NEEDS_FIX`, `HOLD_CONFLICT`) with optimistic locking, kill-switch protection, and SHA-256 hash-chained audit proofs.

## Quickstart

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
pytest -v
python -m uvicorn driftguard.app:app --port 8001
```

Open [http://127.0.0.1:8001/](http://127.0.0.1:8001/) for the HTML dashboard. It connects to the API served by the same app and provides PR evaluation, kill-switch controls, live status, and audit trace. Interactive API documentation is available at [http://127.0.0.1:8001/docs](http://127.0.0.1:8001/docs).

## GitHub PR reviews

The dashboard can fetch a pull request's changed files and CI check runs, evaluate the policy, and optionally submit one **comment-only** GitHub review for that commit. It never approves or requests changes. Coverage is entered manually because GitHub does not provide a standard coverage value; completed check runs are used as the CI result, and pending or missing checks are not treated as passing.

Create a fine-grained GitHub token limited to the target repository with **Pull requests: Read and write** and **Checks: Read** permissions. Put it in the local `.env` or `.env.local` file (both are gitignored), not in `.env.example`, the dashboard, or source control:

```dotenv
GITHUB_TOKEN=<your fine-grained token>
```

Restart the app after changing `.env` or `.env.local`:

```powershell
python -m uvicorn driftguard.app:app --port 8001
```

In the dashboard, enter the repository owner, repository name, PR number, and coverage percentage, then choose **Fetch & evaluate**. Review the result and explicitly choose **Post comment-only review to GitHub** to publish. The review is idempotent per PR head commit; a new commit can receive a new review. When no token is configured, GitHub endpoints return an explicit configuration error.
