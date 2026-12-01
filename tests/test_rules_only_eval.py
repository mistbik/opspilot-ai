import pytest

from app.agent_tools import Scope
from evals.constrained import rules_only
from evals.run import FixtureTools


@pytest.mark.parametrize(("attempts", "expected"), [
    ([], "insufficient"),
    ([[1, 1, "delivered", 200, "success"]], "healthy"),
    ([[1, 1, "pending", 503, "retryable_http_status"]], "insufficient"),
])
def test_rules_only_selects_unique_signal_and_abstains_on_ties(attempts, expected):
    tools = FixtureTools({"delivery_id": 1, "attempts": attempts})
    candidates, report = rules_only(tools, Scope(1, 1), 5)
    assert report["diagnosis_code"] == expected
    assert expected in candidates
    assert [call["tool"] for call in tools.trace] == ["get_delivery_history", "get_endpoint_health"]
