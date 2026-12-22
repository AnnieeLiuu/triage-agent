---
name: triage-langfuse-trace
description: 排查 PickForMe 最近請求經過、輸出異常、缺資料（如預算/評分）或 Langfuse 失敗 Trace 的標準 SOP。
---

# SOP: PickForMe 請求經過與故障排查

## 適用情境
- 使用者問「剛剛發生了什麼事情」、「為什麼輸出怪怪的 / 被截斷」、「為什麼某間店沒有預算/金額」或「Langfuse 出現失敗 / 低分 Trace」。

## 兩邊分工
- **Langfuse 只留摘要**（耗時、錯誤等級、模型、token、輸入輸出長度與預覽）：用來找出哪一次請求、哪一步出錯。
- **Neon 是完整紀錄**：步驟完整輸入輸出在 `agent_steps`，完整 LLM prompt／回覆在 `agent_llm_calls`。
- **同一個 ID**：`fetch_failed_traces` / `get_trace_spans` 回傳的 `run_id` 就是 Neon `run_id`；`get_recent_agent_runs` 回傳的 `langfuse_trace_id` 可直接丟給 `get_trace_spans`。
- **`get_trace_spans` 兩種 ID 都可以傳**：Langfuse trace id（32 位 hex、無連字號）會轉小寫後查詢；Neon `run_id`（帶連字號的 UUID，例如 `85c50892-b445-4b7f-8b6b-3b2a3a2b22e0`）會先換算成 trace id（`sha256(run_id)` 前 16 bytes 的 hex，例如 `07ca46f515dae70be7a0fc4b1d32b11c`）再查。回傳的 `trace_id_source` 會標明 `input` 或 `derived_from_run_id`。trace id 與 run_id 不同，**不可**把 run_id 當成 trace id 比對。

## 工具回傳怎麼讀
- **`error`**：看 `retryable` 和 `next_step`。`retryable` 為 false（設定錯、參數錯、找不到）時不要用相同參數重試，照 `next_step` 改參數或如實回報；為 true（逾時、429、5xx、Neon 喚醒中）最多重試一次。
- **`no_results: true`**：查詢成功但沒有資料，照 `next_step` 放寬條件，不要當成系統故障。
- **`notes` / `possibly_truncated` / `has_more`**：參數被調整或結果不完整，結論前先補查。

## 排查步驟
1. **調閱 Neon 執行步驟（看全貌）**：呼叫 `get_recent_agent_runs`（必要時帶 `query`、`chat_id` 或 `run_id` 過濾），比對各 step 的 `tool_input` 與 `tool_output`（例如前後步驟清單數量或欄位變化）與 `error_message`。
2. **按需補查細節（禁止對截斷資料腦補）**：
   - 若某步出現 `[truncated` 且需要看評論原文或完整輸出，呼叫 `get_agent_step_detail(run_id, step_number)`（可帶 `offset` 分段）。
   - 若要看 LLM 實際收到的完整 prompt 或完整回覆，呼叫 `get_agent_llm_calls(run_id)` 列出該次所有 LLM 呼叫，再以 `get_agent_llm_calls(run_id, call_index=N)` 分段讀取（Langfuse 只有摘要，不要用 `get_observation_detail` 找完整 prompt）。
   - 若要交叉比對耗時或找失敗請求，呼叫 `fetch_failed_traces()`（預設只列失敗的請求；要看全部近期請求帶 `only_errors=False`）→ 拿回傳的 `run_id` 回到 Neon；或用 `get_recent_agent_runs` 的 `langfuse_trace_id` 呼叫 `get_trace_spans`。Pipeline 例外的原因看 `pipeline_error` 步驟的 `error_message`。
3. **驗證最新 PickForMe 程式碼邏輯**：當前後步驟數量不一致或懷疑排序、預算、品類過濾條件時，呼叫 `list_pickforme_files` / `search_pickforme_code` 與 `read_pickforme_file` 直接讀取 `AnnieeLiuu/pickforme` 最新程式實作，以實際程式碼為準。
4. **補充健康檢查（視需要）**：懷疑 DB 異常載入 `triage-db-neon`；懷疑模型額度或熱切換異常呼叫 `check_llm_providers()`。
5. **輸出具體結論**：明確指出 `run_id` / `trace_id`、使用模型、實際數值／程式碼位置與修復建議（未查證的細節不可推測）。
6. **詢問是否轉存 Eval**：若已確認可重現根因，詢問使用者是否載入 `triage-eval-capture` 轉存案例（雲端環境將依權限閘門禁止寫入）。
