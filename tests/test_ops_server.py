"""Offline unit tests for FastMCP ops_server tools."""

import json
from pathlib import Path
from typing import Any

import pytest
from src.mcp_server.ops_server import (
    TOOL_PERMISSIONS,
    _compact_io,
    _trace_id_for_run,
    check_llm_providers,
    check_neon_health,
    fetch_failed_traces,
    get_agent_llm_calls,
    get_agent_step_detail,
    get_observation_detail,
    get_recent_agent_runs,
    get_trace_spans,
    list_pickforme_files,
    read_pickforme_file,
    save_eval_case,
    search_pickforme_code,
)


def test_tool_permissions_classification():
    assert TOOL_PERMISSIONS["fetch_failed_traces"] == "READ"
    assert TOOL_PERMISSIONS["get_trace_spans"] == "READ"
    assert TOOL_PERMISSIONS["get_observation_detail"] == "READ"
    assert TOOL_PERMISSIONS["check_neon_health"] == "READ"
    assert TOOL_PERMISSIONS["get_recent_agent_runs"] == "READ"
    assert TOOL_PERMISSIONS["get_agent_step_detail"] == "READ"
    assert TOOL_PERMISSIONS["get_agent_llm_calls"] == "READ"
    assert TOOL_PERMISSIONS["check_llm_providers"] == "READ"
    assert TOOL_PERMISSIONS["list_pickforme_files"] == "READ"
    assert TOOL_PERMISSIONS["search_pickforme_code"] == "READ"
    assert TOOL_PERMISSIONS["read_pickforme_file"] == "READ"
    assert TOOL_PERMISSIONS["save_eval_case"] == "WRITE"


def test_langfuse_tools_handle_missing_keys(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)

    traces = fetch_failed_traces()
    assert traces["error_type"] == "config"
    assert traces["retryable"] is False
    assert "LANGFUSE_PUBLIC_KEY" in traces["error"]

    spans = get_trace_spans("trace-123")
    assert spans["error_type"] == "config"


def test_check_neon_health_missing_database_url(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    res = check_neon_health()
    assert res["ok"] is False
    assert "DATABASE_URL" in res["error"]

    assert res["retryable"] is False
    assert "next_step" in res

    runs = get_recent_agent_runs()
    assert "DATABASE_URL" in runs["error"]
    assert runs["error_type"] == "config"


def test_check_llm_providers_never_leaks_keys(monkeypatch: pytest.MonkeyPatch):
    """Bug fix: checks the providers the agent really uses (Gemini + Groq), offline, and never echoes keys."""
    monkeypatch.setenv("GEMINI_API_KEY", "secret-gemini-key")
    monkeypatch.setenv("GROQ_API_KEY", "secret-groq-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test-model")
    calls: list[tuple[str, dict[str, str]]] = []

    class FakeResp:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

    def fake_get(url: str, headers: dict[str, str] | None = None, **kwargs: Any) -> FakeResp:
        calls.append((url, dict(headers or {})))
        return FakeResp(200 if "googleapis" in url else 401)

    import httpx

    monkeypatch.setattr(httpx, "get", fake_get)
    res = check_llm_providers()
    serialized = json.dumps(res)
    assert res["gemini"]["configured"] is True
    assert res["gemini"]["reachable"] is True
    assert res["gemini"]["model"] == "gemini-test-model"
    assert res["groq"]["configured"] is True
    assert res["groq"]["reachable"] is False
    assert res["groq"]["error"] == "API key rejected"
    assert "ollama" not in res
    assert "secret-gemini-key" not in serialized
    assert "secret-groq-key" not in serialized
    assert any("gemini-test-model" in url for url, _ in calls)
    assert any("api.groq.com" in url for url, _ in calls)
    assert all("secret" not in url for url, _ in calls)


def test_check_llm_providers_skips_unconfigured(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    import httpx

    def fail_get(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no network call expected when nothing is configured")

    monkeypatch.setattr(httpx, "get", fail_get)
    res = check_llm_providers()
    assert res["gemini"]["configured"] is False
    assert res["gemini"]["reachable"] is None
    assert res["groq"]["reachable"] is None


def test_check_llm_providers_reports_timeout(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    import httpx

    def timeout_get(*args: Any, **kwargs: Any) -> None:
        raise httpx.ConnectTimeout("slow")

    monkeypatch.setattr(httpx, "get", timeout_get)
    res = check_llm_providers()
    assert res["gemini"]["reachable"] is False
    assert "timeout" in res["gemini"]["error"]


def test_save_eval_case_writes_sanitized_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TRIAGE_EVAL_CASES_DIR", str(tmp_path))
    res = save_eval_case(
        case_id="../bad/path case 01",
        title="Stage 2 empty places",
        root_cause="Google Places returned 0 results",
        trace_id="tr-999",
        reproduction_input={"city": "Tokyo", "budget": 1000},
        expected_behavior="Fallback gracefully",
    )
    assert res["saved"] is True
    out_file = Path(res["path"])
    assert out_file.parent == tmp_path
    assert out_file.exists()

    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["trace_id"] == "tr-999"
    assert data["root_cause"] == "Google Places returned 0 results"


def test_compact_io_preserves_all_stores_while_shrinking_reviews():
    long_review = "とても美味しいコーヒーでした。" * 40
    payload = json.dumps(
        {
            "aligned_stores": [
                {
                    "name_ja": f"Store-{idx}",
                    "tabelog_rating": 3.5,
                    "price_dinner": "￥1,000～￥1,999",
                    "sample_reviews": [{"text": long_review}],
                }
                for idx in range(6)
            ]
        },
        ensure_ascii=False,
    )
    compacted = _compact_io(payload)
    assert isinstance(compacted, dict)
    stores = compacted["aligned_stores"]
    assert len(stores) == 6
    assert [s["name_ja"] for s in stores] == [f"Store-{i}" for i in range(6)]
    assert all(s["price_dinner"] == "￥1,000～￥1,999" for s in stores)
    assert "use detail tool" in stores[0]["sample_reviews"][0]["text"]


def test_get_recent_agent_runs_query_and_chat_id_filters(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/db?sslmode=require")
    recorded_queries: list[tuple[str, Any]] = []

    class FakeCursor:
        def __init__(self) -> None:
            self._call = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql: str, params: Any = None) -> None:
            self._call += 1
            recorded_queries.append((sql, params))

        def fetchall(self):
            if self._call == 1:
                return [("run-1", 12345, "藏前 咖啡", "gemini", 100, 500, "completed", None)]
            return [("run-1", 1, "state_1", "intent", {"q": "咖啡"}, '{"ok": true}', 50, None, None)]

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return FakeCursor()

    import psycopg

    monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: FakeConn())
    result = get_recent_agent_runs(limit=3, query="咖啡", chat_id=12345)
    runs = result["runs"]
    assert result["count"] == 1
    assert runs[0]["run_id"] == "run-1"
    assert runs[0]["langfuse_trace_id"] == _trace_id_for_run("run-1")
    assert runs[0]["steps"][0]["tool_output"] == {"ok": True}
    first_sql, first_params = recorded_queries[0]
    assert "user_query ILIKE %s" in first_sql
    assert "chat_id = %s" in first_sql
    assert first_params == ("%咖啡%", 12345, 3)


def test_get_agent_step_detail_paginates(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/db?sslmode=require")

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql: str, params: Any = None) -> None:
            pass

        def fetchone(self):
            return ("state_3", "tabelog", {"k": "v"}, "A" * 500, 120, None, None)

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return FakeCursor()

    import psycopg

    monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: FakeConn())
    res = get_agent_step_detail("run-1", 3, offset=100, max_chars=250)
    assert res["tool_output"]["offset"] == 100
    assert res["tool_output"]["returned_chars"] == 250
    assert res["tool_output"]["total_chars"] == 500
    assert res["tool_output"]["has_more"] is True


def test_get_observation_detail_paginates(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")

    class FakeResp:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, Any]:
            return {
                "id": "obs-1",
                "traceId": "tr-1",
                "name": "synthesis",
                "type": "GENERATION",
                "level": "DEFAULT",
                "statusMessage": "",
                "input": "prompt",
                "output": "B" * 400,
            }

    import httpx

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: FakeResp())
    res = get_observation_detail("obs-1", offset=0, max_chars=200)
    assert res["id"] == "obs-1"
    assert res["output"]["returned_chars"] == 200
    assert res["output"]["has_more"] is True


def test_search_pickforme_code_zipball_without_token(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pickforme-main/scripts/analyze.py", "aligned_stores = []\n")
        zf.writestr("pickforme-main/src/pipeline.py", "def run():\n    aligned_stores = stores[:3]\n    return aligned_stores\n")
        zf.writestr("pickforme-main/README.md", "# PickForMe\n")

    class FakeResp:
        status_code = 200
        content = buf.getvalue()

        def raise_for_status(self) -> None:
            pass

    import httpx

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: FakeResp())
    result = search_pickforme_code("aligned_stores", max_results=1)
    matches = result["matches"]
    assert len(matches) == 1
    assert result["possibly_more"] is True
    assert matches[0]["path"] == "src/pipeline.py"
    assert matches[0]["line"] == 2
    assert matches[0]["source"] == "zip_content_search"


def test_list_pickforme_files_filters_prefix(monkeypatch: pytest.MonkeyPatch):
    class FakeResp:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, Any]:
            return {
                "tree": [
                    {"type": "blob", "path": "src/agent/pipeline.py"},
                    {"type": "blob", "path": "src/agent/stages/synthesis.py"},
                    {"type": "blob", "path": "scripts/analyze.py"},
                ]
            }

    import httpx

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: FakeResp())
    res = list_pickforme_files(prefix="src/")
    assert res["total_matched"] == 2
    assert res["files"] == ["src/agent/pipeline.py", "src/agent/stages/synthesis.py"]


def test_read_pickforme_file_and_invalid_path(monkeypatch: pytest.MonkeyPatch):
    assert "error" in read_pickforme_file("../secrets.env")

    class FakeResp:
        text = "\n".join(f"line {i}" for i in range(1, 11))

        def raise_for_status(self) -> None:
            pass

    import httpx

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: FakeResp())
    res = read_pickforme_file("src/app.py", start_line=2, end_line=4)
    assert res["start_line"] == 2
    assert res["end_line"] == 4
    assert res["total_lines"] == 10
    assert "2: line 2" in res["content"]


# --- Langfuse <-> Neon run_id linking (PickForMe trace id = sha256(run_id)[:16]) ---


def test_trace_id_for_run_matches_pickforme_seeded_langfuse_id():
    """與 PickForMe telemetry.trace_id_for_run / Langfuse.create_trace_id(seed=run_id) 相同 (固定值釘住演算法)。"""
    assert _trace_id_for_run("abc") == "ba7816bf8f01cfea414140de5dae2223"
    assert _trace_id_for_run(None) is None


class _FakeConn:
    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self._cursor


class _FakeLLMCallsCursor:
    def __init__(self, table_exists: bool = True) -> None:
        self.table_exists = table_exists
        self.queries: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        self.queries.append(sql)

    def fetchone(self):
        return (self.table_exists,)

    def fetchall(self):
        prompt = [{"role": "system", "content": "S" * 600}, {"role": "user", "content": "新宿 拉麵"}]
        return [
            (1, "gemini", prompt, "完整回覆" * 100, 900, 100, 1000, 800, "ok", None, None),
            (2, "groq", [], None, None, None, None, 60000, "cancelled", "CancelledError", None),
        ]


def test_get_agent_llm_calls_lists_and_paginates_full_prompt(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/db?sslmode=require")
    import psycopg

    monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: _FakeConn(_FakeLLMCallsCursor()))

    listing = get_agent_llm_calls("run-1")
    assert listing["call_count"] == 2
    assert listing["langfuse_trace_id"] == _trace_id_for_run("run-1")
    assert "use detail tool" in listing["calls"][0]["prompt"][0]["content"]
    assert listing["calls"][1]["status"] == "cancelled"

    detail = get_agent_llm_calls("run-1", call_index=1, offset=0, max_chars=300)
    assert detail["model"] == "gemini"
    assert detail["prompt"]["has_more"] is True
    assert detail["completion"]["total_chars"] == 400

    missing = get_agent_llm_calls("run-1", call_index=9)
    assert missing["error_type"] == "not_found"
    assert missing["retryable"] is False
    assert missing["available_call_indexes"] == [1, 2]
    assert "[1, 2]" in missing["next_step"]


def test_get_agent_llm_calls_reports_missing_table(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/db?sslmode=require")
    import psycopg

    cursor = _FakeLLMCallsCursor(table_exists=False)
    monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: _FakeConn(cursor))
    res = get_agent_llm_calls("run-1")
    assert "init_db" in res["error"]
    assert res["error_type"] == "schema"
    assert res["retryable"] is False
    assert not any("FROM agent_llm_calls" in q for q in cursor.queries)


def test_fetch_failed_traces_and_spans_expose_neon_run_id(monkeypatch: pytest.MonkeyPatch):
    """PickForMe 以 trace_context 建立的 root 可能帶遠端 parent id：以名稱辨識 root，並從 metadata 取出 run_id。"""
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    captured: dict[str, Any] = {}
    observations = [
        {
            "traceId": "t1",
            "name": "search-places",
            "parentObservationId": "root-obs",
            "level": "ERROR",
            "statusMessage": "ValueError: boom",
            "input": {"keyword": "拉麵"},
            "output": None,
            "metadata": {},
            "startTime": "2026-12-21T10:00:01Z",
        },
        {
            "traceId": "t1",
            "name": "handle-user-request",
            "parentObservationId": "remote-parent",
            "level": "ERROR",
            "statusMessage": "ValueError: boom",
            "input": {"message": "新宿 拉麵"},
            "output": {"length": 20, "preview": "抱歉"},
            "metadata": {"run_id": "run-1"},
            "startTime": "2026-12-21T10:00:00Z",
        },
    ]

    def fake_fetch(params: dict[str, Any]) -> list[dict[str, Any]]:
        captured.update(params)
        return observations

    monkeypatch.setattr("src.mcp_server.ops_server._fetch_observations", fake_fetch)
    traces = fetch_failed_traces(only_errors=True)["traces"]
    assert "metadata" in captured["fields"]
    assert traces[0]["run_id"] == "run-1"
    assert traces[0]["name"] == "handle-user-request"
    assert "新宿 拉麵" in json.dumps(traces[0]["input_preview"], ensure_ascii=False)

    spans = get_trace_spans("t1")
    assert spans["run_id"] == "run-1"


RUN_ID_FIXTURE = "85c50892-b445-4b7f-8b6b-3b2a3a2b22e0"
TRACE_ID_FIXTURE = "07ca46f515dae70be7a0fc4b1d32b11c"


def _capture_trace_queries(monkeypatch: pytest.MonkeyPatch, observations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    calls: list[dict[str, Any]] = []

    def fake_fetch(params: dict[str, Any]) -> list[dict[str, Any]]:
        calls.append(dict(params))
        return observations

    monkeypatch.setattr("src.mcp_server.ops_server._fetch_observations", fake_fetch)
    return calls


def test_trace_id_fixture_matches_real_pickforme_run():
    assert _trace_id_for_run(RUN_ID_FIXTURE) == TRACE_ID_FIXTURE


def test_get_trace_spans_accepts_neon_run_id_and_derives_trace_id(monkeypatch: pytest.MonkeyPatch):
    """傳入帶連字號的 Neon run_id 時，必須換算成 Langfuse trace id 再查，而不是原樣查到 0 筆。"""
    calls = _capture_trace_queries(monkeypatch, [])
    result = get_trace_spans(RUN_ID_FIXTURE)
    assert calls[0]["traceId"] == TRACE_ID_FIXTURE
    assert result["trace_id"] == TRACE_ID_FIXTURE
    assert result["run_id"] == RUN_ID_FIXTURE
    assert result["trace_id_source"] == "derived_from_run_id"


def test_get_trace_spans_normalizes_uppercase_run_id(monkeypatch: pytest.MonkeyPatch):
    calls = _capture_trace_queries(monkeypatch, [])
    result = get_trace_spans("  " + RUN_ID_FIXTURE.upper() + " ")
    assert calls[0]["traceId"] == TRACE_ID_FIXTURE
    assert result["run_id"] == RUN_ID_FIXTURE


def test_get_trace_spans_passes_hex_trace_id_through(monkeypatch: pytest.MonkeyPatch):
    observations = [{"traceId": TRACE_ID_FIXTURE, "name": "handle-user-request", "metadata": {"run_id": RUN_ID_FIXTURE}}]
    calls = _capture_trace_queries(monkeypatch, observations)
    result = get_trace_spans(TRACE_ID_FIXTURE)
    assert calls[0]["traceId"] == TRACE_ID_FIXTURE
    assert result["trace_id"] == TRACE_ID_FIXTURE
    assert result["trace_id_source"] == "input"
    assert result["run_id"] == RUN_ID_FIXTURE
    assert result["span_count"] == 1


def test_get_trace_spans_lowercases_uppercase_hex_trace_id(monkeypatch: pytest.MonkeyPatch):
    calls = _capture_trace_queries(monkeypatch, [])
    result = get_trace_spans(TRACE_ID_FIXTURE.upper())
    assert calls[0]["traceId"] == TRACE_ID_FIXTURE
    assert result["trace_id_source"] == "input"


def test_get_trace_spans_keeps_non_hex_custom_trace_id_case(monkeypatch: pytest.MonkeyPatch):
    calls = _capture_trace_queries(monkeypatch, [])
    get_trace_spans("Custom-Trace-ABC")
    assert calls[0]["traceId"] == "Custom-Trace-ABC"


def test_eval_case_stores_run_id_and_derived_trace_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TRIAGE_EVAL_CASES_DIR", str(tmp_path))
    res = save_eval_case(case_id="case-1", title="t", root_cause="r", run_id="run-1")
    data = json.loads(Path(res["path"]).read_text(encoding="utf-8"))
    assert data["run_id"] == "run-1"
    assert data["trace_id"] == _trace_id_for_run("run-1")
