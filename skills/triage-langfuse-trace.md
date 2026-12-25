---
name: triage-langfuse-trace
description: 排查 PickForMe 最近請求經過、輸出異常、缺資料（如預算/評分）或 Langfuse 失敗 Trace 的標準 SOP。
---

# SOP: PickForMe 請求經過與故障排查

## 適用情境
- 使用者問「剛剛發生了什麼事情」、「為什麼輸出怪怪的 / 被截斷」、「為什麼某間店沒有預算/金額」、「推薦的店／地址／評分不對」或「Langfuse 出現失敗 / 低分 Trace」。
- 使用者只給一個 run_id 要你「查一下」時，也要做第 4 步卡片內容核對：流程沒報錯不代表卡片內容正確。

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
4. **卡片內容核對（run 有產出推薦卡片時）**：流程沒報錯不代表卡片正確，未核對前不可判為「產出正常」。
   - 用 `get_agent_step_detail(run_id, step_number)` 取 `state_3_tabelog` 的 `tool_output.aligned_stores`（以及 `tool_input.stores_searched` 的 Google 原始店家）與 `state_4_synthesis` 的 `tool_output.card_content`，逐店比對店名、地址與步行距離、評分、預算、支付方式。
   - 常見檢查點：
     - **分店是否一致**：卡片店名／Tabelog 連結是某分店，地址與距離卻是同品牌另一家分店（`stores_searched` 有多筆同品牌、電話不同時特別注意）。
     - **評分是否被截斷**：`tabelog_rating` 只有一位小數，但評論片段有「総合得点 X.XX」兩位小數，且影響排名順序。
     - **支付方式**：Tabelog `credit_cards` 為空時，PickForMe 會改用 Google Places `acceptsCreditCards` 判斷可否刷卡（刻意設計），這本身不是錯誤；只有兩邊都沒有可刷卡資料、卡片仍寫可刷卡時才算錯。
   - 發現不一致時，用 `search_pickforme_code` / `read_pickforme_file` 找產生該欄位的程式，在結論列出「卡片寫的值、原始資料的值、程式位置」；查不到來源就如實說明。
5. **補充健康檢查（視需要）**：懷疑 DB 異常載入 `triage-db-neon`；懷疑模型額度或熱切換異常呼叫 `check_llm_providers()`。
6. **輸出具體結論**：明確指出 `run_id` / `trace_id`、使用模型、實際數值／程式碼位置與修復建議（未查證的細節不可推測）。
   - 耗時、錯誤與備援要引用工具回傳的數值與來源欄位，例如「Gemini 8,912ms 後回 503（`agent_llm_calls.latency_ms`），改用 qwen 733ms 成功」，不要只寫「該步驟耗時 9.6 秒」這類總數。
   - 資料沒有顯示的機制（重試、timeout 設定、原因推測）不可寫成事實；需要時標明「推測」，或說明查不到。
7. **詢問是否轉存 Eval**：若已確認可重現根因，詢問使用者是否載入 `triage-eval-capture` 轉存案例（雲端環境將依權限閘門禁止寫入）。
