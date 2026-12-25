"""Offline tests for model-facing tool behaviour: error shape, empty results, descriptions, client-side guards."""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from src.harness import LLMResponse, ToolCallRequest, ToolPermission, ToolSpec, TriageHarness
from src.mcp_client import MCPStdioClient
from src.mcp_server.ops_server import (
    _exception_error,
    fetch_failed_traces,
    get_agent_step_detail,
    get_recent_agent_runs,
    get_trace_spans,
    mcp,
    read_pickforme_file,
    save_eval_case,
)
from src.skills_loader import SkillLoader

_REQ = httpx.Request("GET", "https://example.test/api")


def _status_error(status: int, headers: dict[str, str] | None = None) -> httpx.HTTPStatusError:
    resp = httpx.Response(status, request=_REQ, headers=headers or {})
    return httpx.HTTPStatusError(f"HTTP {status}", request=_REQ, response=resp)


class OperationalError(Exception):
    """Stands in for psycopg.OperationalError (matched by class name)."""


class DataError(Exception):
    """Stands in for psycopg.DataError, e.g. invalid UUID syntax."""


class UndefinedTable(Exception):
    """Stands in for psycopg.errors.UndefinedTable."""


# --- error helper: one case per category -----------------------------------


@pytest.mark.parametrize(
    ("exc", "error_type", "retryable"),
    [
        (httpx.ReadTimeout("slow", request=_REQ), "timeout", True),
        (httpx.ConnectError("refused", request=_REQ), "network", True),
        (_status_error(401), "auth", False),
        (_status_error(403), "auth", False),
        (_status_error(403, {"x-ratelimit-remaining": "0"}), "rate_limited", False),
        (_status_error(404), "not_found", False),
        (_status_error(422), "bad_argument", False),
        (_status_error(429), "rate_limited", True),
        (_status_error(503), "upstream_error", True),
        (OperationalError("server closed the connection"), "connection", True),
        (DataError("invalid input syntax for type uuid"), "bad_argument", False),
        (UndefinedTable("relation agent_steps does not exist"), "schema", False),
        (RuntimeError("boom"), "unexpected", False),
    ],
)
def test_exception_error_classifies_each_failure(exc: BaseException, error_type: str, retryable: bool):
    res = _exception_error(exc, "Service")
    assert res["error_type"] == error_type
    assert res["retryable"] is retryable
    assert res["error"]  # what happened, never empty
    assert res["next_step"]  # what to do next, never empty
    assert type(exc).__name__ in res["detail"]


def test_exception_error_uses_caller_next_step_for_not_found():
    res = _exception_error(_status_error(404), "Langfuse", not_found_next_step="Use spans[].id.", observation_id="x")
    assert res["next_step"] == "Use spans[].id."
    assert res["observation_id"] == "x"


# --- fetch_failed_traces bug fix + empty results ----------------------------


def _fake_langfuse(monkeypatch: pytest.MonkeyPatch, observations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    calls: list[dict[str, Any]] = []

    def fake_fetch(params: dict[str, Any]) -> list[dict[str, Any]]:
        calls.append(dict(params))
        return observations

    monkeypatch.setattr("src.mcp_server.ops_server._fetch_observations", fake_fetch)
    return calls


def test_fetch_failed_traces_defaults_to_errors_only(monkeypatch: pytest.MonkeyPatch):
    calls = _fake_langfuse(monkeypatch, [])
    fetch_failed_traces()
    assert calls[0]["level"] == "ERROR"

    fetch_failed_traces(only_errors=False)
    assert "level" not in calls[1]


def test_fetch_failed_traces_says_when_nothing_found(monkeypatch: pytest.MonkeyPatch):
    _fake_langfuse(monkeypatch, [])
    res = fetch_failed_traces(days=3)
    assert res["no_results"] is True
    assert "3 days" in res["message"]
    assert "only_errors=False" in res["next_step"]


def test_fetch_failed_traces_reports_clamped_limit(monkeypatch: pytest.MonkeyPatch):
    _fake_langfuse(monkeypatch, [{"traceId": "t1", "level": "ERROR", "statusMessage": "boom"}])
    res = fetch_failed_traces(limit=500)
    assert res["count"] == 1
    assert any("limit=500" in note for note in res["notes"])


# --- get_trace_spans: empty and truncated -----------------------------------


def test_get_trace_spans_explains_empty_result(monkeypatch: pytest.MonkeyPatch):
    _fake_langfuse(monkeypatch, [])
    res = get_trace_spans("07ca46f515dae70be7a0fc4b1d32b11c")
    assert res["span_count"] == 0
    assert res["no_results"] is True
    assert "increase days" in res["next_step"]


def test_get_trace_spans_flags_possible_truncation(monkeypatch: pytest.MonkeyPatch):
    observations = [{"id": f"o{i}", "traceId": "t", "startTime": f"2026-12-22T10:00:{i:02d}Z"} for i in range(50)]
    _fake_langfuse(monkeypatch, observations)
    res = get_trace_spans("t")
    assert res["span_count"] == 50
    assert res["possibly_truncated"] is True
    assert res["notes"]


def test_get_trace_spans_computes_duration_ms(monkeypatch: pytest.MonkeyPatch):
    obs = [{"id": "o1", "traceId": "t", "startTime": "2026-12-22T10:00:00Z", "endTime": "2026-12-22T10:00:01.250Z"}]
    _fake_langfuse(monkeypatch, obs)
    res = get_trace_spans("t")
    assert res["spans"][0]["duration_ms"] == 1250.0


def test_get_trace_spans_description_scopes_generation_duration_caveat():
    """Since PickForMe#2 (deployed 2026-12-23T02:20Z) GENERATION duration_ms is the real LLM time; only old runs read ~1 ms."""
    tool = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "get_trace_spans")
    description = tool.description or ""
    assert "does not show LLM call time" not in description
    assert "2026-12-23T02:20Z" in description
    assert "under 10 ms" in description
    assert "get_agent_llm_calls latency_ms" in description


def _generation_span(duration_end: str, span_type: str = "GENERATION") -> dict[str, Any]:
    return {
        "id": "g1",
        "traceId": "t",
        "type": span_type,
        "name": "llm-call:gemini",
        "startTime": "2026-12-22T10:00:00Z",
        "endTime": duration_end,
    }


def test_get_trace_spans_notes_old_style_generation_duration(monkeypatch: pytest.MonkeyPatch):
    """Old PickForMe runs created the generation after the call ended, so it reads about 1 ms."""
    _fake_langfuse(monkeypatch, [_generation_span("2026-12-22T10:00:00.001Z")])
    span = get_trace_spans("t")["spans"][0]
    assert span["duration_ms"] == 1.0
    assert "get_agent_llm_calls" in span["duration_note"]
    assert "latency_ms" in span["duration_note"]


@pytest.mark.parametrize(
    ("end_time", "span_type"),
    [
        ("2026-12-22T10:00:16.513Z", "GENERATION"),  # real LLM time after the PickForMe fix
        ("2026-12-22T10:00:00.010Z", "GENERATION"),  # exactly 10 ms: not below the threshold
        ("2026-12-22T10:00:00.001Z", "SPAN"),  # short non-GENERATION spans are normal
    ],
)
def test_get_trace_spans_leaves_other_spans_without_duration_note(
    monkeypatch: pytest.MonkeyPatch, end_time: str, span_type: str
):
    _fake_langfuse(monkeypatch, [_generation_span(end_time, span_type)])
    span = get_trace_spans("t")["spans"][0]
    assert "duration_note" not in span


def test_get_trace_spans_no_duration_note_without_end_time(monkeypatch: pytest.MonkeyPatch):
    obs = {"id": "g1", "traceId": "t", "type": "GENERATION", "startTime": "2026-12-22T10:00:00Z", "endTime": None}
    _fake_langfuse(monkeypatch, [obs])
    assert "duration_note" not in get_trace_spans("t")["spans"][0]


# --- Neon tools: wrong id kind, not found ------------------------------------


def test_neon_tools_reject_trace_id_passed_as_run_id(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost/db?sslmode=require")
    res = get_recent_agent_runs(run_id="07ca46f515dae70be7a0fc4b1d32b11c")
    assert res["error_type"] == "bad_argument"
    assert "get_trace_spans" in res["next_step"]


def test_get_agent_step_detail_not_found_points_to_step_list(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost/db?sslmode=require")

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql: str, params: Any = None) -> None:
            pass

        def fetchone(self):
            return None

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return Cursor()

    import psycopg

    monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: Conn())
    res = get_agent_step_detail("run-1", 9)
    assert res["error_type"] == "not_found"
    assert "get_recent_agent_runs" in res["next_step"]


def test_get_recent_agent_runs_classifies_db_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost/db?sslmode=require")
    import psycopg

    def boom(*args: Any, **kwargs: Any) -> None:
        raise OperationalError("connection timeout expired")

    monkeypatch.setattr(psycopg, "connect", boom)
    res = get_recent_agent_runs()
    assert res["error_type"] == "connection"
    assert res["retryable"] is True


# --- GitHub file reading ------------------------------------------------------


def test_read_pickforme_file_start_past_end(monkeypatch: pytest.MonkeyPatch):
    class FakeResp:
        text = "a\nb\nc"

        def raise_for_status(self) -> None:
            pass

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: FakeResp())
    res = read_pickforme_file("src/app.py", start_line=10)
    assert res["error_type"] == "bad_argument"
    assert "3 lines" in res["error"]


def test_read_pickforme_file_reports_next_start_line(monkeypatch: pytest.MonkeyPatch):
    class FakeResp:
        text = "\n".join(f"line {i}" for i in range(1, 301))

        def raise_for_status(self) -> None:
            pass

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: FakeResp())
    res = read_pickforme_file("src/app.py", start_line=1, end_line=300)
    assert res["end_line"] == 200
    assert res["has_more"] is True
    assert res["next_start_line"] == 201
    assert res["notes"]


def test_read_pickforme_file_404_is_not_found(monkeypatch: pytest.MonkeyPatch):
    def missing(*args: Any, **kwargs: Any) -> None:
        raise _status_error(404)

    monkeypatch.setattr(httpx, "get", missing)
    res = read_pickforme_file("src/nope.py")
    assert res["error_type"] == "not_found"
    assert "list_pickforme_files" in res["next_step"]


# --- save_eval_case -----------------------------------------------------------


def test_save_eval_case_reports_overwrite_and_bad_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TRIAGE_EVAL_CASES_DIR", str(tmp_path))
    first = save_eval_case(case_id="case-1", title="t", root_cause="r")
    second = save_eval_case(case_id="case-1", title="t2", root_cause="r2")
    assert first["overwritten"] is False
    assert second["overwritten"] is True

    bad = save_eval_case(case_id="???", title="t", root_cause="r")
    assert bad["error_type"] == "bad_argument"


# --- descriptions: every tool and every parameter is documented --------------


def test_every_tool_parameter_has_a_description():
    """Fails when a new tool or parameter is added without a description in the MCP schema."""
    tools = asyncio.run(mcp.list_tools())
    assert tools
    for tool in tools:
        description = tool.description or ""
        assert "Use when" in description, f"{tool.name}: description must say when to use it"
        assert "Don't use for" in description, f"{tool.name}: description must say when not to use it"
        assert "Returns" in description, f"{tool.name}: description must say what it returns"
        for name, prop in (tool.inputSchema or {}).get("properties", {}).items():
            assert prop.get("description"), f"{tool.name}.{name} has no description"


# --- client side ----------------------------------------------------------------


def test_mcp_client_timeout_returns_actionable_error():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    class SlowSession:
        async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
            await asyncio.sleep(5)

    client = MCPStdioClient(call_timeout_s=0.1)
    client._loop = loop
    client._session = SlowSession()  # type: ignore[assignment]
    try:
        res = client.call_tool("get_trace_spans", {"trace_id": "t"})
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()

    assert res["error_type"] == "timeout"
    assert res["retryable"] is True
    assert "get_trace_spans" in res["error"]


def test_mcp_client_maps_is_error_results():
    result = SimpleNamespace(
        isError=True,
        structuredContent=None,
        content=[SimpleNamespace(text="Error executing tool get_trace_spans: 1 validation error")],
    )
    res = MCPStdioClient._extract_result(result)
    assert res["error_type"] == "tool_exception"
    assert "validation error" in res["error"]
    assert res["retryable"] is False


class _RecordingLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.tools_seen: list[list[str]] = []
        self.messages_seen: list[list[dict[str, Any]]] = []

    def generate(self, system_prompt: str, messages: list[dict[str, Any]], tools: list[ToolSpec]) -> LLMResponse:
        self.tools_seen.append([t.name for t in tools])
        self.messages_seen.append(list(messages))
        return self._responses.pop(0)


def _tools() -> dict[str, ToolSpec]:
    return {
        "check_neon_health": ToolSpec(
            name="check_neon_health", description="", permission=ToolPermission.READ, fn=lambda: {"ok": True}
        ),
        "save_eval_case": ToolSpec(
            name="save_eval_case", description="", permission=ToolPermission.WRITE, fn=lambda **kw: {"saved": True}
        ),
    }


def test_read_only_harness_does_not_offer_write_tools():
    llm = _RecordingLLM([LLMResponse(text="ok")])
    harness = TriageHarness(llm_client=llm, skill_loader=SkillLoader("skills"), tools=_tools(), read_only=True)
    harness.run("查 DB")
    assert "save_eval_case" not in llm.tools_seen[0]
    assert "check_neon_health" in llm.tools_seen[0]

    llm_rw = _RecordingLLM([LLMResponse(text="ok")])
    TriageHarness(llm_client=llm_rw, skill_loader=SkillLoader("skills"), tools=_tools()).run("查 DB")
    assert "save_eval_case" in llm_rw.tools_seen[0]


def test_harness_never_returns_empty_error_message():
    def raises_timeout() -> None:
        raise TimeoutError()

    tools = {
        "slow_tool": ToolSpec(name="slow_tool", description="", permission=ToolPermission.READ, fn=raises_timeout),
    }
    llm = _RecordingLLM([LLMResponse(tool_calls=[ToolCallRequest("slow_tool", {})]), LLMResponse(text="done")])
    TriageHarness(llm_client=llm, skill_loader=SkillLoader("skills"), tools=tools).run("x")
    tool_message = llm.messages_seen[-1][-1]
    payload = json.loads(tool_message["content"])
    assert payload["error"]
    assert payload["error_type"] == "timeout"
    assert payload["retryable"] is True
