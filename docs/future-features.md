# 未來實作功能

This file tracks features that are designed but not yet implemented.
Tasks here are roughly ordered by recommended execution sequence.
Mark items as done by moving them to a "Done" section at the bottom (with date).

---

## 其他想法

### Wiki 顯示 slug → display name 查表

當前 Sources 區塊存純 slug（如 `jed-mckenna-notebook §06`）。可加 render 層：
- 渲染 wiki page 時，比對 slug 與 `list_sources()` 結果
- 如果 slug 在現有 sources 中，顯示 `現顯示名 (slug) §06`
- 如果不在（已刪），保持原樣或加 ⚠

優先序低，現在純 slug 已堪用。

### LLM Wiki Web Search 補完

lint.md 提到 "data gaps that could be filled with a web search" — 將來可加：
- Lint 找出明顯資訊不足的頁
- 提供「🌐 用 web search 補完」選項
- 用 Claude/Gemini 的 web search tool（Grok 也支援）查資料 → 走 ingest 管道補進該頁

需要先決定：用哪個 provider 的 web search、是否所有 provider 都支援。

### PDF OCR fallback

`pdf_utils.py` 對掃描版 PDF 抽不到文字（會做出空 chunks 的 embedding job）。可加：
- 抽取後若全文 < 50 字，警告並 fail job
- 提供 OCR 路徑（如 pytesseract / mistral OCR API）作為選用

### Recent activity tab

`log.md` 現在只能整檔讀。可加：
- Frontend 在 wiki 檢視 modal 多一個「📋 最近活動」分頁
- 後端 `GET /api/wiki/log/recent?limit=20` 回傳最後 N 行
- UI 讓使用者快速看「最近做了什麼 ingest / lint / repair」

---

## Done

- **2026-11-23 — LangGraph Phase 3: Map-Reduce Smart Lint + Wiki 維護分流 Agent**
  - `backend/graphs/smart_lint.py` — 使用 LangGraph `Send` API 實作優先採樣（`deterministic_lint` 問題頁 + `log.md` 最近變更頁優先，其餘依 `PAGE_TYPES` 分組）→ 整頁分批（依模型 `context_chars_limit` 控預算）→ 平行 `lint_batch`（`Semaphore(4)` 控流 + 單批容錯隔離）→ Reduce 跨批無序對去重；升級 `POST /api/wiki/lint/llm`
  - `backend/graphs/wiki_maintainer.py` — 兩階段安全並行 Supervisor/Router Agent：診斷 → `Send` 平行分流 4 類唯讀專責節點（`broken_link` / `orphan` / `duplicate` / `contradiction`）→ 偵測跨提案共用頁衝突 → `interrupt()` 呈現「維護任務總表」→ 使用者勾選後於 per-wiki lock 內依安全順序循序執行（`duplicate` → `broken_link` → `orphan` → 重建 index 與斷鏈掃描 → 建立 `contradiction` 討論串）
  - 新增 `POST /api/wiki/maintain/start`、`POST /api/wiki/maintain/resume`，前端 Wiki 工具列新增「🤖 自動維護 Agent」與 `#maintain-modal`（含「💬 前往討論」一鍵跳轉）
- **2026-11-23 — LangGraph Phase 2: HITL Wiki Ingest & Duplicate Repair (`interrupt()` + Checkpointer)**
  - `backend/graphs/checkpointer.py` — `AsyncSqliteSaver` 持久化於獨立 `data/checkpoints.db`；`cfg`（API Keys）僅透過執行期 `RunnableConfig` 傳入，絕不寫入 checkpoint
  - `backend/graphs/wiki_hitl.py` — 統一 `ingest_qa` 與 `duplicate_merge` 的 HITL Graph（預覽 Diff → `approve` / 帶意見與上一版摘要 `replan` / `cancel`），套用前含樂觀鎖 stale conflict 檢查、`log.md` 快照與斷鏈掃描
  - 新增 `POST /api/wiki/hitl/resume`、設定頁 `wiki.auto_apply_ingest` 開關，升級 `#repair-modal` 支援回饋重規劃與關閉防競態
- **2026-11-19 — LangGraph Phase 1: Adaptive / Corrective RAG 智慧檢索路由 + 歷史對話開關**
  - `backend/graphs/chat_rag.py` — `inspect_and_plan` → `execute_retrieval` → `evaluate_context` 條件重試迴圈 → `generate_answer`；嚴格遵守使用者勾選白名單；混合來源第 1 輪只挑 `SKILL.md` 章節、第 2 輪起解鎖改寫後的 `embedding` 查詢
  - 新增設定頁 `rag.enabled` 與 `rag.max_retrieval_rounds`（1–5）、打字框 `☑ 歷史對話`（`use_history`）、DB `messages.retrieval_trace` 欄位與前端可折疊「🔍 檢索軌跡」
- **2026-05-07 — Source-to-Wiki ingest**
  - `wiki._source_to_chunks(source, slug)` — skill.md 一章一 chunk（過長章節按段落切，cap `SOURCE_INGEST_CHUNK_BUDGET=12000` chars）；embedding-only 把連續 DB chunks 合併成 ~budget 大小的群組
  - `wiki._format_source_chunk(...)` — 把 slug / name / segment / 建議 citation / 內文組成 `_ingest` 用的 `new_content`
  - `wiki.count_source_chunks(...)` — 不花 token 的 pre-flight，給前端 confirm dialog 用
  - `wiki.ingest_source(wiki_dir, slug, source, cfg)` — 對每個 chunk 跑一輪 Plan + Apply；最後在 log.md 寫一行總計 (`creates / updates / tokens`)
  - `GET /api/wiki/ingest/source/preview?slug=...` → `{slug, name, types, chunk_count}`
  - `POST /api/wiki/ingest/source` body `{slug}` → 完整摘要 (`chunks_total`, `creates`, `updates`, per-chunk breakdown)
  - 前端 source ⋮ 選單加 `📖 灌入 Wiki`：先呼叫 preview 取得 chunk 數，confirm 顯示「預估 N–N×4 次 LLM 呼叫」並建議切便宜 model
- **2026-05-07 — Step 4: Duplicate diff 預覽 + 套用**
  - 新 prompt `repair-duplicate-merge.md` — LLM 挑 primary / secondary，產生合併後內容 + redirect stub
  - `wiki.plan_repair_duplicate(wiki_dir, issue, cfg)` — 純計畫，不寫檔；回傳 `plan_id` (`_REPAIR_PLAN_CACHE`，process-local，5 分鐘 TTL)
  - `wiki.apply_repair_plan(wiki_dir, plan_id)` — 套用前把每頁舊內容寫進 `log.md`（`--- BEFORE <path> ---` 區塊），per-wiki lock 防 race；plan 套用後即從 cache 移除
  - `POST /api/wiki/repair/plan` body `{issue}` (僅 `category=duplicate`) → `{plan_id, primary, secondary, reasoning, actions:[{path, role, before, after}], expires_at, ttl_seconds, tokens_in, tokens_out}`
  - `POST /api/wiki/repair/apply` body `{plan_id}` → `{ok, plan_id, applied}`
  - 前端 lint 結果 duplicate 列加 🛠 LLM 修按鈕（紫色 `.lint-plan-btn`）
  - 新 modal `#repair-modal` 顯示左右兩欄 diff（自手刻 LCS line-diff，紅綠對齊）
  - 三顆按鈕：✅ 套用 / 🔄 重新生成 / ❌ 取消
  - 套用成功後 `refreshWikiAfterFix({category: "duplicate", page})` 把 lint 列從 DOM 拔掉
  - 進階版（✏️ 編輯後套用 / textarea 編輯 proposed content）留給未來
- **2026-05-03 — Step 1: Sources 純文字化**
  - `wiki.migrate_sources_to_plaintext()` + `POST /api/wiki/migrate/sources-plaintext`
  - `ingest-apply-create.md` / `ingest-apply-update.md` prompts 改為要求純文字 Sources
  - 前端 wiki 檢視 modal 加 🧹 按鈕觸發 migration
- **2026-05-04 — Step 3: Contradiction 開新對話討論（精簡版）**
  - `wiki.build_contradiction_seed(wiki_dir, issue)` — 純文字組裝 seed message（無 LLM 呼叫）
  - `POST /api/wiki/repair/discuss` body `{issue}` → `{conversation_id, topic_id, title, seed_message, pages}`
  - 前端 lint 結果 contradiction 列加 💬 與 AI 討論按鈕（青色 `.lint-discuss-btn`）
  - 流程：建立新 conversation（預設主題） → 自動切到 chat 分頁 → 勾選 wiki → 預填 seed_message 進輸入框 → 使用者按送出（走原本 `/chat`，wiki 兩段式檢索負責真正載入兩頁全文）
  - 精簡版 = 不在後端塞 system prompt 也不額外呼叫 LLM；使用者多輪討論完就用既有 📖 存入 Wiki
  - 進階版（結論動作面板）留給未來
- **2026-05-03 — Step 2: Orphan 自動修復**
  - 新 prompt `repair-orphan-pick-partners.md`
  - `wiki.repair_orphan(orphan_path, cfg)` + `POST /api/wiki/repair/orphan`
  - 前端 lint 結果 orphan 列加 🛠 LLM 修按鈕（紫色 `.lint-repair-btn`）
  - 流程：LLM 挑 1-2 partner → 對 orphan 與每個 partner 跑 ingest-apply-update 加交叉引用 → log.md 記 `repair orphan A ↔ [B, C]`
