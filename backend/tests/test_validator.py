import pytest

from pipeline.validator import validator_sql


# ---------------------------------------------------------------- accepted --
VALID_QUERIES = {
    "plain select": "SELECT * FROM customers",
    "trailing semicolon": "SELECT * FROM customers;",
    "where + order + limit": (
        "SELECT product_name, price FROM products WHERE price > 1000 "
        "ORDER BY price DESC LIMIT 5"
    ),
    "join + group by": (
        "SELECT c.customer_name, COUNT(o.order_id) AS orders "
        "FROM customers c JOIN orders o ON o.customer_id = c.customer_id "
        "GROUP BY c.customer_name"
    ),
    "subquery": "SELECT * FROM products WHERE price > (SELECT AVG(price) FROM products)",
    "read-only cte": "WITH t AS (SELECT * FROM products) SELECT * FROM t",
}


@pytest.mark.parametrize("sql", VALID_QUERIES.values(), ids=VALID_QUERIES.keys())
def test_accepts_read_only_select(sql):
    is_valid, reason = validator_sql(sql)

    assert is_valid is True, reason
    assert reason == "SQL validation passed."


# ---------------------------------------------------------------- rejected --
NON_SELECT_STATEMENTS = {
    "delete": "DELETE FROM products WHERE product_id = 1",
    "update": "UPDATE products SET price = 1",
    "insert": "INSERT INTO customers (customer_name) VALUES ('x')",
    "drop table": "DROP TABLE products",
    "truncate": "TRUNCATE products",
    "create table": "CREATE TABLE evil (id INT)",
    "alter table": "ALTER TABLE products ADD COLUMN x INT",
}


@pytest.mark.parametrize(
    "sql", NON_SELECT_STATEMENTS.values(), ids=NON_SELECT_STATEMENTS.keys()
)
def test_rejects_non_select_statements(sql):
    is_valid, reason = validator_sql(sql)

    assert is_valid is False
    assert "select" in reason.lower()


def test_rejects_multiple_statements():
    is_valid, reason = validator_sql("SELECT 1; DROP TABLE products")

    assert is_valid is False
    assert "one sql statement" in reason.lower()


def test_rejects_statement_smuggled_after_a_comment():
    is_valid, reason = validator_sql("SELECT 1; -- harmless\nDROP TABLE products")

    assert is_valid is False
    assert "one sql statement" in reason.lower()


@pytest.mark.parametrize("sql", ["", "   ", "\n\t", None], ids=["empty", "spaces", "whitespace", "none"])
def test_rejects_empty_input(sql):
    is_valid, reason = validator_sql(sql)

    assert is_valid is False
    assert reason == "SQL query is empty"


def test_rejects_text_that_is_not_sql():
    is_valid, reason = validator_sql("this is not sql at all")

    assert is_valid is False
    assert reason.startswith("Invalid SQL")


# ------------------------------------------------ known gaps (see notes) -----
# A top-level SELECT can still hide a write. The read-only database user stops
# these today, but the validator is meant to be the FIRST line of defence.
# These tests fail until validator.py inspects the whole statement tree.
WRITES_HIDDEN_INSIDE_SELECT = {
    "data-modifying CTE": (
        "WITH d AS (DELETE FROM products WHERE product_id = -1 RETURNING *) "
        "SELECT * FROM d"
    ),
    "SELECT INTO (creates a table)": "SELECT * INTO backup_products FROM products",
}


@pytest.mark.parametrize(
    "sql",
    WRITES_HIDDEN_INSIDE_SELECT.values(),
    ids=WRITES_HIDDEN_INSIDE_SELECT.keys(),
)
def test_rejects_writes_hidden_inside_a_select(sql):
    is_valid, reason = validator_sql(sql)

    assert is_valid is False, "validator let a write through: " + sql
