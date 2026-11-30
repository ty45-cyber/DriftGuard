from __future__ import annotations

import os
from pathlib import Path
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from dotenv import load_dotenv
from pydantic import BaseModel, Field
from driftguard.agent import DriftGuardAgent
from driftguard.github import GitHubAPIError, GitHubClient
from driftguard.models import PullRequestEvent, TestSuiteResult
from driftguard.store import DriftGuardStore

project_root = Path(__file__).resolve().parent.parent
load_dotenv(project_root / ".env")
load_dotenv(project_root / ".env.local", override=False)

app = FastAPI(title="DriftGuard Deterministic PR Auditor", version="0.1.0")
store = DriftGuardStore(os.getenv("DB_PATH", "driftguard.db"))
agent = DriftGuardAgent(store)
github_client = GitHubClient()
dashboard_path = Path(__file__).parent / "static" / "index.html"


class KillSwitchReq(BaseModel):
    active: bool
    reason: str = ""


class GitHubPullRequestReq(BaseModel):
    owner: str = Field(min_length=1, max_length=39, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    repo: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    number: int = Field(ge=1)
    coverage_pct: float = Field(ge=0.0, le=100.0)


class GitHubReviewReq(GitHubPullRequestReq):
    head_sha: str = Field(min_length=7, max_length=64, pattern=r"^[0-9a-fA-F]+$")


def fetch_github_pr(req: GitHubPullRequestReq) -> dict[str, object]:
    try:
        return github_client.fetch_pull_request(req.owner, req.repo, req.number)
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def create_github_event(pull_request: dict[str, object], coverage_pct: float) -> PullRequestEvent:
    checks = pull_request["checks"]
    if not isinstance(checks, list):
        raise HTTPException(status_code=502, detail="Invalid check data returned by GitHub.")
    checks_complete = bool(checks) and all(
        isinstance(check, dict) and check.get("status") == "completed" for check in checks
    )
    test_result = None
    if checks_complete:
        successful_conclusions = {"success", "neutral", "skipped"}
        passed = sum(
            isinstance(check, dict) and check.get("conclusion") in successful_conclusions
            for check in checks
        )
        test_result = TestSuiteResult(
            total=len(checks),
            passed=passed,
            failed=len(checks) - passed,
            coverage_pct=coverage_pct,
        )

    owner = str(pull_request["owner"])
    repo = str(pull_request["repo"])
    number = int(pull_request["number"])
    pr_id = f"{owner}/{repo}#{number}"
    current_pr = store.get_pr(pr_id)
    expected_version = int(current_pr["version"]) if current_pr else 1
    return PullRequestEvent(
        event_id=f"github-{uuid.uuid4().hex}",
        idempotency_key=f"github-{uuid.uuid4().hex}",
        pr_id=pr_id,
        repo_id=f"{owner}/{repo}",
        expected_version=expected_version,
        title=str(pull_request["title"]),
        description=str(pull_request["body"]),
        changed_files=[str(item["filename"]) for item in pull_request["changed_files"]],
        test_result=test_result,
    )


def summarize_github_pr(pull_request: dict[str, object]) -> dict[str, object]:
    checks = pull_request["checks"]
    successful_conclusions = {"success", "neutral", "skipped"}
    passed = sum(
        isinstance(check, dict)
        and check.get("status") == "completed"
        and check.get("conclusion") in successful_conclusions
        for check in checks
    )
    failed = sum(
        isinstance(check, dict)
        and check.get("status") == "completed"
        and check.get("conclusion") not in successful_conclusions
        for check in checks
    )
    return {
        "owner": pull_request["owner"],
        "repo": pull_request["repo"],
        "number": pull_request["number"],
        "title": pull_request["title"],
        "html_url": pull_request["html_url"],
        "head_sha": pull_request["head_sha"],
        "head_ref": pull_request["head_ref"],
        "base_ref": pull_request["base_ref"],
        "changed_files": pull_request["changed_files"],
        "checks": checks,
        "check_summary": {
            "total": len(checks),
            "passed": passed,
            "failed": failed,
            "pending": len(checks) - passed - failed,
            "complete": bool(checks) and all(
                isinstance(check, dict) and check.get("status") == "completed" for check in checks
            ),
        },
    }


@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    return FileResponse(dashboard_path)


@app.get("/monitor")
def monitor() -> dict[str, object]:
    return {"live": agent.live_status, "kill_switch": store.get_kill_switch(), "chain_proof": store.verify_chain_proof()}


@app.post("/kill-switch")
def kill_switch(req: KillSwitchReq) -> dict[str, object]:
    return {"kill_switch": store.set_kill_switch(req.active, req.reason), "chain_proof": store.verify_chain_proof()}


@app.post("/events/pr-updated")
def pr_updated(event: PullRequestEvent) -> dict[str, object]:
    return agent.handle_pr_event(event)


@app.post("/github/evaluate")
def github_evaluate(req: GitHubPullRequestReq) -> dict[str, object]:
    pull_request = fetch_github_pr(req)
    event = create_github_event(pull_request, req.coverage_pct)
    result = agent.handle_pr_event(event)
    return {"github": summarize_github_pr(pull_request), "coverage_pct": req.coverage_pct, **result}


@app.post("/github/review")
def github_review(req: GitHubReviewReq) -> dict[str, object]:
    pull_request = fetch_github_pr(req)
    if pull_request["head_sha"] != req.head_sha:
        raise HTTPException(status_code=409, detail="The PR changed since evaluation. Fetch and evaluate it again.")

    review_key = f"{req.owner}/{req.repo}#{req.number}:{req.head_sha}"
    existing_review = store.get_github_review(review_key)
    if existing_review:
        return {
            "idempotent_replay": True,
            "status": existing_review["status"],
            "review": {"review_id": existing_review["review_id"], "html_url": existing_review["html_url"]},
        }

    event = create_github_event(pull_request, req.coverage_pct)
    result = agent.handle_pr_event(event)
    if result["status"] == "CANCELLED":
        raise HTTPException(status_code=409, detail="DriftGuard kill switch is active; no GitHub review was posted.")

    reasons = result.get("reasons", [])
    findings = "\n".join(f"- `{reason}`" for reason in reasons) or "- No policy findings returned."
    comment = (
        "## DriftGuard automated review (comment only)\n\n"
        f"**Recommendation:** `{result['status']}`\n\n"
        "This is an automated policy assessment, not an approval or a request for changes.\n\n"
        f"**Findings**\n{findings}\n\n"
        f"**Coverage:** {req.coverage_pct:.1f}% (minimum {80.0:.1f}%)\n\n"
        f"**Changed files:** {len(pull_request['changed_files'])}\n\n"
        f"**Commit:** `{req.head_sha}`"
    )
    try:
        review = github_client.create_comment_review(
            req.owner, req.repo, req.number, req.head_sha, comment
        )
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    review_id = str(review.get("id", "unknown"))
    review_url = str(review.get("html_url", ""))
    run_id = str(result.get("run_id", ""))
    store.record_github_review(review_key, run_id, review_id, review_url, str(result["status"]))
    return {
        "idempotent_replay": False,
        "status": result["status"],
        "run_id": run_id,
        "reasons": reasons,
        "review": {"review_id": review_id, "html_url": review_url},
    }


@app.get("/trace")
def trace(run_id: str | None = None) -> dict[str, object]:
    return {"chain_proof": store.verify_chain_proof(), "events": store.get_trace(run_id)}