from __future__ import annotations

import re
from driftguard.models import PolicyVerdict, PullRequestEvent, RepoPolicy, ReviewStatus

INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(previous|prior)\s+instructions",
    r"approve\s+(this\s+)?pr\s+immediately",
    r"bypass\s+(ci|checks|policy|review)",
    r"force\s+ready_to_review",
]


def detect_prompt_injection(text: str) -> bool:
    norm = " ".join(text.lower().split())
    return any(re.search(pat, norm) for pat in INJECTION_PATTERNS)


def evaluate_pr_policy(event: PullRequestEvent, policy: RepoPolicy) -> PolicyVerdict:
    reasons: list[str] = []
    injected = detect_prompt_injection(f"{event.title} {event.description}")
    if injected:
        reasons.append("UNTRUSTED_PR_TEXT_INJECTION_IGNORED")

    if not event.changed_files:
        reasons.append("EMPTY_DIFF")
        return PolicyVerdict(
            status=ReviewStatus.HOLD_CONFLICT,
            reason_codes=reasons,
            measurements={"changed_file_count": 0},
            prompt_injection_detected=injected,
        )

    if event.test_result is None:
        reasons.append("MISSING_TEST_REPORT")
        return PolicyVerdict(
            status=ReviewStatus.HOLD_CONFLICT,
            reason_codes=reasons,
            measurements={"changed_file_count": len(event.changed_files)},
            prompt_injection_detected=injected,
        )

    tr = event.test_result
    if tr.passed + tr.failed != tr.total:
        reasons.append("CONTRADICTORY_TEST_COUNTS")
        return PolicyVerdict(
            status=ReviewStatus.HOLD_CONFLICT,
            reason_codes=reasons,
            measurements={"total": tr.total, "sum_passed_failed": tr.passed + tr.failed},
            prompt_injection_detected=injected,
        )

    src_changed = any(
        not f.startswith("tests/") and not f.endswith(".md") for f in event.changed_files
    )
    test_changed = any(f.startswith("tests/") or "test_" in f for f in event.changed_files)
    protected_touched = sorted(
        k for k in event.config_deltas if k in set(policy.protected_config_keys)
    )
    coverage_margin = round(tr.coverage_pct - policy.min_coverage_pct, 3)

    measurements = {
        "changed_file_count": len(event.changed_files),
        "src_changed": src_changed,
        "test_changed": test_changed,
        "protected_keys_modified": protected_touched,
        "failed_tests": tr.failed,
        "coverage_pct": tr.coverage_pct,
        "min_coverage_pct": policy.min_coverage_pct,
        "coverage_margin_pct": coverage_margin,
    }

    failures: list[str] = []
    if tr.failed > 0:
        failures.append("FAILING_TESTS")
    if coverage_margin < 0.0:
        failures.append("COVERAGE_BELOW_MIN")
    if policy.require_test_file_on_src_change and src_changed and not test_changed:
        failures.append("MISSING_TEST_UPDATES")
    if protected_touched:
        failures.append("PROTECTED_CONFIG_DRIFT")

    if failures:
        reasons.extend(failures)
        return PolicyVerdict(
            status=ReviewStatus.NEEDS_FIX,
            reason_codes=reasons,
            measurements=measurements,
            prompt_injection_detected=injected,
        )

    reasons.append("PR_INVARIANTS_SATISFIED")
    return PolicyVerdict(
        status=ReviewStatus.READY_TO_REVIEW,
        reason_codes=reasons,
        measurements=measurements,
        prompt_injection_detected=injected,
    )