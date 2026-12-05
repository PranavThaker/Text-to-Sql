"""Executor tests. The database session is faked, so no Postgres is needed
except for the two tests marked `integration` at the bottom."""
import os

import pytest

import pipeline.executor as executor


class FakeResult:
    def __init__(self, columns, rows):
        self._columns = columns
        self._rows = rows

    def keys(self):
        return self._columns

    def fetchall(self):
        return self._rows


class FakeSession:
    """Records every statement; can be told to fail on the real query."""

    def __init__(self, columns=("product_name",), rows=(("Laptop",),), error=None):
        self.executed = []
        self.closed = False
        self._result = FakeResult(list(columns), [tuple(r) for r in rows])
        self._error = error

    def execute(self, statement):
        sql = str(statement)
        self.executed.append(sql)
        if self._error and "statement_timeout" not in sql:
            raise self._error
        return self._result

    def close(self):
        self.closed = True


@pytest.fixture
def use_session(monkeypatch):
    def _install(session):
        monkeypatch.setattr(executor, "get_session", lambda: session)
        return session

    return _install


def test_appends_limit_when_missing(use_session):
    session = use_session(FakeSession())

    executor.execute_query("SELECT * FROM products;")

    assert session.executed[-1] == "SELECT * FROM products LIMIT 100"


def test_keeps_an_existing_limit(use_session):
    session = use_session(FakeSession())

    executor.execute_query("SELECT * FROM products LIMIT 5")

    assert session.executed[-1] == "SELECT * FROM products LIMIT 5"


def test_sets_statement_timeout_before_the_query(use_session):
    session = use_session(FakeSession())

    executor.execute_query("SELECT * FROM products")

    assert "statement_timeout" in session.executed[0]
    assert len(session.executed) == 2


def test_returns_columns_and_rows_as_plain_lists(use_session):
    use_session(FakeSession(columns=("product_name", "price"), rows=[("Laptop", 999)]))

    result = executor.execute_query("SELECT product_name, price FROM products")

    assert result == {
        "success": True,
        "columns": ["product_name", "price"],
        "rows": [["Laptop", 999]],
    }


def test_returns_error_instead_of_raising(use_session):
    use_session(FakeSession(error=Exception('column "nope" does not exist')))

    result = executor.execute_query("SELECT nope FROM products")

    assert result["success"] is False
    assert "does not exist" in result["error"]


@pytest.mark.parametrize("error", [None, Exception("boom")], ids=["on success", "on failure"])
def test_always_closes_the_session(use_session, error):
    session = use_session(FakeSession(error=error))

    executor.execute_query("SELECT * FROM products")

    assert session.closed is True


# ------------------------------------------------------------ integration --
@pytest.mark.integration
def test_readonly_database_user_rejects_writes():
    """Guardrail layer 2: even if a write reached the executor, Postgres refuses.

    Uses product_id = -1 so that, in the worst case (a misconfigured user),
    no real row is touched. Skipped when the database is not reachable.
    """
    if not os.getenv("READONLY_DATABASE_URL"):
        pytest.skip("READONLY_DATABASE_URL is not set")

    probe = executor.execute_query("SELECT 1")
    if not probe["success"]:
        pytest.skip("database is not reachable: " + probe["error"][:80])

    result = executor.execute_query("DELETE FROM products WHERE product_id = -1")

    assert result["success"] is False
    assert "permission denied" in result["error"].lower()
