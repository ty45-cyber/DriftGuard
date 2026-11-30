from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from typing import Any
from driftguard.models import PullRequestEvent, RepoPolicy, ReviewStatus
from driftguard.policy import evaluate_pr_policy
from driftguard.store import DriftGuardStore


class DriftGuardAgent:
    def __init__(self, store: DriftGuardStore) -> None:
        self.store = store
        self.live_status: dict[str, Any] = {"state": "READY", "last_run_id": None}

    def handle_pr_event(self, event: PullRequestEvent) -> dict[str, Any]:
        t0 = time.perf_counter()
        existing = self.store.get_idempotent(event.idempotency_key)
        if existing:
            return {
                "run_id": existing["run_id"],
                "idempotent_replay": True,
                "status": existing["status"],
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "pull_request": self.store.get_pr(event.pr_id),
                "chain_proof": self.store.verify_chain_proof(),
            }

        run_id = f"dg_{uuid.uuid4().hex[:12]}"
        self.live_status = {"run_id": run_id, "state": "EVALUATING", "updated_at": datetime.now(timezone.utc).isoformat()}
        self.store.append_audit(run_id, "INGEST", "orchestrator", {"event_id": event.event_id, "pr_id": event.pr_id})

        if self.store.get_kill_switch()["active"]:
            elapsed = round((time.perf_counter() - t0) * 1000.0, 3)
            self.store.append_audit(run_id, "KILL_SWITCH_HALT", "guard", {"status": ReviewStatus.CANCELLED.value})
            self.store.record_idempotent(event.idempotency_key, run_id, event.pr_id, ReviewStatus.CANCELLED.value)
            self.live_status = {"run_id": run_id, "state": "CANCELLED", "elapsed_ms": elapsed}
            return {
                "run_id": run_id,
                "idempotent_replay": False,
                "status": ReviewStatus.CANCELLED.value,
                "elapsed_ms": elapsed,
                "pull_request": self.store.get_pr(event.pr_id),
                "chain_proof": self.store.verify_chain_proof(),
            }

        self.store.upsert_pr(event.pr_id, event.repo_id)
        verdict = evaluate_pr_policy(event, event.policy or RepoPolicy(repo_id=event.repo_id))
        self.store.append_audit(
            run_id,
            "POLICY_EVALUATION",
            "policy_engine",
            {"status": verdict.status.value, "reasons": verdict.reason_codes, "measurements": verdict.measurements},
        )

        committed, mutation_status, updated_pr = self.store.mutate_pr(
            event.pr_id, event.expected_version, verdict.status, verdict.reason_codes
        )
        final_status = verdict.status.value if committed else (
            ReviewStatus.CANCELLED.value if mutation_status == "KILL_SWITCH_ACTIVE" else ReviewStatus.HOLD_CONFLICT.value
        )
        elapsed = round((time.perf_counter() - t0) * 1000.0, 3)
        self.store.append_audit(
            run_id,
            "PR_STATE_MUTATION",
            "state_store",
            {"committed": committed, "mutation_status": mutation_status, "final_status": final_status, "elapsed_ms": elapsed},
        )
        self.store.record_idempotent(event.idempotency_key, run_id, event.pr_id, final_status)
        self.live_status = {"run_id": run_id, "state": "COMPLETED", "status": final_status, "elapsed_ms": elapsed}

        return {
            "run_id": run_id,
            "idempotent_replay": False,
            "status": final_status,
            "reasons": verdict.reason_codes,
            "measurements": verdict.measurements,
            "mutation_status": mutation_status,
            "elapsed_ms": elapsed,
            "pull_request": updated_pr,
            "chain_proof": self.store.verify_chain_proof(),
        }