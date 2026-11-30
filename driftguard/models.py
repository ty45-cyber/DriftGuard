from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any
from pydantic import BaseModel, Field


class ReviewStatus(str, Enum):
    PENDING = "PENDING"
    READY_TO_REVIEW = "READY_TO_REVIEW"
    NEEDS_FIX = "NEEDS_FIX"
    HOLD_CONFLICT = "HOLD_CONFLICT"
    CANCELLED = "CANCELLED"


class TestSuiteResult(BaseModel):
    total: int = Field(ge=0)
    passed: int = Field(ge=0)
    failed: int = Field(ge=0)
    coverage_pct: float = Field(ge=0.0, le=100.0)


class RepoPolicy(BaseModel):
    repo_id: str
    min_coverage_pct: float = Field(ge=0.0, le=100.0, default=80.0)
    protected_config_keys: list[str] = Field(
        default_factory=lambda: ["DB_URL", "AUTH_SECRET", "TIMEOUT_MS", "MAX_RETRIES"]
    )
    require_test_file_on_src_change: bool = True


class PullRequestEvent(BaseModel):
    event_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    pr_id: str = Field(min_length=1)
    repo_id: str = Field(min_length=1)
    expected_version: int = Field(ge=1)
    title: str = ""
    description: str = ""
    changed_files: list[str] = Field(default_factory=list)
    config_deltas: dict[str, tuple[Any, Any]] = Field(default_factory=dict)
    test_result: TestSuiteResult | None = None
    policy: RepoPolicy | None = None


class PolicyVerdict(BaseModel):
    status: ReviewStatus
    reason_codes: list[str]
    measurements: dict[str, Any]
    prompt_injection_detected: bool = False


class AuditRecord(BaseModel):
    seq: int
    run_id: str
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    stage: str
    actor: str
    payload: dict[str, Any]
    prev_hash: str
    hash: str