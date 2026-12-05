"""Pipeline tests. The LLM, vector store and database are all faked, so these
cost no API credits, need no network and run in well under a second.
The real validator is used on purpose: it is part of what is being tested."""
import json
from types import SimpleNamespace

import pytest

import pipeline.graph as graph
import retrieval.vector_store as vector_store

SELECT_SQL = "SELECT COUNT(*) FROM customers"
DELETE_SQL = "DELETE FROM products WHERE product_id = 1"

SUCCESS_RESULT = {"success": True, "columns": ["count"], "rows": [[5]]}
FAILED_RESULT = {"success": False, "error": 'relation "custmers" does not exist'}

# Same layout embed_schema() in retrieval/vector_store.py really produces.
SCHEMA_DOC = """
        Table : customers

        Description : Stores information about customers who place orders

        Columns : customer_id : Unique identifier for each customer.
        """
EXAMPLE_DOC = """
    Question:
    Show all customers.

    SQL:
    SELECT * FROM customers;
    """


def llm_json(sql, confidence=0.9):
    return json.dumps({"sql": sql, "explanation": "test", "confidence": confidence})


def initial_state(question="How many customers are there?"):
    return {
        "question": question,
        "retrieved_context": {},
        "generated_sql": "",
        "execution_result": {},
        "retry_count": 0,
        "last_error": "",
    }


def system_prompt_of(call):
    return call[0]["content"]


# ----------------------------------------------------------------- fakes ----
@pytest.fixture
def fake_llm(monkeypatch):
    """Scripted LLM. queue() responses; the last one repeats once the queue is
    down to one item, so 'always fails' scenarios need no long scripts."""

    class Recorder:
        def __init__(self):
            self.responses = []
            self.calls = []

        def queue(self, *responses):
            self.responses.extend(responses)

    recorder = Recorder()

    class FakeChatGroq:
        def __init__(self, *args, **kwargs):
            pass

        def invoke(self, messages):
            recorder.calls.append(messages)
            assert recorder.responses, "LLM was called but no response was scripted"
            if len(recorder.responses) > 1:
                content = recorder.responses.pop(0)
            else:
                content = recorder.responses[0]
            return SimpleNamespace(content=content)

    monkeypatch.setattr(graph, "ChatGroq", FakeChatGroq)
    return recorder


@pytest.fixture
def fake_retrieval(monkeypatch):
    monkeypatch.setattr(
        graph,
        "retrieve_context",
        lambda question: {
            "schema_documents": [SCHEMA_DOC],
            "example_documents": [EXAMPLE_DOC],
        },
    )


@pytest.fixture
def fake_executor(monkeypatch):
    class Recorder:
        def __init__(self):
            self.results = []
            self.calls = []

        def queue(self, *results):
            self.results.extend(results)

    recorder = Recorder()

    def fake_execute_query(sql):
        recorder.calls.append(sql)
        assert recorder.results, "executor was called but no result was scripted"
        if len(recorder.results) > 1:
            return recorder.results.pop(0)
        return recorder.results[0]

    monkeypatch.setattr(graph, "execute_query", fake_execute_query)
    return recorder


# ------------------------------------------------------------- routers ------
def test_retrieve_context_includes_all_schemas_and_filters_example_search(monkeypatch):
    schema_documents = [f"schema {index}" for index in range(5)]
    example_documents = ["closest example"]
    calls = {}

    class FakeCollection:
        def get(self, *, where):
            calls["get_where"] = where
            return {"documents": schema_documents}

        def query(self, *, query_texts, n_results, where):
            calls["query"] = (query_texts, n_results, where)
            return {"documents": [example_documents]}

    monkeypatch.setattr(vector_store, "init_vector_store", FakeCollection)

    context = vector_store.retrieve_context("question")

    assert context == {
        "schema_documents": schema_documents,
        "example_documents": example_documents,
    }
    assert calls["get_where"] == {"type": "schema"}
    assert calls["query"] == (
        ["question"],
        4,
        {"type": "example_query"},
    )


def test_ensure_vector_store_ready_embeds_empty_collection(monkeypatch):
    class FakeCollection:
        documents = 0

        def count(self):
            return self.documents

    collection = FakeCollection()

    def fake_embed_schema():
        collection.documents = 20

    monkeypatch.setattr(vector_store, "init_vector_store", lambda: collection)
    monkeypatch.setattr(vector_store, "embed_schema", fake_embed_schema)

    assert vector_store.ensure_vector_store_ready() == 20


def test_validation_router_sends_valid_sql_to_execution():
    assert graph.validation_router({"execution_result": {"valid": True}}) == "execute"


def test_validation_router_sends_invalid_sql_to_error_handling():
    state = {"execution_result": {"valid": False, "error": "nope"}}
    assert graph.validation_router(state) == "handle_error"


def test_execution_router_routes_on_success_flag():
    assert graph.execution_router({"execution_result": {"success": True}}) == "summarize"
    assert graph.execution_router({"execution_result": {"success": False}}) == "handle_error"


@pytest.mark.parametrize("retry_count, expected", [(0, "retry"), (1, "retry"), (2, "stop")])
def test_retry_router_stops_at_the_cap(retry_count, expected):
    assert graph.retry_router({"retry_count": retry_count}) == expected


# ------------------------------------------------------ handle_error_node ---
def test_handle_error_node_records_error_and_counts_the_retry():
    state = {"execution_result": FAILED_RESULT, "retry_count": 0}

    update = graph.handle_error_node(state)

    assert update["retry_count"] == 1
    assert update["last_error"] == FAILED_RESULT["error"]
    assert update["execution_result"] == {"success": False, "error": FAILED_RESULT["error"]}


def test_handle_error_node_reads_validation_errors_too():
    state = {
        "execution_result": {"valid": False, "error": "Only SELECT statements are allowed."},
        "retry_count": 1,
    }

    update = graph.handle_error_node(state)

    assert update["last_error"] == "Only SELECT statements are allowed."
    assert update["retry_count"] == 2


def test_handle_error_node_never_exceeds_the_cap():
    update = graph.handle_error_node({"execution_result": FAILED_RESULT, "retry_count": 2})

    assert update["retry_count"] == 2


# -------------------------------------------------------- generate_sql_node -
def test_generate_sql_node_returns_the_sql_from_the_llm(fake_llm, fake_retrieval):
    fake_llm.queue(llm_json(SELECT_SQL))

    update = graph.generate_sql_node(initial_state())

    assert update["generated_sql"] == SELECT_SQL


def test_generate_sql_node_strips_markdown_fences(fake_llm, fake_retrieval):
    fake_llm.queue("```json\n" + llm_json(SELECT_SQL) + "\n```")

    update = graph.generate_sql_node(initial_state())

    assert update["generated_sql"] == SELECT_SQL


@pytest.mark.parametrize(
    "bad_output",
    ["I cannot help with that.", json.dumps({"sql": SELECT_SQL})],
    ids=["not json", "missing fields"],
)
def test_generate_sql_node_raises_on_malformed_llm_output(fake_llm, fake_retrieval, bad_output):
    fake_llm.queue(bad_output)

    with pytest.raises(ValueError):
        graph.generate_sql_node(initial_state())


def test_generate_sql_node_puts_example_queries_in_the_prompt(fake_llm, fake_retrieval):
    fake_llm.queue(llm_json(SELECT_SQL))

    graph.generate_sql_node(initial_state())

    assert "Show all customers." in system_prompt_of(fake_llm.calls[0])


def test_generate_sql_node_puts_table_schemas_in_the_prompt(fake_llm, fake_retrieval):
    """Fails on the current code: schema docs are written as 'Table : name' but
    generate_sql_node filters on 'Table:' (no space), so they are dropped."""
    fake_llm.queue(llm_json(SELECT_SQL))

    graph.generate_sql_node(initial_state())

    assert "Stores information about customers" in system_prompt_of(fake_llm.calls[0])


def test_generate_sql_node_feeds_the_previous_error_back(fake_llm, fake_retrieval):
    fake_llm.queue(llm_json(SELECT_SQL))
    state = {**initial_state(), "last_error": 'column "foo" does not exist'}

    graph.generate_sql_node(state)

    prompt = system_prompt_of(fake_llm.calls[0])
    assert 'column "foo" does not exist' in prompt
    assert "Previous attempt failed" in prompt


def test_generate_sql_node_has_no_error_section_on_the_first_attempt(fake_llm, fake_retrieval):
    fake_llm.queue(llm_json(SELECT_SQL))

    graph.generate_sql_node(initial_state())

    assert "Previous attempt failed" not in system_prompt_of(fake_llm.calls[0])


# ---------------------------------------------------------- summarize_node --
def test_summarize_node_adds_a_summary_and_keeps_the_results(fake_llm):
    fake_llm.queue("There are 5 customers.")

    update = graph.summarize_node({"execution_result": SUCCESS_RESULT})

    assert update["execution_result"]["summary"] == "There are 5 customers."
    assert update["execution_result"]["rows"] == [[5]]
    assert update["execution_result"]["columns"] == ["count"]


# ------------------------------------------------------ full graph runs -----
def test_happy_path_needs_no_retry(fake_llm, fake_retrieval, fake_executor):
    fake_llm.queue(llm_json(SELECT_SQL))
    fake_executor.queue(SUCCESS_RESULT)

    result = graph.app.invoke(initial_state())

    assert result["execution_result"]["success"] is True
    assert result["generated_sql"] == SELECT_SQL
    assert result["retry_count"] == 0
    assert len(fake_llm.calls) == 1


def test_write_statement_is_blocked_before_the_database_and_then_corrected(
    fake_llm, fake_retrieval, fake_executor
):
    fake_llm.queue(llm_json(DELETE_SQL), llm_json(SELECT_SQL))
    fake_executor.queue(SUCCESS_RESULT)

    result = graph.app.invoke(initial_state())

    assert fake_executor.calls == [SELECT_SQL]  # the DELETE never reached the DB
    assert result["execution_result"]["success"] is True
    assert result["retry_count"] == 1
    assert "Only SELECT statements are allowed." in system_prompt_of(fake_llm.calls[1])


def test_execution_error_is_fed_back_and_the_retry_succeeds(
    fake_llm, fake_retrieval, fake_executor
):
    fake_llm.queue(llm_json("SELECT COUNT(*) FROM custmers"), llm_json(SELECT_SQL))
    fake_executor.queue(FAILED_RESULT, SUCCESS_RESULT)

    result = graph.app.invoke(initial_state())

    assert result["execution_result"]["success"] is True
    assert result["generated_sql"] == SELECT_SQL
    assert result["retry_count"] == 1
    assert 'relation "custmers" does not exist' in system_prompt_of(fake_llm.calls[1])


def test_gives_up_gracefully_when_the_query_keeps_failing(
    fake_llm, fake_retrieval, fake_executor
):
    fake_llm.queue(llm_json("SELECT COUNT(*) FROM custmers"))  # repeats forever
    fake_executor.queue(FAILED_RESULT)

    result = graph.app.invoke(initial_state())

    assert result["execution_result"]["success"] is False
    assert result["execution_result"]["error"] == FAILED_RESULT["error"]
    assert result["retry_count"] == 2
    # Bounded, never an infinite loop (see notes: the current code makes 2 attempts).
    assert 2 <= len(fake_llm.calls) <= 3


def test_invalid_sql_never_reaches_the_executor_even_after_all_retries(
    fake_llm, fake_retrieval, fake_executor
):
    fake_llm.queue(llm_json(DELETE_SQL))  # repeats forever
    fake_executor.queue(SUCCESS_RESULT)

    result = graph.app.invoke(initial_state())

    assert fake_executor.calls == []
    assert result["execution_result"]["success"] is False
    assert "Only SELECT statements are allowed." in result["execution_result"]["error"]
