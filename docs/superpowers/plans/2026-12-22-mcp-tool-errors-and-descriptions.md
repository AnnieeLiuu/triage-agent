# Plan: MCP 工具錯誤訊息、工具描述與兩個行為修正

狀態：已實作，待合併（2026-12-22）。Annie 於 2026-12-22 確認以下 6 點後開始實作。

## 背景

唯讀檢查發現：工具錯誤一律回 `Failed ...: {exc}`，模型分不出能不能重試；查無資料回 `[]` 不說明；工具描述多半一行、參數沒有說明；`fetch_failed_traces` 預設回所有 trace；`check_llm_providers` 只 ping Ollama（Cloud Run 上必失敗）；client 端逾時時模型拿到空的錯誤字串，唯讀模式仍把 `save_eval_case` 給模型。

## 變更

1. **錯誤訊息**：`_tool_error` / `_exception_error` / `_config_error` 統一回 `error`、`error_type`、`retryable`、`next_step`。httpx 依狀態碼分類（401/403、404、429、5xx、其他 4xx、逾時、連線），psycopg 依類別名稱分類（OperationalError、DataError、UndefinedTable）。查無資料回 `_no_results`。
2. **工具描述**：12 個工具描述補上 Use when / Don't use for / Returns（欄位與單位）；參數用 `Annotated[..., Field(description=...)]`；參數被調整或結果被截斷寫進 `notes`。三個原本回 list 的工具改回物件以容納 `notes` / `no_results`。
3. **兩個 bug**：`fetch_failed_traces` 的 `only_errors` 預設 `True`；`check_llm_providers` 檢查 Gemini 主模型與 Groq（metadata 端點，不耗 token，不回傳金鑰），移除 Ollama。
4. **client 端**：`MCPStdioClient.call_tool` 逾時回 timeout 錯誤、`isError` 轉結構化錯誤；`TriageHarness` 唯讀時不提供 WRITE 工具、例外訊息為空時補類別名稱；System Prompt 加一條依 `retryable` / `next_step` / `no_results` 處理的規則。
5. **測試**（全部離線）：`tests/test_tool_errors.py` 涵蓋每類錯誤、兩個 bug、client 端兩項，以及「每個工具每個參數都有說明」的 schema 檢查；`tests/test_ops_server.py` 跟著新回傳格式更新，`check_llm_providers` 測試改用假回應。
6. **不碰**：CI、部署設定、正式資料庫。PR 由 Claude 開，合併與部署由 Annie 決定。

## 文件

`CHANGELOG.md`、`README.md`、`AGENTS.md`（工具回傳規範）、`skills/triage-langfuse-trace.md`（怎麼讀工具回傳）、`.env.example`（移除 `OLLAMA_BASE_URL`）。
