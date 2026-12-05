"""API tests. The pipeline and the summary LLM are stubbed, so no database,
no API key and no embedding model are needed. TestClient(app) is used WITHOUT
`with`, which deliberately skips the startup hook (tested separately below)."""
import datetime
import decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main


def make_final_state(**overrides):
    state = {
        "question": "How many customers are there?",
        "generated_sql": "SELECT COUNT(*) FROM customers",
        "execution_result": {"success": True, "columns": ["count"], "rows": [[5]]},
        "retry_count": 0,
        "last_error": "",
    }
    state.update(overrides)
    return state


@pytest.fixture
def client():
    return TestClient(main.app)


@pytest.fixture
def stub_pipeline(monkeypatch):
    """Replace the LangGraph pipeline; records the states it was invoked with."""
    stub = SimpleNamespace(final_state=make_final_state(), raises=None, invoked_with=[])

    def invoke(state):
        stub.invoked_with.append(state)
        if stub.raises:
            raise stub.raises
        return stub.final_state

    monkeypatch.setattr(main, "pipeline_app", SimpleNamespace(invoke=invoke))
    return stub


@pytest.fixture
def stub_summary(monkeypatch):
    stub = SimpleNamespace(text="There are 5 customers.", raises=None, states=[])

    def summarize(state):
        stub.states.append(state)
        if stub.raises:
            raise stub.raises
        return {"execution_result": {**state["execution_result"], "summary": stub.text}}

    monkeypatch.setattr(main, "summarize_node", summarize)
    return stub


# ---------------------------------------------------------------- /health ---
def test_health_endpoint(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


# ----------------------------------------------------------------- /query ---
def test_query_success_returns_sql_rows_and_summary(client, stub_pipeline, stub_summary):
    response = client.post("/query", json={"question": "How many customers are there?"})

    assert response.status_code == 200
    assert response.json() == {
        "question": "How many customers are there?",
        "success": True,
        "sql": "SELECT COUNT(*) FROM customers",
        "columns": ["count"],
        "rows": [[5]],
        "row_count": 1,
        "summary": "There are 5 customers.",
        "error": None,
        "retry_count": 0,
        "retried": False,
    }


def test_query_starts_the_pipeline_from_a_clean_state(client, stub_pipeline, stub_summary):
    client.post("/query", json={"question": "   How many customers?   "})

    state = stub_pipeline.invoked_with[0]
    assert state["question"] == "How many customers?"  # stripped
    assert state["retry_count"] == 0
    assert state["last_error"] == ""
    assert state["generated_sql"] == ""


def test_query_reports_when_a_retry_happened(client, stub_pipeline, stub_summary):
    stub_pipeline.final_state = make_final_state(retry_count=1)

    body = client.post("/query", json={"question": "How many customers?"}).json()

    assert body["success"] is True
    assert body["retried"] is True
    assert body["retry_count"] == 1


def test_query_returns_200_with_the_error_when_the_pipeline_gives_up(
    client, stub_pipeline, stub_summary
):
    stub_pipeline.final_state = make_final_state(
        generated_sql="SELECT * FROM custmers",
        execution_result={"success": False, "error": 'relation "custmers" does not exist'},
        retry_count=2,
    )

    response = client.post("/query", json={"question": "Show every customer"})
    body = response.json()

    assert response.status_code == 200
    assert body["success"] is False
    assert body["error"] == 'relation "custmers" does not exist'
    assert body["sql"] == "SELECT * FROM custmers"
    assert body["rows"] == []
    assert body["retried"] is True
    assert stub_summary.states == []  # nothing to summarize


def test_query_can_skip_the_summary(client, stub_pipeline, stub_summary):
    body = client.post(
        "/query", json={"question": "How many customers?", "include_summary": False}
    ).json()

    assert body["summary"] is None
    assert stub_summary.states == []


def test_query_still_succeeds_when_the_summary_llm_fails(client, stub_pipeline, stub_summary):
    stub_summary.raises = RuntimeError("rate limited")

    response = client.post("/query", json={"question": "How many customers?"})

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["summary"] is None


def test_summary_only_sees_a_sample_of_the_rows(client, stub_pipeline, stub_summary):
    many_rows = [[i] for i in range(50)]
    stub_pipeline.final_state = make_final_state(
        execution_result={"success": True, "columns": ["n"], "rows": many_rows}
    )

    body = client.post("/query", json={"question": "List numbers"}).json()

    assert body["row_count"] == 50
    assert len(body["rows"]) == 50
    assert len(stub_summary.states[0]["execution_result"]["rows"]) == main.MAX_SUMMARY_ROWS


def test_query_serializes_decimals_and_dates(client, stub_pipeline, stub_summary):
    stub_pipeline.final_state = make_final_state(
        execution_result={
            "success": True,
            "columns": ["price", "order_date"],
            "rows": [[decimal.Decimal("12.50"), datetime.date(2026, 1, 5)]],
        }
    )

    response = client.post("/query", json={"question": "Show prices and dates"})

    assert response.status_code == 200
    assert response.json()["rows"] == [[12.5, "2026-01-05"]]


def test_pipeline_crash_returns_500_without_leaking_details(client, stub_pipeline):
    stub_pipeline.raises = RuntimeError("gsk_SECRET_KEY leaked in a url")

    response = client.post("/query", json={"question": "How many customers?"})

    assert response.status_code == 500
    assert "SECRET" not in response.text
    assert "unexpectedly" in response.json()["detail"]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"question": ""},
        {"question": "   "},
        {"question": "hi"},
        {"question": "x" * 501},
        {"question": 123},
        {"include_summary": True},
    ],
    ids=["no body fields", "empty", "spaces", "too short", "too long", "not a string", "no question"],
)
def test_query_rejects_invalid_requests(client, stub_pipeline, payload):
    response = client.post("/query", json=payload)

    assert response.status_code == 422
    assert stub_pipeline.invoked_with == []  # the pipeline was never called


# ------------------------------------------------------------------- CORS ---
def preflight(client, origin):
    return client.options(
        "/query",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )


@pytest.mark.parametrize("origin", ["http://localhost:3000", "http://localhost:5173"])
def test_cors_allows_the_local_frontends(client, origin):
    response = preflight(client, origin)

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == origin


def test_cors_blocks_unknown_origins(client):
    response = preflight(client, "https://evil.example")

    assert "access-control-allow-origin" not in response.headers


def test_cors_origins_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example, https://b.example ,")

    assert main.get_cors_origins() == ["https://a.example", "https://b.example"]


# ---------------------------------------------------- startup vector store ---
class FakeCollection:
    def __init__(self, count):
        self._count = count

    def count(self):
        return self._count


def test_startup_embeds_the_schema_when_the_store_is_empty(monkeypatch):
    collection = FakeCollection(0)
    embedded = []

    def fake_embed():
        embedded.append(True)
        collection._count = 15

    monkeypatch.setattr(main, "init_vector_store", lambda: collection)
    monkeypatch.setattr(main, "embed_schema", fake_embed)

    assert main.ensure_vector_store_ready() == 15
    assert embedded == [True]


def test_startup_does_not_embed_twice(monkeypatch):
    embedded = []
    monkeypatch.setattr(main, "init_vector_store", lambda: FakeCollection(15))
    monkeypatch.setattr(main, "embed_schema", lambda: embedded.append(True))

    assert main.ensure_vector_store_ready() == 15
    assert embedded == []


def test_app_startup_runs_the_vector_store_check(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "ensure_vector_store_ready", lambda: calls.append(True) or 15)

    with TestClient(main.app) as started_client:  # `with` => lifespan runs
        assert started_client.get("/health").status_code == 200

    assert calls == [True]
