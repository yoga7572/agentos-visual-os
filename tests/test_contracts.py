import pytest

from server.contracts import SourceResult


def test_source_result_accepts_empty_and_ok():
    assert SourceResult.empty("not connected").status == "empty"
    assert SourceResult(status="ok", reason="fine").error_code == "none"


def test_source_result_accepts_degraded_partial_with_error_code():
    result = SourceResult(status="degraded", error_code="truncated", reason="limited", partial=True)
    assert result.partial is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status": "ok", "reason": "bad", "partial": True},
        {"status": "empty", "reason": "bad", "error_code": "parse_error"},
        {"status": "degraded", "reason": "bad", "error_code": "none"},
        {"status": "missing", "reason": "bad"},
        {"status": "error", "reason": "bad", "error_code": "bogus"},
    ],
)
def test_source_result_rejects_invariant_violations(kwargs):
    with pytest.raises(ValueError):
        SourceResult(**kwargs)
