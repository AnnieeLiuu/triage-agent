"""FastMCP server providing read-only observability tools and gated eval-case capture.

Every tool returns a JSON object (or list) that the triage model reads directly, so:
- Errors use one shape (`_tool_error`): `error` (what happened), `error_type`, `retryable` and `next_step`.
- Empty results say so (`no_results: true` + `message` + `next_step`) instead of returning a bare `[]`.
- Silently clamped arguments or cut-off results are reported in `notes`.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any

import httpx
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

load_dotenv()

mcp = FastMCP("pickforme-ops")

DEFAULT_EVAL_CASES_DIR = Path("evals/cases")

TOOL_PERMISSIONS: dict[str, str] = {
    "fetch_failed_traces": "READ",
    "get_trace_spans": "READ",
    "get_observation_detail": "READ",
    "check_neon_health": "READ",
    "get_recent_agent_runs": "READ",
    "get_agent_step_detail": "READ",
    "get_agent_llm_calls": "READ",
    "check_llm_providers": "READ",
    "list_pickforme_files": "READ",
    "search_pickforme_code": "READ",
    "read_pickforme_file": "READ",
    "save_eval_case": "WRITE",
}


PICKFORME_ROOT_TRACE_NAME = "handle-user-request"
TRACE_SPANS_LIMIT = 50
# Before PickForMe#2 (deployed 2026-12-23T02:20Z) generations were created after the LLM call ended and read ~1 ms;
# real LLM calls take far longer (the shortest seen since the fix is ~1.2 s), so under 10 ms means an old-style record.
GENERATION_OLD_STYLE_MS = 10
GENERATION_OLD_STYLE_NOTE = (
    "duration_ms under 10 ms on a GENERATION span is an old-style PickForMe record (runs before 2026-12-23T02:20Z), "
    "not the LLM call time; use get_agent_llm_calls latency_ms instead."
)
DETAIL_MAX = 300

LANGFUSE = "Langfuse"
NEON = "Neon Postgres"
GITHUB = "GitHub"


# ---------------------------------------------------------------------------
# Shared result helpers: errors, empty results, clamped arguments
# ---------------------------------------------------------------------------


def _tool_error(error_type: str, message: str, *, retryable: bool, next_step: str, **context: Any) -> dict[str, Any]:
    """Uniform error payload: what happened, whether retrying can help, and what the model should do next."""
    return {"error": message, "error_type": error_type, "retryable": retryable, "next_step": next_step, **context}


def _config_error(missing: str, **context: Any) -> dict[str, Any]:
    """A required environment variable is missing: retrying cannot help, only the operator can fix it."""
    return _tool_error(
        "config",
        f"{missing} is not configured in the triage-agent environment.",
        retryable=False,
        next_step=f"Do not retry. Tell the user to set {missing} (.env locally, Cloud Run env vars in production).",
        **context,
    )


def _no_results(message: str, next_step: str, **context: Any) -> dict[str, Any]:
    """The call worked but found nothing; say so, so the model can tell 'no data' from 'wrong query'."""
    return {"no_results": True, "message": message, "next_step": next_step, **context}


def _exception_error(
    exc: BaseException,
    service: str,
    *,
    not_found_next_step: str | None = None,
    bad_argument_next_step: str | None = None,
    connection_next_step: str | None = None,
    **context: Any,
) -> dict[str, Any]:
    """Classify an exception from httpx or psycopg into a `_tool_error` with a retry decision and a next step."""
    detail = f"{type(exc).__name__}: {exc}"[:DETAIL_MAX]

    if isinstance(exc, httpx.TimeoutException):
        return _tool_error(
            "timeout",
            f"{service} did not respond in time.",
            retryable=True,
            next_step=f"Retry once. If it times out again, report {service} as slow or unreachable.",
            detail=detail,
            **context,
        )
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 403 and exc.response.headers.get("x-ratelimit-remaining") == "0":
            return _tool_error(
                "rate_limited",
                f"{service} API rate limit reached (HTTP 403).",
                retryable=False,
                next_step="Do not retry now; continue with other tools. Setting GITHUB_TOKEN raises the GitHub limit.",
                detail=detail,
                **context,
            )
        if status in (401, 403):
            return _tool_error(
                "auth",
                f"{service} rejected the credentials (HTTP {status}).",
                retryable=False,
                next_step=f"Do not retry. Tell the user to check the {service} credentials in the triage-agent environment.",
                detail=detail,
                **context,
            )
        if status == 404:
            return _tool_error(
                "not_found",
                f"{service} has no such resource (HTTP 404).",
                retryable=False,
                next_step=not_found_next_step or "Do not retry with the same arguments; check the id or path.",
                detail=detail,
                **context,
            )
        if status == 429:
            return _tool_error(
                "rate_limited",
                f"{service} is rate limiting requests (HTTP 429).",
                retryable=True,
                next_step="Wait a few seconds and retry once; if still limited, report it and continue with other tools.",
                detail=detail,
                **context,
            )
        if status >= 500:
            return _tool_error(
                "upstream_error",
                f"{service} returned a server error (HTTP {status}).",
                retryable=True,
                next_step=f"Retry once. If it fails again, report that {service} is having problems.",
                detail=detail,
                **context,
            )
        return _tool_error(
            "bad_argument",
            f"{service} rejected the request (HTTP {status}).",
            retryable=False,
            next_step=bad_argument_next_step
            or "Do not retry with the same arguments; fix them according to the tool's parameter descriptions.",
            detail=detail,
            **context,
        )
    if isinstance(exc, httpx.TransportError):
        return _tool_error(
            "network",
            f"Could not reach {service}.",
            retryable=True,
            next_step=f"Retry once. If it fails again, report that {service} is unreachable from the triage agent.",
            detail=detail,
            **context,
        )

    # psycopg errors, matched by class name so this module does not import psycopg at load time.
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & {"UndefinedTable", "UndefinedColumn"}:
        return _tool_error(
            "schema",
            f"{service} is missing a table or column this tool needs.",
            retryable=False,
            next_step="Do not retry. Tell the user to run PickForMe `python -m src.db.init_db` to create the schema.",
            detail=detail,
            **context,
        )
    if "DataError" in names:
        return _tool_error(
            "bad_argument",
            f"{service} rejected an argument value.",
            retryable=False,
            next_step=bad_argument_next_step
            or "Do not retry with the same arguments; check the value formats (run_id must be a hyphenated UUID).",
            detail=detail,
            **context,
        )
    if "OperationalError" in names:
        return _tool_error(
            "connection",
            f"Could not connect to or query {service}.",
            retryable=True,
            next_step=connection_next_step
            or "Retry once (Neon may be waking up from idle). If it fails again, call check_neon_health and report the result.",
            detail=detail,
            **context,
        )
    return _tool_error(
        "unexpected",
        f"{service} call failed unexpectedly.",
        retryable=False,
        next_step="Do not retry with the same arguments. Report the detail to the user.",
        detail=detail,
        **context,
    )


def _clamp(value: int, low: int, high: int, name: str, notes: list[str]) -> int:
    """Clamp an integer argument and record a note when the requested value was changed."""
    clamped = max(low, min(value, high))
    if clamped != value:
        notes.append(f"{name}={value} was changed to {clamped} (allowed range {low}-{high}).")
    return clamped


def _with_notes(payload: dict[str, Any], notes: list[str]) -> dict[str, Any]:
    if notes:
        payload["notes"] = notes
    return payload


def _looks_like_trace_id(value: str | None) -> bool:
    return bool(value) and re.fullmatch(r"[0-9a-fA-F]{32}", str(value).strip()) is not None


def _trace_id_passed_as_run_id(run_id: str, **context: Any) -> dict[str, Any]:
    return _tool_error(
        "bad_argument",
        f"'{run_id}' looks like a Langfuse trace id (32 hex chars), not a Neon run_id.",
        retryable=False,
        next_step="Pass the hyphenated UUID run_id instead: get it from get_trace_spans(trace_id) -> run_id.",
        **context,
    )


# ---------------------------------------------------------------------------
# Id helpers
# ---------------------------------------------------------------------------


def _trace_id_for_run(run_id: Any) -> str | None:
    """PickForMe Langfuse trace id = sha256(str(run_id)) 前 16 bytes (hex)，與 Langfuse.create_trace_id(seed=run_id) 相同。

    PickForMe (src/services/telemetry.py: trace_id_for_run) 以 Neon run_id 推導 trace id；此處以 hashlib 重算，
    不依賴本機安裝的 Langfuse SDK 版本。
    """
    if not run_id:
        return None
    return hashlib.sha256(str(run_id).encode("utf-8")).digest()[:16].hex()


def _resolve_trace_id(value: str) -> tuple[str, str | None]:
    """把 get_trace_spans 的輸入解析成 (Langfuse trace id, Neon run_id 或 None)。

    帶連字號、可解析為 UUID 的字串視為 PickForMe Neon run_id，正規化後換算 trace id；
    Langfuse trace id 為 32 位小寫 hex（無連字號），32 位 hex 一律轉小寫；其餘輸入原樣當 trace id 查詢。
    """
    text = (value or "").strip()
    if "-" in text:
        try:
            run_id = str(uuid.UUID(text))
        except ValueError:
            return text, None
        return _trace_id_for_run(run_id) or text, run_id
    if re.fullmatch(r"[0-9a-fA-F]{32}", text):
        return text.lower(), None
    return text, None


def _run_id_from_metadata(metadata: Any) -> str | None:
    """取出 Langfuse observation metadata 中的 PickForMe run_id (Neon agent_runs.run_id)。"""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return None
    if isinstance(metadata, dict):
        value = metadata.get("run_id")
        if value:
            return str(value)
    return None


def _duration_ms(start: Any, end: Any) -> float | None:
    """Milliseconds between two ISO timestamps, or None if either is missing or unparsable."""
    if not start or not end:
        return None
    try:
        start_dt = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        end_dt = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
    except ValueError:
        return None
    return round((end_dt - start_dt).total_seconds() * 1000, 1)


# ---------------------------------------------------------------------------
# Payload shaping helpers
# ---------------------------------------------------------------------------


def _get_langfuse_auth() -> tuple[str, str, str] | None:
    """Return (public_key, secret_key, host) from env, or None if unconfigured."""
    public_key = os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()
    secret_key = os.getenv("LANGFUSE_SECRET_KEY", "").strip()
    host = os.getenv("LANGFUSE_HOST", "https://cloud.langfuse.com").strip().rstrip("/")
    if not public_key or not secret_key:
        return None
    return public_key, secret_key, host


def _truncate_io(value: Any, max_chars: int = 1500) -> Any:
    """Truncate large observation input/output payloads to protect LLM context."""
    if value is None:
        return None
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(text) <= max_chars:
        return value
    return text[:max_chars] + f"... [truncated {len(text) - max_chars} chars]"


def _compact_io(value: Any, max_str_chars: int = 240, max_list_items: int = 20) -> Any:
    """Recursively compact large strings/lists while preserving all short fields and JSON structure."""
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                return _compact_io(parsed, max_str_chars=max_str_chars, max_list_items=max_list_items)
            except ValueError:
                pass
        if len(value) <= max_str_chars:
            return value
        return value[:max_str_chars] + f"... [truncated {len(value) - max_str_chars} chars; use detail tool for full text]"
    if isinstance(value, dict):
        return {k: _compact_io(v, max_str_chars=max_str_chars, max_list_items=max_list_items) for k, v in value.items()}
    if isinstance(value, list):
        compacted = [_compact_io(item, max_str_chars=max_str_chars, max_list_items=max_list_items) for item in value[:max_list_items]]
        if len(value) > max_list_items:
            compacted.append(f"... [{len(value) - max_list_items} more items; use detail tool for full list]")
        return compacted
    return value


def _paginate_text(value: Any, offset: int = 0, max_chars: int = 8000) -> dict[str, Any]:
    """Serialize any payload and slice a bounded window for on-demand detail inspection."""
    if value is None:
        return {"content": None, "offset": 0, "returned_chars": 0, "total_chars": 0, "has_more": False}
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    safe_offset = max(0, offset)
    safe_max = max(200, min(max_chars, 20000))
    chunk = text[safe_offset : safe_offset + safe_max]
    total = len(text)
    return {
        "content": chunk,
        "offset": safe_offset,
        "returned_chars": len(chunk),
        "total_chars": total,
        "has_more": (safe_offset + len(chunk)) < total,
    }


def _fetch_observations(params: dict[str, Any]) -> list[dict[str, Any]]:
    """Query Langfuse v2 observations API with explicit timeout."""
    auth_info = _get_langfuse_auth()
    if auth_info is None:
        raise ValueError("LANGFUSE_PUBLIC_KEY or LANGFUSE_SECRET_KEY is not configured.")
    public_key, secret_key, host = auth_info
    resp = httpx.get(
        f"{host}/api/public/v2/observations",
        params=params,
        auth=(public_key, secret_key),
        timeout=10.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    return list(payload.get("data", []))


# ---------------------------------------------------------------------------
# Langfuse tools
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def fetch_failed_traces(
    limit: Annotated[int, Field(description="Max traces to return, 1-50. Default 10.")] = 10,
    days: Annotated[int, Field(description="Look-back window in days from now, at least 1. Default 7.")] = 7,
    only_errors: Annotated[
        bool,
        Field(
            description="True (default): only traces that have an ERROR-level observation. "
            "False: all recent traces, failed or not."
        ),
    ] = True,
) -> dict[str, Any]:
    """List recent PickForMe requests from Langfuse, failed ones by default, one row per trace (newest data first).

    Use when: finding which request failed or was slow, or getting a trace_id / run_id to dig into.
    Don't use for: the steps of one known request (use get_trace_spans, or get_recent_agent_runs with run_id),
    or full LLM prompts (Langfuse keeps summaries only; use get_agent_llm_calls).

    Returns: {"traces": [...], "count", "only_errors", "days", "scanned_observations"}. Each trace has
    trace_id, run_id (Neon agent_runs.run_id, may be null), name, level, status_message,
    start_time (UTC ISO 8601), input_preview / output_preview (cut at 300 chars), observation_count, has_error.
    Nothing found: {"no_results": true, "message", "next_step"}. Errors: {"error", "error_type", "retryable", "next_step"}.
    """
    if _get_langfuse_auth() is None:
        return _config_error("LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY")

    notes: list[str] = []
    safe_limit = _clamp(limit, 1, 50, "limit", notes)
    safe_days = _clamp(days, 1, 365, "days", notes)

    now = datetime.now(timezone.utc)
    from_iso = (now - timedelta(days=safe_days)).isoformat().replace("+00:00", "Z")
    to_iso = now.isoformat().replace("+00:00", "Z")

    observation_limit = max(1, min(safe_limit * 5, 100))
    params: dict[str, Any] = {
        "fields": "core,basic,io,metadata",
        "fromStartTime": from_iso,
        "toStartTime": to_iso,
        "limit": observation_limit,
    }
    if only_errors:
        params["level"] = "ERROR"

    try:
        observations = _fetch_observations(params)
    except Exception as exc:
        return _exception_error(exc, LANGFUSE)

    grouped: dict[str, dict[str, Any]] = {}
    for obs in observations:
        trace_id = obs.get("traceId")
        if not trace_id:
            continue
        level = str(obs.get("level") or "DEFAULT").upper()
        status_msg = obs.get("statusMessage") or ""
        is_error = level == "ERROR" or bool(status_msg)

        entry = grouped.setdefault(
            trace_id,
            {
                "trace_id": trace_id,
                "name": obs.get("name"),
                "level": level,
                "status_message": status_msg,
                "start_time": obs.get("startTime"),
                "input_preview": _truncate_io(obs.get("input"), max_chars=300),
                "output_preview": _truncate_io(obs.get("output"), max_chars=300),
                "observation_count": 0,
                "has_error": False,
                "run_id": None,
            },
        )
        entry["observation_count"] += 1
        run_id = _run_id_from_metadata(obs.get("metadata"))
        if run_id and not entry["run_id"]:
            entry["run_id"] = run_id
        # Prefer root observation's input/output when available
        # (以 trace_context 建立的 PickForMe root 可能帶遠端 parent id，因此也以名稱辨識)
        is_root = obs.get("parentObservationId") is None or obs.get("name") == PICKFORME_ROOT_TRACE_NAME
        if is_root and obs.get("input") is not None:
            entry["input_preview"] = _truncate_io(obs.get("input"), max_chars=300)
            entry["output_preview"] = _truncate_io(obs.get("output"), max_chars=300)
            entry["name"] = obs.get("name") or entry["name"]
        if is_error:
            entry["has_error"] = True
            entry["level"] = "ERROR"
            if status_msg:
                entry["status_message"] = status_msg

    traces = list(grouped.values())
    if only_errors:
        traces = [t for t in traces if t["has_error"]]
    traces = traces[:safe_limit]

    if len(observations) >= observation_limit:
        notes.append(
            f"Only the newest {observation_limit} observations were scanned, so older traces in the window "
            "may be missing and observation_count may be partial."
        )

    if not traces:
        return _with_notes(
            _no_results(
                f"No {'failed ' if only_errors else ''}traces in Langfuse in the last {safe_days} days.",
                "Increase days, or set only_errors=False to list all recent traces. "
                "If you expected a specific request, look it up in Neon with get_recent_agent_runs.",
                only_errors=only_errors,
                days=safe_days,
            ),
            notes,
        )

    return _with_notes(
        {
            "traces": traces,
            "count": len(traces),
            "only_errors": only_errors,
            "days": safe_days,
            "scanned_observations": len(observations),
        },
        notes,
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_trace_spans(
    trace_id: Annotated[
        str,
        Field(
            description="Either a Langfuse trace id (32 hex chars, e.g. '07ca46f515dae70be7a0fc4b1d32b11c') "
            "or a PickForMe Neon run_id (hyphenated UUID, e.g. '85c50892-b445-4b7f-8b6b-3b2a3a2b22e0'), "
            "which is converted to its trace id first."
        ),
    ],
    days: Annotated[int, Field(description="Look-back window in days from now, at least 1. Default 7.")] = 7,
) -> dict[str, Any]:
    """Fetch the spans (observations) of one PickForMe request from Langfuse, ordered by start time.

    Use when: you know which request to inspect and need its step order, timings, levels, errors and token usage.
    Don't use for: finding which request failed (use fetch_failed_traces), full step input/output
    (use get_agent_step_detail) or full LLM prompts (use get_agent_llm_calls); span input/output here is compacted.

    Returns: trace_id, run_id, trace_id_source ("input" or "derived_from_run_id"), span_count and spans[].
    Each span: id (use with get_observation_detail), parent_observation_id, name, type, level, status_message,
    start_time / end_time (UTC ISO 8601), duration_ms (computed from start/end), latency (raw Langfuse value),
    input / output (strings cut at 240 chars, lists at 20 items), usage (input/output/total tokens).
    GENERATION spans: for runs created at or after 2026-12-23T02:20Z, duration_ms is the LLM call time.
    A GENERATION duration_ms under 10 ms is an old-style record (PickForMe used to create the generation after
    the call ended) and carries a duration_note; for those, use get_agent_llm_calls latency_ms instead.
    At most 50 spans are returned; possibly_truncated=true means there may be more.
    No spans: no_results=true with a next_step. Errors: {"error", "error_type", "retryable", "next_step"}.
    """
    if _get_langfuse_auth() is None:
        return _config_error("LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY")

    notes: list[str] = []
    safe_days = _clamp(days, 1, 365, "days", notes)
    trace_id, input_run_id = _resolve_trace_id(trace_id)
    trace_id_source = "derived_from_run_id" if input_run_id else "input"
    ids = {"trace_id": trace_id, "run_id": input_run_id, "trace_id_source": trace_id_source}

    now = datetime.now(timezone.utc)
    from_iso = (now - timedelta(days=safe_days)).isoformat().replace("+00:00", "Z")
    to_iso = now.isoformat().replace("+00:00", "Z")

    try:
        observations = _fetch_observations(
            {
                "fields": "core,basic,io,metadata,usage",
                "traceId": trace_id,
                "fromStartTime": from_iso,
                "toStartTime": to_iso,
                "limit": TRACE_SPANS_LIMIT,
            }
        )
    except Exception as exc:
        return _exception_error(exc, LANGFUSE, **ids)

    observations.sort(key=lambda obs: str(obs.get("startTime") or ""))
    spans = [
        {
            "id": obs.get("id"),
            "parent_observation_id": obs.get("parentObservationId"),
            "name": obs.get("name"),
            "type": obs.get("type"),
            "level": obs.get("level"),
            "status_message": obs.get("statusMessage"),
            "latency": obs.get("latency"),
            "duration_ms": _duration_ms(obs.get("startTime"), obs.get("endTime")),
            "start_time": obs.get("startTime"),
            "end_time": obs.get("endTime"),
            "input": _compact_io(obs.get("input")),
            "output": _compact_io(obs.get("output")),
            "usage": {
                "input": obs.get("inputUsage"),
                "output": obs.get("outputUsage"),
                "total": obs.get("totalUsage"),
                "details": obs.get("usageDetails"),
            },
        }
        for obs in observations
    ]
    for span in spans:
        if span["type"] == "GENERATION" and span["duration_ms"] is not None and span["duration_ms"] < GENERATION_OLD_STYLE_MS:
            span["duration_note"] = GENERATION_OLD_STYLE_NOTE
    run_id = next((rid for rid in (_run_id_from_metadata(obs.get("metadata")) for obs in observations) if rid), None)
    result: dict[str, Any] = {
        **ids,
        "run_id": run_id or input_run_id,
        "span_count": len(spans),
        "spans": spans,
    }

    if not spans:
        result.update(
            _no_results(
                f"Langfuse has no spans for trace {trace_id} in the last {safe_days} days.",
                "Check the id (32-hex trace id or hyphenated Neon run_id). If the request is older, increase days. "
                "A request from the last minute may not be ingested yet: retry once after about 30 seconds. "
                "Neon may still have the run: try get_recent_agent_runs.",
            )
        )
    elif len(spans) >= TRACE_SPANS_LIMIT:
        result["possibly_truncated"] = True
        notes.append(
            f"Langfuse returned the maximum of {TRACE_SPANS_LIMIT} spans; later spans may be missing. "
            "Use get_recent_agent_runs(run_id=...) for the full step list from Neon."
        )
    return _with_notes(result, notes)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_observation_detail(
    observation_id: Annotated[
        str, Field(description="A span id from get_trace_spans spans[].id. Not a trace id and not a run_id.")
    ],
    offset: Annotated[int, Field(description="Character offset to start reading from, 0 or more. Default 0.")] = 0,
    max_chars: Annotated[int, Field(description="Characters to return per field, 200-20000. Default 8000.")] = 8000,
) -> dict[str, Any]:
    """Fetch the full input/output of one Langfuse observation (span), in pages.

    Use when: a span from get_trace_spans shows "[truncated" and you need the rest of what Langfuse stored.
    Don't use for: full PickForMe LLM prompts or completions (Langfuse keeps summaries only; use get_agent_llm_calls),
    or full step input/output (use get_agent_step_detail).

    Returns: id, trace_id, name, type, level, status_message, and input / output, each as
    {content, offset, returned_chars, total_chars, has_more}. If has_more is true, call again with
    offset = offset + returned_chars. Errors: {"error", "error_type", "retryable", "next_step"}.
    """
    auth_info = _get_langfuse_auth()
    if auth_info is None:
        return _config_error("LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY", observation_id=observation_id)
    public_key, secret_key, host = auth_info
    notes: list[str] = []
    safe_offset = _clamp(offset, 0, 10**9, "offset", notes)
    safe_max = _clamp(max_chars, 200, 20000, "max_chars", notes)
    try:
        resp = httpx.get(
            f"{host}/api/public/observations/{observation_id}",
            auth=(public_key, secret_key),
            timeout=10.0,
        )
        resp.raise_for_status()
        obs = resp.json()
    except Exception as exc:
        return _exception_error(
            exc,
            LANGFUSE,
            not_found_next_step="Do not retry with this id. Take an observation id from get_trace_spans spans[].id "
            "(trace ids and run_ids do not work here).",
            observation_id=observation_id,
        )

    return _with_notes(
        {
            "id": obs.get("id"),
            "trace_id": obs.get("traceId"),
            "name": obs.get("name"),
            "type": obs.get("type"),
            "level": obs.get("level"),
            "status_message": obs.get("statusMessage"),
            "input": _paginate_text(obs.get("input"), offset=safe_offset, max_chars=safe_max),
            "output": _paginate_text(obs.get("output"), offset=safe_offset, max_chars=safe_max),
        },
        notes,
    )


# ---------------------------------------------------------------------------
# Neon tools
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def check_neon_health() -> dict[str, Any]:
    """Check that the Neon Postgres database is reachable and TLS is configured, by running a read-only SELECT 1.

    Use when: PickForMe shows database errors (OperationalError, timeouts, SSL errors), or a Neon tool
    returned error_type "connection".
    Don't use for: reading PickForMe data (use get_recent_agent_runs and the other Neon tools).

    Returns: ok (bool), latency_ms (milliseconds for connect + query), ssl_configured
    (DATABASE_URL contains sslmode=require), error (null when ok). On failure also error_type, retryable, next_step.
    """
    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        return {"ok": False, "ssl_configured": False, **_config_error("DATABASE_URL")}

    ssl_configured = "sslmode=require" in dsn
    start = time.perf_counter()
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        result: dict[str, Any] = {"ok": True, "latency_ms": latency_ms, "ssl_configured": ssl_configured, "error": None}
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        result = {
            "ok": False,
            "latency_ms": latency_ms,
            "ssl_configured": ssl_configured,
            **_exception_error(
                exc,
                NEON,
                connection_next_step="Retry once after a few seconds (Neon may be waking up from idle). "
                "If it fails again, report the detail and the ssl_configured value to the user.",
            ),
        }
    if not ssl_configured:
        result["ssl_note"] = "DATABASE_URL has no sslmode=require; Neon requires TLS connections."
    return result


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_recent_agent_runs(
    limit: Annotated[int, Field(description="Max runs to return, 1-20. Default 5. Ignored when run_id is given.")] = 5,
    run_id: Annotated[
        str | None,
        Field(
            description="Neon run id (hyphenated UUID, e.g. '85c50892-b445-4b7f-8b6b-3b2a3a2b22e0'). "
            "If given, query and chat_id are ignored. A 32-hex Langfuse trace id does not work here."
        ),
    ] = None,
    query: Annotated[
        str | None,
        Field(description="Case-insensitive substring of the user's message (user_query), e.g. '拉麵'."),
    ] = None,
    chat_id: Annotated[int | None, Field(description="Telegram chat id (integer) to filter by.")] = None,
) -> dict[str, Any]:
    """Look up PickForMe agent runs in Neon (read-only), newest first, each with its steps compacted.

    Use when: you need what happened in a request (each step's tool, input, output, latency and error),
    or need to find a run_id by message text or chat.
    Don't use for: full step text (use get_agent_step_detail) or full LLM prompts (use get_agent_llm_calls).

    Returns: {"runs": [...], "count"}. Each run: run_id, langfuse_trace_id (pass to get_trace_spans), chat_id,
    user_query, model_used, total_tokens, latency_ms (milliseconds), status, created_at (UTC ISO 8601), steps[].
    Each step: step_number, action_type, tool_name, tool_input, tool_output (strings cut at 240 chars,
    lists at 20 items; "[truncated" means call get_agent_step_detail), latency_ms, error_message, created_at.
    Nothing found: {"no_results": true, "message", "next_step"}. Errors: {"error", "error_type", "retryable", "next_step"}.
    """
    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        return _config_error("DATABASE_URL")
    if run_id and _looks_like_trace_id(run_id):
        return _trace_id_passed_as_run_id(run_id)

    notes: list[str] = []
    safe_limit = _clamp(limit, 1, 20, "limit", notes)
    if run_id and (query or chat_id is not None):
        notes.append("query and chat_id were ignored because run_id was given.")
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                if run_id:
                    cur.execute(
                        """
                        SELECT run_id, chat_id, user_query, model_used, total_tokens, latency_ms, status, created_at
                        FROM agent_runs
                        WHERE run_id = %s
                        """,
                        (run_id,),
                    )
                else:
                    clauses: list[str] = []
                    params: list[Any] = []
                    if query and query.strip():
                        clauses.append("user_query ILIKE %s")
                        params.append(f"%{query.strip()}%")
                    if chat_id is not None:
                        clauses.append("chat_id = %s")
                        params.append(chat_id)
                    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                    params.append(safe_limit)
                    cur.execute(
                        f"""
                        SELECT run_id, chat_id, user_query, model_used, total_tokens, latency_ms, status, created_at
                        FROM agent_runs
                        {where_sql}
                        ORDER BY created_at DESC
                        LIMIT %s
                        """,
                        tuple(params),
                    )
                run_rows = cur.fetchall()
                step_rows: list[Any] = []
                if run_rows:
                    run_ids = [row[0] for row in run_rows]
                    cur.execute(
                        """
                        SELECT run_id, step_number, action_type, tool_name, tool_input, tool_output,
                               latency_ms, error_message, created_at
                        FROM agent_steps
                        WHERE run_id = ANY(%s)
                        ORDER BY step_number ASC, created_at ASC
                        """,
                        (run_ids,),
                    )
                    step_rows = cur.fetchall()
    except Exception as exc:
        return _exception_error(
            exc,
            NEON,
            bad_argument_next_step="Do not retry with the same arguments. run_id must be a hyphenated UUID "
            "such as '85c50892-b445-4b7f-8b6b-3b2a3a2b22e0'; chat_id must be an integer.",
        )

    if not run_rows:
        if run_id:
            return _with_notes(
                _no_results(
                    f"No run with run_id {run_id} in Neon agent_runs.",
                    "Check that this is a Neon run_id (from fetch_failed_traces or get_trace_spans -> run_id). "
                    "Or search by message text with query instead.",
                ),
                notes,
            )
        return _with_notes(
            _no_results(
                "No agent runs match these filters.",
                "Loosen the filters: use a shorter query text, drop chat_id, or call with no filters to see the latest runs.",
            ),
            notes,
        )

    steps_by_run: dict[str, list[dict[str, Any]]] = {}
    for s_row in step_rows:
        rid = str(s_row[0])
        steps_by_run.setdefault(rid, []).append(
            {
                "step_number": s_row[1],
                "action_type": s_row[2],
                "tool_name": s_row[3],
                "tool_input": _compact_io(s_row[4]),
                "tool_output": _compact_io(s_row[5]),
                "latency_ms": s_row[6],
                "error_message": s_row[7],
                "created_at": s_row[8].isoformat() if s_row[8] else None,
            }
        )

    runs: list[dict[str, Any]] = []
    for r_row in run_rows:
        rid = str(r_row[0])
        runs.append(
            {
                "run_id": rid,
                "langfuse_trace_id": _trace_id_for_run(rid),
                "chat_id": r_row[1],
                "user_query": r_row[2],
                "model_used": r_row[3],
                "total_tokens": r_row[4],
                "latency_ms": r_row[5],
                "status": r_row[6],
                "created_at": r_row[7].isoformat() if r_row[7] else None,
                "steps": steps_by_run.get(rid, []),
            }
        )
    return _with_notes({"runs": runs, "count": len(runs)}, notes)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_agent_step_detail(
    run_id: Annotated[str, Field(description="Neon run id (hyphenated UUID) from get_recent_agent_runs.")],
    step_number: Annotated[int, Field(description="The step's step_number as listed by get_recent_agent_runs.")],
    offset: Annotated[int, Field(description="Character offset to start reading from, 0 or more. Default 0.")] = 0,
    max_chars: Annotated[int, Field(description="Characters to return per field, 200-20000. Default 8000.")] = 8000,
) -> dict[str, Any]:
    """Fetch the full, untruncated tool_input and tool_output of one step of a PickForMe run from Neon, in pages.

    Use when: a step from get_recent_agent_runs shows "[truncated" and you need the full data
    (e.g. every store, every review).
    Don't use for: listing steps (use get_recent_agent_runs) or LLM prompts (use get_agent_llm_calls).

    Returns: run_id, langfuse_trace_id, step_number, action_type, tool_name, tool_input / tool_output
    (each {content, offset, returned_chars, total_chars, has_more}; if has_more, call again with
    offset = offset + returned_chars), latency_ms (milliseconds), error_message, created_at (UTC ISO 8601).
    Errors: {"error", "error_type", "retryable", "next_step"}.
    """
    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        return _config_error("DATABASE_URL", run_id=run_id, step_number=step_number)
    if _looks_like_trace_id(run_id):
        return _trace_id_passed_as_run_id(run_id, step_number=step_number)

    notes: list[str] = []
    safe_offset = _clamp(offset, 0, 10**9, "offset", notes)
    safe_max = _clamp(max_chars, 200, 20000, "max_chars", notes)
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT action_type, tool_name, tool_input, tool_output, latency_ms, error_message, created_at
                    FROM agent_steps
                    WHERE run_id = %s AND step_number = %s
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (run_id, step_number),
                )
                row = cur.fetchone()
    except Exception as exc:
        return _exception_error(exc, NEON, run_id=run_id, step_number=step_number)

    if row is None:
        return _tool_error(
            "not_found",
            f"No step {step_number} for run {run_id} in Neon agent_steps.",
            retryable=False,
            next_step="Do not retry with the same arguments. Call get_recent_agent_runs(run_id=...) "
            "to see which step_number values exist.",
            run_id=run_id,
            step_number=step_number,
        )

    return _with_notes(
        {
            "run_id": run_id,
            "langfuse_trace_id": _trace_id_for_run(run_id),
            "step_number": step_number,
            "action_type": row[0],
            "tool_name": row[1],
            "tool_input": _paginate_text(row[2], offset=safe_offset, max_chars=safe_max),
            "tool_output": _paginate_text(row[3], offset=safe_offset, max_chars=safe_max),
            "latency_ms": row[4],
            "error_message": row[5],
            "created_at": row[6].isoformat() if row[6] else None,
        },
        notes,
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_agent_llm_calls(
    run_id: Annotated[str, Field(description="Neon run id (hyphenated UUID) from get_recent_agent_runs or get_trace_spans.")],
    call_index: Annotated[
        int | None,
        Field(description="Leave empty to list all LLM calls of the run; set to a call_index from that list to read one call in full."),
    ] = None,
    offset: Annotated[int, Field(description="With call_index: character offset to start reading from. Default 0.")] = 0,
    max_chars: Annotated[int, Field(description="With call_index: characters per field, 200-20000. Default 8000.")] = 8000,
) -> dict[str, Any]:
    """Fetch the full LLM prompts and completions of a PickForMe run from Neon agent_llm_calls.

    Use when: you need what the LLM actually received or answered (Langfuse keeps summaries only, so this is
    the only place with full prompts).
    Don't use for: tool step input/output (use get_agent_step_detail) or timings across the request (use get_trace_spans).

    Returns without call_index: run_id, langfuse_trace_id, call_count, calls[] (call_index, model, prompt and
    completion compacted, prompt_tokens, completion_tokens, total_tokens, latency_ms in milliseconds, status,
    error_message, created_at UTC ISO 8601).
    Returns with call_index: the same fields for that call, with prompt / completion as
    {content, offset, returned_chars, total_chars, has_more}; if has_more, call again with offset = offset + returned_chars.
    No calls stored: no_results=true with a next_step. Errors: {"error", "error_type", "retryable", "next_step"}.
    """
    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        return _config_error("DATABASE_URL", run_id=run_id)
    if _looks_like_trace_id(run_id):
        return _trace_id_passed_as_run_id(run_id)

    notes: list[str] = []
    safe_offset = _clamp(offset, 0, 10**9, "offset", notes)
    safe_max = _clamp(max_chars, 200, 20000, "max_chars", notes)
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('public.agent_llm_calls') IS NOT NULL")
                exists_row = cur.fetchone()
                if not exists_row or not exists_row[0]:
                    return _tool_error(
                        "schema",
                        "agent_llm_calls table not found in Neon; run PickForMe `python -m src.db.init_db` first.",
                        retryable=False,
                        next_step="Do not retry. Tell the user to run PickForMe `python -m src.db.init_db`; "
                        "meanwhile use get_trace_spans for the Langfuse summary of the LLM calls.",
                        run_id=run_id,
                    )
                cur.execute(
                    """
                    SELECT call_index, model, prompt, completion, prompt_tokens, completion_tokens,
                           total_tokens, latency_ms, status, error_message, created_at
                    FROM agent_llm_calls
                    WHERE run_id = %s
                    ORDER BY call_index ASC, created_at ASC
                    """,
                    (run_id,),
                )
                rows = cur.fetchall()
    except Exception as exc:
        return _exception_error(exc, NEON, run_id=run_id)

    def _meta(row: Any) -> dict[str, Any]:
        return {
            "call_index": row[0],
            "model": row[1],
            "prompt_tokens": row[4],
            "completion_tokens": row[5],
            "total_tokens": row[6],
            "latency_ms": row[7],
            "status": row[8],
            "error_message": row[9],
            "created_at": row[10].isoformat() if row[10] else None,
        }

    base = {"run_id": run_id, "langfuse_trace_id": _trace_id_for_run(run_id)}
    if not rows:
        return _with_notes(
            {
                **base,
                "call_count": 0,
                "calls": [],
                **_no_results(
                    f"No LLM calls stored for run {run_id}.",
                    "Runs recorded before PickForMe started writing agent_llm_calls have no rows; use get_trace_spans "
                    "for the Langfuse summary instead. Also confirm the run_id exists with get_recent_agent_runs.",
                ),
            },
            notes,
        )

    if call_index is None:
        return _with_notes(
            {
                **base,
                "call_count": len(rows),
                "calls": [
                    {**_meta(row), "prompt": _compact_io(row[2]), "completion": _compact_io(row[3])} for row in rows
                ],
            },
            notes,
        )

    target = next((row for row in rows if row[0] == call_index), None)
    if target is None:
        available = [row[0] for row in rows]
        return _tool_error(
            "not_found",
            f"Run {run_id} has no LLM call with call_index {call_index}.",
            retryable=False,
            next_step=f"Do not retry with the same call_index. Use one of: {available}.",
            available_call_indexes=available,
            **base,
            call_index=call_index,
        )
    return _with_notes(
        {
            **base,
            **_meta(target),
            "prompt": _paginate_text(target[2], offset=safe_offset, max_chars=safe_max),
            "completion": _paginate_text(target[3], offset=safe_offset, max_chars=safe_max),
        },
        notes,
    )


# ---------------------------------------------------------------------------
# LLM provider check
# ---------------------------------------------------------------------------


def _probe_provider(url: str, headers: dict[str, str]) -> dict[str, Any]:
    """GET a provider's metadata endpoint (spends no tokens). Never echoes keys: only status codes and error kinds."""
    try:
        resp = httpx.get(url, headers=headers, timeout=3.0)
    except httpx.TimeoutException:
        return {"reachable": False, "status_code": None, "error": "timeout after 3s"}
    except httpx.TransportError as exc:
        return {"reachable": False, "status_code": None, "error": f"network error ({type(exc).__name__})"}
    if resp.status_code == 200:
        return {"reachable": True, "status_code": 200, "error": None}
    reasons = {
        400: "request rejected (check the model name)",
        401: "API key rejected",
        403: "API key rejected or lacks access",
        404: "model not found",
        429: "rate limited or quota exhausted",
    }
    return {"reachable": False, "status_code": resp.status_code, "error": reasons.get(resp.status_code, f"HTTP {resp.status_code}")}


def _env_list(name: str, default: str) -> list[str]:
    return [m.strip() for m in os.getenv(name, default).split(",") if m.strip()]


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def check_llm_providers() -> dict[str, Any]:
    """Check the LLM providers this triage agent actually uses: Gemini (primary) and Groq (fallback).

    For each configured provider it calls a metadata endpoint (Gemini: the primary model; Groq: the model list),
    which spends no tokens. It does not prove there is quota left for a full generate call.
    Use when: you suspect a wrong or expired API key, a missing model, or quota problems behind model fallbacks.
    Don't use for: PickForMe's own database or tracing (use check_neon_health / fetch_failed_traces).

    Returns: gemini {configured, model, fallback_models, reachable, status_code, error} and
    groq {configured, fallback_models, reachable, status_code, error}. reachable is null when the provider
    is not configured. error is a short reason such as "API key rejected" or "model not found". API keys are never returned.
    """
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    gemini_model = os.getenv("GEMINI_MODEL", "gemini-3-flash-preview").strip() or "gemini-3-flash-preview"

    gemini: dict[str, Any] = {
        "configured": bool(gemini_key),
        "model": gemini_model,
        "fallback_models": _env_list("GEMINI_FALLBACK_MODELS", "gemini-2.5-flash,gemini-3.1-flash-lite"),
        "reachable": None,
        "status_code": None,
        "error": None,
    }
    if gemini_key:
        gemini.update(
            _probe_provider(
                f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}",
                {"x-goog-api-key": gemini_key},
            )
        )

    groq: dict[str, Any] = {
        "configured": bool(groq_key),
        "fallback_models": _env_list("GROQ_FALLBACK_MODELS", "llama-3.3-70b-versatile,openai/gpt-oss-120b"),
        "reachable": None,
        "status_code": None,
        "error": None,
    }
    if groq_key:
        groq.update(_probe_provider("https://api.groq.com/openai/v1/models", {"Authorization": f"Bearer {groq_key}"}))

    return {"gemini": gemini, "groq": groq}


# ---------------------------------------------------------------------------
# PickForMe GitHub tools
# ---------------------------------------------------------------------------


def _get_github_config() -> tuple[str, str, dict[str, str]]:
    """Return (repo, branch, headers) for read-only PickForMe GitHub access."""
    repo = os.getenv("PICKFORME_GITHUB_REPO", "AnnieeLiuu/pickforme").strip() or "AnnieeLiuu/pickforme"
    branch = os.getenv("PICKFORME_GITHUB_BRANCH", "main").strip() or "main"
    headers: dict[str, str] = {"Accept": "application/vnd.github+json", "User-Agent": "pickforme-triage-agent"}
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return repo, branch, headers


_REPO_NOT_FOUND_STEP = (
    "Do not retry. The PickForMe repo or branch was not found: tell the user to check PICKFORME_GITHUB_REPO / "
    "PICKFORME_GITHUB_BRANCH (a private repo also needs GITHUB_TOKEN)."
)


def _zip_priority(rel_path: str) -> tuple[int, str]:
    """Rank src/ implementation files ahead of scripts/, tests/, and docs/."""
    lower = rel_path.lower()
    if lower.startswith("src/"):
        return (0, lower)
    if lower.endswith(".py") and not lower.startswith(("scripts/", "tests/")):
        return (1, lower)
    return (2, lower)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def list_pickforme_files(
    prefix: Annotated[
        str,
        Field(description="Path prefix to filter by, case-sensitive, no leading slash, e.g. 'src/agent/'. '' lists every file. Default 'src/'."),
    ] = "src/",
    max_files: Annotated[int, Field(description="Max paths to return, 1-200. Default 100.")] = 100,
) -> dict[str, Any]:
    """List file paths in the live PickForMe GitHub repository (default branch), filtered by a path prefix.

    Use when: you need to know which files exist before reading one, e.g. to find where a pipeline stage lives.
    Don't use for: searching file contents (use search_pickforme_code) or reading a file (use read_pickforme_file).

    Returns: repo, branch, prefix, total_matched, files[] (sorted paths). truncated=true means total_matched is
    larger than the number of files returned. Nothing found: no_results=true with a next_step.
    Errors: {"error", "error_type", "retryable", "next_step"}.
    """
    repo, branch, headers = _get_github_config()
    clean_prefix = prefix.strip().lstrip("/")
    notes: list[str] = []
    safe_limit = _clamp(max_files, 1, 200, "max_files", notes)
    try:
        resp = httpx.get(
            f"https://api.github.com/repos/{repo}/git/trees/{branch}",
            params={"recursive": "1"},
            headers=headers,
            timeout=10.0,
        )
        resp.raise_for_status()
        tree_payload = resp.json()
        paths = [
            node["path"]
            for node in tree_payload.get("tree", [])
            if node.get("type") == "blob" and (not clean_prefix or str(node.get("path", "")).startswith(clean_prefix))
        ]
    except Exception as exc:
        return _exception_error(exc, GITHUB, not_found_next_step=_REPO_NOT_FOUND_STEP, prefix=clean_prefix)
    paths.sort()
    if tree_payload.get("truncated"):
        notes.append("GitHub truncated the repository tree, so some files may be missing; use a narrower prefix.")
    if not paths:
        return _with_notes(
            _no_results(
                f"No files under prefix '{clean_prefix}' in {repo}@{branch}.",
                "Check the prefix (case-sensitive, no leading slash), e.g. 'src/agent/'. Use prefix='' to list everything.",
                repo=repo,
                branch=branch,
                prefix=clean_prefix,
            ),
            notes,
        )
    result: dict[str, Any] = {
        "repo": repo,
        "branch": branch,
        "prefix": clean_prefix,
        "total_matched": len(paths),
        "files": paths[:safe_limit],
    }
    if len(paths) > safe_limit:
        result["truncated"] = True
        notes.append(f"Showing {safe_limit} of {len(paths)} files; raise max_files (up to 200) or use a narrower prefix.")
    return _with_notes(result, notes)


def _search_via_zipball(repo: str, branch: str, headers: dict[str, str], query: str, max_results: int) -> list[dict[str, Any]]:
    """Download public/authorized branch zipball in memory and grep paths + text files without API rate limits."""
    raw_headers = {k: v for k, v in headers.items() if k != "Accept"}
    resp = httpx.get(
        f"https://codeload.github.com/{repo}/zip/refs/heads/{branch}",
        headers=raw_headers,
        follow_redirects=True,
        timeout=15.0,
    )
    resp.raise_for_status()
    q_lower = query.lower()
    matches: list[dict[str, Any]] = []
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        entries = [
            (m.split("/", 1)[1] if "/" in m else m, m)
            for m in zf.namelist()
            if not m.endswith("/")
        ]
        entries.sort(key=lambda item: _zip_priority(item[0]))
        for rel_path, member in entries:
            if q_lower in rel_path.lower():
                matches.append({"path": rel_path, "line": None, "snippet": None, "source": "zip_path_match"})
                if len(matches) >= max_results:
                    return matches
            if not rel_path.endswith((".py", ".md", ".yaml", ".yml", ".toml", ".txt")):
                continue
            content = zf.read(member).decode("utf-8", errors="ignore")
            for line_no, line in enumerate(content.splitlines(), 1):
                if q_lower in line.lower():
                    matches.append(
                        {
                            "path": rel_path,
                            "line": line_no,
                            "snippet": line.strip()[:160],
                            "source": "zip_content_search",
                        }
                    )
                    if len(matches) >= max_results:
                        return matches
    return matches


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def search_pickforme_code(
    query: Annotated[
        str,
        Field(description="Plain text to find, not a regex; case-insensitive. Identifiers work best, e.g. 'aligned_stores' or 'budget_filter'."),
    ],
    max_results: Annotated[int, Field(description="Max matches to return, 1-20. Default 10.")] = 10,
) -> dict[str, Any]:
    """Search the live PickForMe GitHub repository (default branch) for a keyword in file paths and file contents.

    Matches file paths, and lines of .py / .md / .yaml / .yml / .toml / .txt files; src/ files come first.
    When GITHUB_TOKEN is set, GitHub code search is tried first; its matches have path and html_url but no line number.
    Use when: checking how PickForMe actually implements something (filters, sorting, budgets) before concluding.
    Don't use for: reading a whole file (use read_pickforme_file) or listing a folder (use list_pickforme_files).

    Returns: {"matches": [...], "count", "query", "source"}. Each match: path, line (1-based, may be null),
    snippet (the line, cut at 160 chars, may be null), html_url (may be null), source.
    possibly_more=true means the result hit max_results. Nothing found: no_results=true with a next_step.
    Errors: {"error", "error_type", "retryable", "next_step"}.
    """
    cleaned = query.strip()
    if not cleaned:
        return _tool_error(
            "bad_argument",
            "query must not be empty.",
            retryable=False,
            next_step="Call again with a keyword, e.g. a function or variable name.",
        )

    repo, branch, headers = _get_github_config()
    notes: list[str] = []
    safe_limit = _clamp(max_results, 1, 20, "max_results", notes)

    matches: list[dict[str, Any]] = []
    source = "zipball"
    try:
        if "Authorization" in headers:
            resp = httpx.get(
                "https://api.github.com/search/code",
                params={"q": f"{cleaned} repo:{repo}", "per_page": safe_limit},
                headers=headers,
                timeout=10.0,
            )
            if resp.status_code == 200:
                source = "code_search"
                matches = [
                    {
                        "path": item.get("path"),
                        "line": None,
                        "snippet": None,
                        "html_url": item.get("html_url"),
                        "source": "code_search",
                    }
                    for item in resp.json().get("items", [])[:safe_limit]
                ]
        if source == "zipball":
            matches = [{**m, "html_url": None} for m in _search_via_zipball(repo, branch, headers, cleaned, safe_limit)]
    except Exception as exc:
        return _exception_error(exc, GITHUB, not_found_next_step=_REPO_NOT_FOUND_STEP, query=cleaned)

    if not matches:
        return _with_notes(
            _no_results(
                f"No matches for '{cleaned}' in {repo}@{branch}.",
                "Try a shorter or different keyword (an identifier works best), or browse with list_pickforme_files.",
                query=cleaned,
            ),
            notes,
        )
    result: dict[str, Any] = {"matches": matches, "count": len(matches), "query": cleaned, "source": source}
    if len(matches) >= safe_limit:
        result["possibly_more"] = True
        notes.append("Result hit max_results; raise max_results (up to 20) or use a more specific keyword.")
    return _with_notes(result, notes)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def read_pickforme_file(
    path: Annotated[
        str,
        Field(description="Repo-relative file path, case-sensitive, e.g. 'src/agent/pipeline.py'. No '..' segments."),
    ],
    start_line: Annotated[int, Field(description="First line to return, 1-based. Default 1.")] = 1,
    end_line: Annotated[
        int, Field(description="Last line to return (inclusive). At most 200 lines are returned per call. Default 150.")
    ] = 150,
) -> dict[str, Any]:
    """Read a range of lines (max 200 per call) from a file in the live PickForMe GitHub repository (default branch).

    Use when: you need the exact implementation after locating it with search_pickforme_code or list_pickforme_files.
    Don't use for: finding where something is (search first) or reading PickForMe runtime data (use the Neon tools).

    Returns: repo, branch, path, start_line, end_line, total_lines, content (each line prefixed "N: "),
    has_more and next_start_line (call again with start_line=next_start_line to continue).
    Errors: {"error", "error_type", "retryable", "next_step"}.
    """
    clean_path = path.strip().lstrip("/")
    if not clean_path or ".." in clean_path.split("/"):
        return _tool_error(
            "bad_argument",
            f"Invalid file path '{path}': it must be a repo-relative path without '..' segments.",
            retryable=False,
            next_step="Call again with a path like 'src/agent/pipeline.py' (find it with list_pickforme_files).",
            path=path,
        )

    repo, branch, headers = _get_github_config()
    raw_headers = {k: v for k, v in headers.items() if k != "Accept"}
    try:
        resp = httpx.get(
            f"https://raw.githubusercontent.com/{repo}/{branch}/{clean_path}",
            headers=raw_headers,
            timeout=10.0,
        )
        resp.raise_for_status()
        lines = resp.text.splitlines()
    except Exception as exc:
        return _exception_error(
            exc,
            GITHUB,
            not_found_next_step="Do not retry this path. Check it with list_pickforme_files or search_pickforme_code; "
            "paths are case-sensitive and relative to the repo root.",
            path=clean_path,
        )

    total = len(lines)
    if total == 0:
        return {"repo": repo, "branch": branch, "path": clean_path, "total_lines": 0, "content": "", "has_more": False,
                "notes": ["The file is empty."]}
    if start_line > total:
        return _tool_error(
            "bad_argument",
            f"start_line {start_line} is past the end of the file ({total} lines).",
            retryable=False,
            next_step=f"Call again with start_line between 1 and {total}.",
            path=clean_path,
            total_lines=total,
        )

    notes: list[str] = []
    safe_start = max(1, start_line)
    safe_end = min(total, max(safe_start, min(end_line, safe_start + 199)))
    if end_line > safe_start + 199:
        notes.append(f"Only 200 lines are returned per call; stopped at line {safe_end}.")
    numbered = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(safe_start, safe_end + 1))
    result: dict[str, Any] = {
        "repo": repo,
        "branch": branch,
        "path": clean_path,
        "start_line": safe_start,
        "end_line": safe_end,
        "total_lines": total,
        "content": numbered,
        "has_more": safe_end < total,
    }
    if safe_end < total:
        result["next_start_line"] = safe_end + 1
    return _with_notes(result, notes)


# ---------------------------------------------------------------------------
# WRITE tool
# ---------------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False))
def save_eval_case(
    case_id: Annotated[
        str,
        Field(description="Short slug used as the file name, e.g. 'fsm-stage2-empty-places-tokyo'. Characters other than letters, digits, '-' and '_' become '-'. An existing case with the same id is overwritten."),
    ],
    title: Annotated[str, Field(description="One sentence describing the problem.")],
    root_cause: Annotated[str, Field(description="The verified root cause, based only on what the tools showed.")],
    trace_id: Annotated[
        str | None, Field(description="Langfuse trace id (32 hex chars). Optional: derived from run_id when omitted.")
    ] = None,
    reproduction_input: Annotated[
        dict[str, Any] | None,
        Field(description="JSON object with the input that reproduces the issue, e.g. {\"message\": \"新宿 拉麵\", \"budget\": 1000}."),
    ] = None,
    expected_behavior: Annotated[str, Field(description="What PickForMe should do once fixed.")] = "",
    run_id: Annotated[
        str | None, Field(description="Neon run id (hyphenated UUID). Preferred: it points to the full record.")
    ] = None,
) -> dict[str, Any]:
    """Save a verified incident as a JSON eval case in evals/cases/ (WRITE: a human must approve each call).

    Use when: the root cause is confirmed by tool results and the user agreed to keep it as a regression case.
    Don't use for: notes or unverified guesses. If the human denies the call, do not retry.
    Not available in read-only mode (Telegram / Cloud Run).

    Returns: saved (true), path, case_id (the sanitized slug), overwritten (true if a case with this id existed).
    Errors: {"error", "error_type", "retryable", "next_step"}.
    """
    safe_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", case_id).strip("-")
    if not safe_id:
        return _tool_error(
            "bad_argument",
            "case_id must contain at least one letter or digit.",
            retryable=False,
            next_step="Call again with a slug such as 'stage2-empty-places-tokyo'.",
            case_id=case_id,
        )

    env_dir = os.getenv("TRIAGE_EVAL_CASES_DIR", "").strip()
    target_dir = Path(env_dir) if env_dir else DEFAULT_EVAL_CASES_DIR
    out_path = target_dir / f"{safe_id}.json"
    overwritten = out_path.exists()

    payload = {
        "case_id": safe_id,
        "title": title,
        "root_cause": root_cause,
        "run_id": run_id,
        "trace_id": trace_id or _trace_id_for_run(run_id),
        "reproduction_input": reproduction_input or {},
        "expected_behavior": expected_behavior,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        return _tool_error(
            "write_failed",
            f"Could not write the eval case file ({type(exc).__name__}).",
            retryable=False,
            next_step="Do not retry. The eval cases folder is not writable here; tell the user and include the case details in your answer.",
            detail=str(exc)[:DETAIL_MAX],
            case_id=safe_id,
        )
    return {"saved": True, "path": str(out_path), "case_id": safe_id, "overwritten": overwritten}


if __name__ == "__main__":
    mcp.run(transport="stdio")
