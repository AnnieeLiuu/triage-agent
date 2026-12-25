# AGENTS.md — PickForMe Incident Triage Agent

本文件定義此專案的開發規範、架構約束與強制驗收門檻，供所有 AI Agent 與開發者遵循。

## 1. 核心強制規範（Bugfix / Feature / Docs）

1. **任何錯誤修正或新功能，必須補進離線測試（CI）**
   - 凡修改 `src/` 或 `cli.py`，必須在 `tests/` 補上對應的**完全離線單元／整合測試**（使用 mock / `TestClient` / `monkeypatch` / `ScriptedLLM`）。
   - **禁止**在 `tests/` 或 CI 中發送真實 Telegram 訊息、呼叫真實 Gemini API、或依賴外部網路／線下 `.env` 金鑰。
2. **程式碼異動必須同步更新相關文件（`*.md`）**
   - 修改架構、工具介面、環境變數、排錯流程或部署行為時，必須同步更新 `README.md`、`AGENTS.md` 或 `skills/*.md`。
3. **Git Hook（`.git/hooks/pre-push`）強制攔截**
   - 推送前會自動執行：
     1. `python -m ruff check src tests cli.py`
     2. `python -m pytest -q`
     3. **變更防呆檢查**：若 `origin/main..HEAD` 改動了 `src/` 或 `cli.py`，但未同步更新 `tests/` 下的測試檔案 **或** 未更新任何 `*.md` 文件，hook 會直接阻擋 `git push`（僅在純緊急狀況且經人類同意時才可使用 `--no-verify`）。
4. **Plan 只留給需要權衡方案的大改動（`docs/superpowers/plans/YYYY-MM-DD-<topic>.md`）**
   - 有多種做法要取捨、且改動大（例如重寫 `harness.py` 核心流程、大幅變更對外介面）時，先寫 Plan 並確認後再實作。
   - 其他改動（bugfix、小功能、prompt／SOP 調整、補測試）直接開 PR，原因寫在 PR 描述；小 PR 不需要另外寫 review 留言。

5. **Issue 只在需要時開**
   - 問題要討論、要記錄但暫時不修、或跨 repo 交接時，用繁體中文開 issue，寫問題、原因與修法結論；PR 描述寫 `Closes #N`。
   - 馬上就修的小問題直接開 PR，不必先開 issue。

6. **避免鑽牛角尖**
   - **先問會不會影響使用者**：只影響排查工具自身措辭、或只影響過渡期／歷史資料的問題，預設不修，最多開 issue 記一筆。
   - **不依單一案例調整**：prompt、SOP 與工具行為不因一筆 run 就改；同類問題重複出現（至少 2～3 次）再處理。
   - **不修「修正的修正」**：要改剛加上的說明、門檻或特例之前，先停下來確認是否值得；會隨時間消失的問題不加門檻與特例。
   - **流程成本不可超過改動本身**：小改動不要疊 issue、Plan、review 留言與 stacked PR。拿不準時先問人類要不要做，不要自行擴大範圍。

## 2. 關鍵架構與實作約束

- **MCP Stdio 環境變數繼承（`src/mcp_client.py`）**：
  - `mcp` Python SDK 的 `StdioServerParameters` 在 `env=None` 時會過濾掉敏感環境變數。`MCPStdioClient` 必須預設繼承 `dict(os.environ)`，否則在無 `.env` 的 Cloud Run 容器內 `ops_server` 會讀不到 `DATABASE_URL` 與 `LANGFUSE_*`。
- **Gemini 3 相容性與 429 限流處理（`src/harness.py`）**：
  - 需使用 `HttpOptions(api_version="v1beta")`，並在多輪 tool calling 中完整保留 `Part.thought_signature`，且將同回合多個 tool response 合併為單一 `user` content。
  - `GeminiClient._call_with_rate_limit_retry` 僅針對短時間 429 RPM（`retryDelay <= 60s`）自動退避重試；若遇到 `PerDay` / `RPD`、`retryDelay > 60s` 或 `404`/`503`/`504` 必須**快速切換備用模型**（`GEMINI_FALLBACK_MODELS`，預設 `gemini-2.5-flash,gemini-3.1-flash-lite`），或切至 Groq 跨 Provider 備援，避免無意義等待。
  - System Prompt 引導模型在單回合平行呼叫多個唯讀工具，將排查回合壓低以減少撞限流機率。
- **Telegram Webhook 安全與排版（`src/telegram_server.py`）**：
  - Cloud Run 端為無狀態唯讀模式：`confirm_fn` 固定為 `False`（fail-closed），不可允許寫入 `evals/cases/`。
  - 需驗證 `X-Telegram-Bot-Api-Secret-Token` 與 `TELEGRAM_ALLOWED_USER_ID`。
  - 模型輸出透過 `_markdown_to_telegram_html()` 轉為 Telegram HTML（`parse_mode="HTML"`），若送出失敗或超長則自動降級為純文字送出，確保不漏訊。
  - `_run_triage_and_reply` 透過 `await asyncio.to_thread(...)` 執行，避免阻塞 FastAPI Event Loop（同時確保 Cloud Run CPU 在請求期間不被節流）。
- **MCP 工具回傳規範（`src/mcp_server/ops_server.py`）**：錯誤一律用 `_tool_error` / `_exception_error` / `_config_error`（含 `retryable` 與 `next_step`），查無資料用 `_no_results`，參數被調整或結果被截斷寫進 `notes`；每個工具描述要有 Use when / Don't use for / Returns，每個參數用 `Annotated[..., Field(description=...)]`，`tests/test_tool_errors.py` 會擋下漏寫。
- **資安**：嚴禁讀取、印出或提交 `.env` 內的任何真實金鑰。

## 3. 文件職責分工（避免本檔膨脹）

- **`AGENTS.md`**（本檔）：**保持精簡**，只放影響實作決策的強制規範與踩雷紅線；不寫架構清單、功能介紹或修改流水帳。
- **`README.md`**：架構組成、檔案清單、環境安裝與 CI/部署說明。
- **`CHANGELOG.md`**：版本異動與重要故障修復紀錄（小修補優先更新此檔）。
- **`skills/*.md`**：各類故障排查 SOP（按需載入）。
- **`docs/`**：設計規格（`superpowers/specs/`）、實作計畫（`superpowers/plans/`）與深度技術筆記。

## 4. 常用指令與自動部署

```powershell
# 程式碼檢查與全套離線測試（必須全數通過）
python -m ruff check src tests cli.py
python -m pytest -v
```

- **CI（`.github/workflows/ci.yml`）**：每次 push / PR 到 `main` 自動執行 `ruff` 與 `pytest -v`。
- **自動部署**：push 到 `main` 後，GCP Cloud Build Trigger（`rmgpgab-triage-agent-api-asia-northeast1-AnnieeLiuu-triage-ajai`）會自動建置並部署至 Cloud Run `triage-agent-api`（`asia-northeast1`）。
