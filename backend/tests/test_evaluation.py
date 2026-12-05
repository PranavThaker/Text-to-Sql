from types import SimpleNamespace

import evaluation.evaluate as evaluate


def test_rate_limit_waits_then_retries_same_test(monkeypatch):
    attempts = []
    sleeps = []

    def invoke(state):
        attempts.append(state["question"])
        if len(attempts) == 1:
            raise RuntimeError("Error code: 429 - rate_limit_exceeded")
        return {"generated_sql": "SELECT 1"}

    monkeypatch.setattr(evaluate, "app", SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(evaluate.time, "sleep", sleeps.append)
    state = {"question": "List customers"}

    result = evaluate.invoke_with_rate_limit_retry(state, 1, 40)

    assert result == {"generated_sql": "SELECT 1"}
    assert attempts == ["List customers", "List customers"]
    assert sleeps == [60]
