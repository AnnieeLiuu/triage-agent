# Plan: 排查回覆要引用工具回傳的實際數值，不補推測（#9）

狀態：已實作，待合併（2026-12-25）。Annie 於 2026-12-25 確認本計畫後開始實作。

## 背景

2026-12-25 線上排查 run `85c50892-…` 時，bot 回「該步驟耗時 9.6 秒（含 timeout 與 retry）」。實際上 `get_agent_llm_calls` 已回傳 Gemini 等了 8,912ms 才回 503、沒有重試，qwen 733ms 成功；bot 有呼叫這個工具，卻沒引用數字，反而補了資料沒有的「timeout 與 retry」。

System Prompt 第 2 條只寫「不可猜測未驗證的資訊」，沒有要求耗時、錯誤、備援這類結論要附上工具回傳的數值與來源；第 6 條的 150–250 字限制讓模型傾向概括帶過。

## 變更

1. **System Prompt（`src/harness.py` `build_system_prompt`）**：在第 2 條後面補一句，不新增條號、不動其他條：
   > 說明耗時、錯誤或備援時，要引用工具回傳的實際數值與欄位（例如「Gemini 8,912ms 後回 503（`agent_llm_calls.latency_ms`），改用 qwen 733ms 成功」）；資料沒有顯示的機制（重試、timeout 設定、原因推測）不可寫成事實，需要時標明「推測」或說明查不到。
   - 150–250 字限制不變；數值放在既有的「關鍵證據」條列裡。
2. **SOP（`skills/triage-langfuse-trace.md`）「輸出具體結論」那一步**：同步寫明同一條規則，並舉耗時的例子。
3. **測試（全部離線）**：`tests/test_trajectory.py` 確認 System Prompt（一般與唯讀模式）都包含這條規則的關鍵字（`latency_ms`、「不可寫成事實」）；`tests/test_skills_loader.py` 確認 SOP 有同一條。模型輸出品質不在離線測試範圍。
4. **不碰**：工具回傳格式、其他 Prompt 條文、CI、部署設定。

## 取捨

- 考慮過在工具端（`get_agent_llm_calls`）回傳一段現成的耗時摘要讓模型照抄；但這會改對外介面且只解決耗時一類。先用 Prompt 規則處理，線上觀察後再決定要不要做。
- 不新增獨立條號，避免 System Prompt 變長、條號位移影響既有測試與 SOP 引用。

## 驗證

- `ruff`、`pytest` 全過。
- 合併部署後，從 Telegram 重問 run `85c50892-…`，確認回覆引用 8,912ms / 733ms，且不再出現「含 timeout 與 retry」。

## 相依

PR #11（#10）也改 `skills/triage-langfuse-trace.md` 與 `CHANGELOG.md`，並把「輸出具體結論」從第 5 步順延為第 6 步。本 PR 在 #11 合併後再從最新 `main` rebase，避免衝突。

## 文件

`CHANGELOG.md`；SOP 如上。README / AGENTS.md 不需改。
