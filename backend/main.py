"""FastAPI entry point for the Text-to-SQL service (Phase 7).

Run from the backend/ folder:
    uvicorn main:app --reload --port 8000
Interactive docs: http://localhost:8000/docs
"""
import logging
import os
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

from pipeline.graph import app as pipeline_app, summarize_node
from retrieval.vector_store import embed_schema, init_vector_store

load_dotenv()

logger = logging.getLogger("text_to_sql.api")

# The API returns up to 100 rows (executor LIMIT), but the summary prompt only
# needs a sample - sending every row would waste tokens and slow the request.
MAX_SUMMARY_ROWS = 20


# --------------------------------------------------------------------------
# Startup: make sure the vector store is populated
# --------------------------------------------------------------------------
def ensure_vector_store_ready() -> int:
    """Embed the schema + example queries if the collection is empty.

    chromadb.Client() is an in-memory store, so every new process starts
    empty. Without this, retrieve_context() would return nothing and the LLM
    would be asked to write SQL with no schema context at all.
    """
    collection = init_vector_store()
    if collection.count() == 0:
        embed_schema()
    return collection.count()


@asynccontextmanager
async def lifespan(_: FastAPI):
    document_count = ensure_vector_store_ready()
    logger.info("Vector store ready with %d documents", document_count)
    yield


app = FastAPI(
    title="Text-to-SQL API",
    description="Ask questions in plain English; get validated SQL, results and a summary.",
    lifespan=lifespan,
)


# --------------------------------------------------------------------------
# CORS: origins come from the environment so Docker/production can change them
# --------------------------------------------------------------------------
def get_cors_origins() -> list[str]:
    raw = os.getenv("CORS_ORIGINS", "http://localhost:3000,http://localhost:5173")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)


# --------------------------------------------------------------------------
# Request / response models
# --------------------------------------------------------------------------
class QueryRequest(BaseModel):
    question: str = Field(..., max_length=500)
    include_summary: bool = True

    @field_validator("question")
    @classmethod
    def question_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 3:
            raise ValueError("question must contain at least 3 characters")
        return value


class QueryResponse(BaseModel):
    question: str
    success: bool
    sql: str = ""
    columns: list[str] = []
    rows: list[list[Any]] = []
    row_count: int = 0
    summary: Optional[str] = None
    error: Optional[str] = None
    retry_count: int = 0
    retried: bool = False


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
@app.get("/health")
def health():
    return {"status": "ok"}


def json_safe_rows(rows: list) -> list:
    """Postgres NUMERIC columns (prices, totals, AVG) come back as Decimal, which
    pydantic would send as strings like "12.50". Send real JSON numbers instead
    so the frontend can sort and format them. Dates are already sent as ISO text."""
    return [[float(v) if isinstance(v, Decimal) else v for v in row] for row in rows]


def build_summary(execution_result: dict) -> Optional[str]:
    """Ask the LLM for a plain-English summary. Never fails the request."""
    try:
        trimmed = {
            **execution_result,
            "rows": execution_result["rows"][:MAX_SUMMARY_ROWS],
        }
        updated = summarize_node({"execution_result": trimmed})
        return updated["execution_result"].get("summary")
    except Exception:
        logger.exception("Summary generation failed")
        return None


# A plain `def` (not `async def`) on purpose: the pipeline makes blocking LLM
# and database calls, and FastAPI runs sync routes in a worker thread so they
# don't freeze the event loop for other requests.
@app.post("/query", response_model=QueryResponse)
def query(request: QueryRequest):
    initial_state = {
        "question": request.question,
        "retrieved_context": {},
        "generated_sql": "",
        "execution_result": {},
        "retry_count": 0,
        "last_error": "",
    }

    try:
        final_state = pipeline_app.invoke(initial_state)
    except Exception:
        # Full details go to the server log; the client gets a generic message
        # so internals (API keys in URLs, stack traces, SQL) never leak.
        logger.exception("Pipeline crashed for question=%r", request.question)
        raise HTTPException(
            status_code=500,
            detail="The query pipeline failed unexpectedly. Please try again.",
        )

    execution_result = final_state.get("execution_result") or {}
    retry_count = final_state.get("retry_count", 0)
    sql = final_state.get("generated_sql", "")

    if execution_result.get("success") is True:
        rows = execution_result["rows"]
        summary = build_summary(execution_result) if request.include_summary else None
        return QueryResponse(
            question=request.question,
            success=True,
            sql=sql,
            columns=execution_result["columns"],
            rows=json_safe_rows(rows),
            row_count=len(rows),
            summary=summary,
            retry_count=retry_count,
            retried=retry_count > 0,
        )

    # The pipeline ran but could not produce a working query (after retries).
    # That's an answer the UI can display, not a server fault -> HTTP 200.
    return QueryResponse(
        question=request.question,
        success=False,
        sql=sql,
        error=execution_result.get("error", "Unknown error"),
        retry_count=retry_count,
        retried=retry_count > 0,
    )
