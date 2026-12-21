# Plan: 以同一個 run_id 對應 PickForMe 的 Langfuse 與 Neon 紀錄

狀態：已實作，待合併（2026-12-21）。對應 PickForMe PR：AnnieeLiuu/pickforme#1。

## 背景

PickForMe 改為：Langfuse trace id 由 Neon `agent_runs.run_id` 推導（`sha256(str(run_id))` 前 16 bytes 轉 hex，與 `Langfuse.create_trace_id(seed=run_id)` 相同），並寫入 trace `metadata.run_id`；Langfuse 輸入輸出只留摘要；完整 LLM prompt / completion 改存 Neon 新表 `agent_llm_calls`。triage-agent 的讀取工具需要跟上，否則排查時看不到完整 prompt，也無法在兩邊之間跳轉。

## 變更（`src/mcp_server/ops_server.py`）

1. `fetch_failed_traces`：多取 `metadata` 欄位，每筆回傳 `run_id`；root 以 `parentObservationId is None` **或**名稱為 `handle-user-request` 辨識（以 `trace_context` 建立的 root 可能帶遠端 parent id）。
2. `get_trace_spans`：回傳 `run_id`。
3. `get_recent_agent_runs` / `get_agent_step_detail`：回傳 `langfuse_trace_id`（本地以 hashlib 重算，不依賴 Langfuse SDK 版本）。
4. 新增 READ 工具 `get_agent_llm_calls(run_id, call_index=None, offset=0, max_chars=8000)`：不帶 `call_index` 列出整個 run 的 LLM 呼叫（精簡），帶 `call_index` 回傳完整 prompt / completion（分段）。表未建立時回傳提示執行 PickForMe `init_db`。
5. `save_eval_case`：新增 `run_id`；只給 `run_id` 時自動推導 `trace_id`。

另：`src/harness.py` System Prompt 防腦補規則加入 `get_agent_llm_calls`；`skills/triage-langfuse-trace.md`、`skills/triage-eval-capture.md`、`README.md`、`CHANGELOG.md` 同步。

## 不改

triage-agent 自身的 Langfuse 追蹤（`src/telemetry.py` 使用 v2 `client.trace()`，`langfuse>=2.0.0` 未鎖版本，裝到 v3 以上時可能靜默降級為 NoOp）另案處理。

## 測試

`tests/test_ops_server.py`：trace id 演算法釘住固定值、`get_agent_llm_calls` 列表 / 分段 / 表不存在、`fetch_failed_traces` 由 metadata 取 `run_id` 與以名稱辨識 root、`get_trace_spans` 回傳 `run_id`、`get_recent_agent_runs` 回傳 `langfuse_trace_id`、eval case 存兩個 ID。`tests/test_mcp_client.py` 工具清單加入新工具。
