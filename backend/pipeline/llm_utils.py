import json
import os
import re
from functools import lru_cache

from langchain_groq import ChatGroq

from pipeline.schemas import SQLResponse

MODEL_NAME = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b")

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"```(?:json|sql)?", re.IGNORECASE)


@lru_cache(maxsize=None)
def get_llm(max_tokens: int = 600):
    """One client per token budget, created once. temperature=0 makes the
    benchmark repeatable (same question -> same SQL, as far as the API allows)."""
    return ChatGroq(model=MODEL_NAME, max_tokens=max_tokens, temperature=0, max_retries=0)


def _as_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):          # some providers return content blocks
        return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content)


def extract_json(content) -> dict:
    text = _FENCE.sub("", _THINK.sub("", _as_text(content))).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found in the model output")
    return json.loads(text[start:end + 1])


def parse_sql_response(content) -> SQLResponse:
    return SQLResponse(**extract_json(content))