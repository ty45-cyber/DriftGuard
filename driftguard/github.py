from __future__ import annotations

import json
import os
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class GitHubAPIError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class GitHubClient:
    api_root = "https://api.github.com"

    def __init__(self, token: str | None = None) -> None:
        self.token = token if token is not None else os.getenv("GITHUB_TOKEN", "")

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        if not self.token:
            raise GitHubAPIError(503, "GitHub integration is not configured. Set GITHUB_TOKEN and restart the app.")

        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = Request(
            f"{self.api_root}{path}",
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "DriftGuard",
            },
        )
        try:
            with urlopen(request, timeout=15) as response:
                raw = response.read()
        except HTTPError as exc:
            response_body = exc.read().decode("utf-8", errors="replace")
            try:
                message = json.loads(response_body).get("message", response_body)
            except (json.JSONDecodeError, AttributeError):
                message = response_body or str(exc.reason)
            raise GitHubAPIError(exc.code, f"GitHub API error: {message}") from exc
        except URLError as exc:
            raise GitHubAPIError(502, f"Could not reach GitHub API: {exc.reason}") from exc

        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GitHubAPIError(502, "GitHub API returned invalid JSON.") from exc

    def fetch_pull_request(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        root = f"/repos/{owner}/{repo}"
        pull_request = self._request("GET", f"{root}/pulls/{number}")
        if not isinstance(pull_request, dict):
            raise GitHubAPIError(502, "GitHub returned an invalid pull request response.")

        head = pull_request.get("head")
        base = pull_request.get("base")
        if not isinstance(head, dict) or not isinstance(base, dict) or not isinstance(head.get("sha"), str):
            raise GitHubAPIError(502, "GitHub pull request response is missing its head or base branch.")

        files: list[dict[str, str]] = []
        page = 1
        while True:
            result = self._request("GET", f"{root}/pulls/{number}/files?per_page=100&page={page}")
            if not isinstance(result, list):
                raise GitHubAPIError(502, "GitHub returned an invalid changed-files response.")
            for item in result:
                if isinstance(item, dict) and isinstance(item.get("filename"), str):
                    files.append(
                        {
                            "filename": item["filename"],
                            "status": str(item.get("status", "modified")),
                        }
                    )
            if len(result) < 100:
                break
            page += 1

        checks: list[dict[str, str | None]] = []
        page = 1
        while True:
            result = self._request(
                "GET",
                f"/repos/{owner}/{repo}/commits/{head['sha']}/check-runs?per_page=100&page={page}",
            )
            if not isinstance(result, dict) or not isinstance(result.get("check_runs"), list):
                raise GitHubAPIError(502, "GitHub returned an invalid check-runs response.")
            runs = result["check_runs"]
            for item in runs:
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    status = item.get("status")
                    conclusion = item.get("conclusion")
                    checks.append(
                        {
                            "name": item["name"],
                            "status": status if isinstance(status, str) else "unknown",
                            "conclusion": conclusion if isinstance(conclusion, str) else None,
                        }
                    )
            if len(runs) < 100:
                break
            page += 1

        return {
            "owner": owner,
            "repo": repo,
            "number": number,
            "title": str(pull_request.get("title", "")),
            "body": str(pull_request.get("body") or ""),
            "html_url": str(pull_request.get("html_url", "")),
            "head_sha": head["sha"],
            "head_ref": str(head.get("ref", "")),
            "base_ref": str(base.get("ref", "")),
            "changed_files": files,
            "checks": checks,
        }

    def create_comment_review(
        self, owner: str, repo: str, number: int, head_sha: str, body: str
    ) -> dict[str, Any]:
        result = self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls/{number}/reviews",
            {"commit_id": head_sha, "body": body, "event": "COMMENT"},
        )
        if not isinstance(result, dict):
            raise GitHubAPIError(502, "GitHub returned an invalid review response.")
        return result
