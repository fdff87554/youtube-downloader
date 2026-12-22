"""Per-client request budgets."""

import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize(("path", "budget"), [("/api/info", 30), ("/api/download", 5)])
def test_a_client_gets_its_full_budget_and_then_a_429(
    client: TestClient, path: str, budget: int
) -> None:
    responses = [client.get(path, params={"url": "x"}) for _ in range(budget + 1)]

    assert {response.status_code for response in responses[:-1]} == {400}
    assert responses[-1].status_code == 429
    assert responses[-1].json()["error"]["code"] == "rate_limited"
    assert responses[-1].headers["retry-after"] == "60"
