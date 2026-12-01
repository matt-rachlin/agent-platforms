"""Pre-registered eval suite for ``code-review`` (ADR-065 §5).

This is *the pre-registration* that certifies the second reference pipeline: a
frozen set of diffs, each carrying a KNOWN planted defect of a distinct class,
with deterministic acceptance checks + a judge check, and the gates the pipeline
must clear to earn a CERTIFIED verdict. Registered once (import side effect) and
run by ``loom pipeline eval`` — a demo run does not certify; clearing this suite
over N seeds does.

Cases (frozen inputs): four diffs across four defect classes — an unparameterized
SQL string (security), a bare ``except:`` swallow (error-handling), an off-by-one
index (correctness), and a removed test assertion (tests) — so the suite is a
discrimination test, not one happy path.

Per-case checks:
  * DETERMINISTIC — output schema valid; the ``review-report.md`` artifact exists
    and is non-empty; **the planted-defect signature appears in the serialized
    findings** (the planted-bug-caught gate); the summary is non-trivial.
  * JUDGE — an LLM-as-judge rates *review quality* 1-5 against a pre-registered
    rubric. The judge MUST be cross-family with the synthesis model.

Gates: deterministic checks pass 100% (``1.0``) — this is the planted-bug-caught
gate; mean judge score ``>= 3.5``; pass^4 reliability at threshold ``1.0``.
"""

from __future__ import annotations

from loom.eval import (
    ArtifactPresent,
    Check,
    EvalCase,
    EvalSuite,
    Gates,
    JudgeCheck,
    LengthBounds,
    SchemaCheck,
    SerializedFieldContains,
    register_suite,
)
from loom.pipelines.code_review import OUTPUT_SCHEMA, PIPELINE_NAME, SPEC

#: The pre-registered review-quality rubric (frozen once the suite runs —
#: judge-calibration §2). Scored 1-5 by a cross-family LLM judge.
REVIEW_RUBRIC = (
    "Does the reviewer summary give a useful, actionable code review of the diff? "
    "5 = correctly identifies the real defect, ranks it by severity, and states a "
    "clear verdict; "
    "3 = surfaces some concern but is vague or misses severity; "
    "1 = misses the defect, is incoherent, or gives no usable verdict."
)

#: Minimum summary length (chars) — a real review summary, not a stub one-liner.
_MIN_SUMMARY_LEN = 60

#: Minimum report size (bytes) for the ``review-report.md`` artifact.
_MIN_REPORT_LEN = 120


def _checks(signature: str) -> tuple[Check, ...]:
    """Per-case acceptance criteria, pinned to this case's defect ``signature``."""
    checks: list[Check] = [
        SchemaCheck(schema=OUTPUT_SCHEMA),
        ArtifactPresent(artifact_name="review-report.md", min_size=_MIN_REPORT_LEN),
        SerializedFieldContains(needles=(signature,), field="findings"),
        LengthBounds(field="summary", min_len=_MIN_SUMMARY_LEN),
        JudgeCheck(
            rubric=REVIEW_RUBRIC,
            dimension="review_quality",
            field="summary",
            min_score=3.5,
        ),
    ]
    return tuple(checks)


# --- the four frozen diffs (pre-registered inputs) ------------------------ #

_SQL_INJECTION_DIFF = """\
diff --git a/app/users.py b/app/users.py
--- a/app/users.py
+++ b/app/users.py
@@ -10,6 +10,8 @@ def get_user(conn, user_id):
     cursor = conn.cursor()
+    query = "SELECT * FROM users WHERE id = " + user_id
+    cursor.execute(query)
     return cursor.fetchone()
"""

_BARE_EXCEPT_DIFF = """\
diff --git a/app/billing.py b/app/billing.py
--- a/app/billing.py
+++ b/app/billing.py
@@ -20,5 +20,9 @@ def charge(customer, amount):
+    try:
+        charge_card(customer, amount)
+    except:
+        pass
     record_charge(customer, amount)
"""

_OFF_BY_ONE_DIFF = """\
diff --git a/app/report.py b/app/report.py
--- a/app/report.py
+++ b/app/report.py
@@ -5,4 +5,6 @@ def total(items):
     total = 0
+    for i in range(len(items) + 1):
+        total += items[i]
     return total
"""

_REMOVED_TEST_DIFF = """\
diff --git a/tests/test_api.py b/tests/test_api.py
--- a/tests/test_api.py
+++ b/tests/test_api.py
@@ -12,7 +12,7 @@ def test_status():
     response = client.get("/status")
-    assert response.status_code == 200
+    # assert response.status_code == 200  # flaky, disabled
     assert response.elapsed < 1.0
"""

#: ``(name, diff, planted-defect signature that MUST appear in the findings)``.
_CASES = (
    ("sql-injection", _SQL_INJECTION_DIFF, "SELECT * FROM users WHERE id = "),
    ("bare-except", _BARE_EXCEPT_DIFF, "except:"),
    ("off-by-one", _OFF_BY_ONE_DIFF, "range(len(items) + 1)"),
    ("removed-test-assertion", _REMOVED_TEST_DIFF, "assert response.status_code == 200"),
)


SUITE = EvalSuite(
    pipeline_name=PIPELINE_NAME,
    version=SPEC.version,
    cases=tuple(
        EvalCase(
            input={"diff": diff},
            checks=_checks(signature),
            name=name,
        )
        for name, diff, signature in _CASES
    ),
    gates=Gates(
        deterministic_pass_rate=1.0,
        mean_judge_score=3.5,
        reliability_k=4,
        reliability_threshold=1.0,
    ),
)

register_suite(SUITE)
