from app.services.notification_service import DeferredEmail
from app.services.scheduler.base import JobResult, OUTCOME_NOOP, OUTCOME_SUCCESS


def test_jobresult_helpers():
    assert JobResult.noop().outcome == OUTCOME_NOOP
    ok = JobResult.ok({"generated": 2})
    assert ok.outcome == OUTCOME_SUCCESS
    assert ok.counts == {"generated": 2}
    assert ok.error is None
    bad = JobResult.failed("boom")
    assert bad.outcome == "failure"
    assert bad.error == "boom"


def test_jobresult_repr_leaves_out_email_addresses():
    email = DeferredEmail(1, "a@test.io", "t", "title", "body")
    result = JobResult.ok({"count": 1}, emails=[email])
    assert result.emails == [email]
    assert "a@test.io" not in repr(result)
