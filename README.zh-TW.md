# myBookLM

[English](README.md) | **繁體中文**

一個本機端的 NotebookLM 替代方案。本專案的目的不是完全複製 NotebookLM 的功能，而是讓使用者能自由選擇不同的 AI 提供者（Provider）來進行資料檢索與問答。

## 功能特色

- **PDF → Skill.md**：使用 LLM 將 PDF 改寫為結構化的章節知識檔案（速度較慢、品質高，適合深度閱讀）
- **PDF → Embedding**：直接將 PDF 文字向量化，於提問時進行相似度檢索（快速，約 30–90 秒，完整保留原文）
- **自適應／修正型 RAG 對話（LangGraph）**：嚴格限制在左側面板勾選的來源範圍內檢索。會先讀取輕量索引（`SKILL.md` 章節表與 `wiki/index.md`）挑選相關章節/頁面並改寫向量查詢詞，評估檢索內容是否足夠，不足時在設定的次數上限內自動重試，並在每則回覆下方提供可折疊的 **🔍 檢索軌跡**。輸入列提供 **`☑ 歷史對話`** 開關決定是否將先前對話納入檢索與生成，設定頁也可切換回舊版直接注入模式。
- **LLM Wiki + HITL 與自動維護 Agent（LangGraph）**：建立在原始資源之上的 LLM 管理知識層（concept / entity / summary / compare / synthesis 頁面），由可移植的 [llm-wiki skill](backend/skills/llm-wiki/) 驅動。
  - **HITL Diff 預覽（`interrupt()` + SQLite Checkpointer）**：點擊 `📖 存入 Wiki` 或修復 `duplicate` 重複頁面時，會先在記憶體中草擬變更並暫停，顯示並排 LCS Diff 預覽、支援填寫人工意見重新規劃（`🔄 重新生成`）、樂觀併發過期檢查與自動寫入 `log.md` 舊版快照（亦可在設定頁開啟一鍵自動套用）。
  - **Map-Reduce 智慧檢查（`Send` API）**：優先採樣結構檢查標記的問題頁與最近修改頁，其餘頁面依類型分組並依據模型上下文預算整頁分批，平行執行語義檢查並跨批去重。
  - **自動維護 Agent（`🤖 自動維護 Agent`）**：執行結構檢查與 Map-Reduce LLM 檢查，依問題類別（`broken_link` / `orphan` / `duplicate` / `contradiction`）平行分流規劃，偵測跨問題共用頁衝突，暫停並呈現「維護任務總表」供使用者勾選，最後在鎖內依安全順序循序套用修復。
- **存為來源**：可將任一 AI 回覆儲存為新的迷你 `skill.md` 來源
- **主題分類（Topics）**：依主題分組管理來源 — 在側邊欄選擇主題即可篩選對應的來源清單與對話紀錄；單一來源可屬於多個主題
- **多 AI 提供者**：支援 Claude / Gemini / Grok / OpenAI (ChatGPT) / Ollama（本機）— 隨時切換
- **對話管理**：支援多組對話、清空歷史訊息、顯示每則訊息的 Token 數與費用估算
- **任務管理**：轉換任務支援暫停、恢復與刪除（單筆刪除或一鍵清除已完成紀錄）；重啟後自動從最後完成的章節接續

## 技術棧

- **後端**：
  - **[FastAPI](https://fastapi.tiangolo.com/)**：高效能非同步 Python Web 框架，提供 REST API
  - **[Uvicorn](https://www.uvicorn.org/)**：執行 FastAPI 應用的 ASGI 伺服器
  - **[LangGraph](https://langchain-ai.github.io/langgraph/)** + **`langgraph-checkpoint-sqlite`** / **`aiosqlite`**：狀態化工作流編排（`StateGraph`、條件重試迴圈、`Send` API Map-Reduce、`interrupt()` / `Command(resume=...)` HITL 人機協作，以及持久化於 `data/checkpoints.db` 的 SQLite Checkpoints）
  - **[SQLite](https://sqlite.org/)**：內嵌式關聯資料庫（`data/app.db` 儲存任務、對話、訊息、主題與向量片段；`data/checkpoints.db` 儲存 LangGraph HITL 狀態）
  - **[HTTPX](https://www.python-httpx.org/)**：全非同步 HTTP 用戶端，連接各家 LLM API 與本機 Ollama
  - **[pypdf](https://pypdf.readthedocs.io/)**：純 Python PDF 文字擷取與文件處理函式庫
  - **[Pydantic](https://docs.pydantic.dev/)**：資料驗證與設定管理
  - **[python-multipart](https://andrew-d.github.io/python-multipart/)**：處理 PDF 檔案上傳的串流 multipart 解析器
- **前端**：
  - **Vanilla JavaScript (ES6+)、HTML5、CSS3**：輕量純淨的單頁式介面，無需繁重前端框架或打包工具
  - **[Marked](https://marked.js.org/)**：高速 Markdown 解析與渲染器，用於呈現 AI 回覆與來源內容
- **AI 與 RAG 引擎**：
  - **[Ollama](https://ollama.com/)**：本機 LLM 執行與向量嵌入服務（`nomic-embed-text`）
  - **多提供者 LLM 整合**：Anthropic Claude、Google Gemini、xAI Grok、OpenAI（ChatGPT / 相容 API）與 Ollama
  - **自適應混合 RAG**：以 LangGraph 協調 Planner / Retriever / Grader 迴圈，涵蓋 `SKILL.md` 章節索引、改寫後的向量查詢與 [LLM Wiki](backend/skills/llm-wiki/) 頁面（亦可選用舊版直接注入模式）
- **DevOps 與測試**：
  - **GitHub Actions**：自動化 CI 工作流，驗證 Python 編譯、FastAPI 啟動測試與前端 JavaScript 語法檢查
  - **Pytest + `pytest-asyncio`**：涵蓋 LangGraph Adaptive RAG、HITL Checkpoints、Map-Reduce Smart Lint 與 Maintenance Agent 的單元測試

## 安裝步驟

**環境需求**：Python 3.10+、[Ollama](https://ollama.com)（用於本機推論與向量嵌入）

```bash
# 1. 安裝 Python 相依套件（擇一）

# 選項 A：Conda（推薦）
conda create --name myBookLm python=3.11 -y
conda activate myBookLm
pip install -r requirements.txt

# 選項 B：venv
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate   # macOS / Linux
pip install -r requirements.txt

# 2. 拉取向量嵌入模型（免費、本機執行）
ollama pull nomic-embed-text

# 3. 選填：若要完全本機運行，可拉取對話模型（需 8 GB 以上記憶體）
ollama pull qwen2.5:7b
```

## 啟動方式

```bash
python app.py
```

在瀏覽器開啟 **http://127.0.0.1:8765**。

## 持續整合（CI）

GitHub Actions 會在 Pull Request 與推送至 `main` 時自動執行，流程包含安裝 Python 相依套件、編譯 Python 原始碼、進行 FastAPI 冒煙測試，以及檢查前端 JavaScript 語法。

## 專案結構

```
myBookLM/
├── app.py              # 程式進入點 (uvicorn)
├── backend/
│   ├── app.py          # FastAPI 應用工廠
│   ├── routes.py       # REST API 端點
│   ├── chat.py         # 對話協調層（派發至 LangGraph RAG 或舊版路徑）
│   ├── graphs/         # LangGraph 工作流模組
│   │   ├── chat_rag.py         # 自適應／修正型 RAG（規劃 → 檢索 → 評分重試迴圈）
│   │   ├── checkpointer.py     # data/checkpoints.db 的 AsyncSqliteSaver 封裝
│   │   ├── wiki_hitl.py        # HITL Wiki 存入與重複合併（interrupt + 回饋重規劃）
│   │   ├── smart_lint.py       # Map-Reduce 平行化 Smart LLM Lint（Send API）
│   │   └── wiki_maintainer.py  # Supervisor/Router 維護 Agent（平行規劃 → HITL → 鎖內循序套用）
│   ├── conversion.py   # PDF → skill.md 轉換管線（多步驟 LLM）
│   ├── embedding.py    # PDF → embedding（Ollama nomic-embed-text）
│   ├── llm.py          # 統一 LLM 介面（支援 5 種提供者）
│   ├── sources.py      # 來源列表與刪除（同步清除資料庫向量片段）
│   ├── topics.py       # 主題 CRUD 與多對多來源關聯
│   ├── wiki.py         # LLM Wiki 核心操作、結構檢查、斷鏈/孤兒頁輔助函式
│   ├── pdf_utils.py    # PDF 文字擷取（pypdf）
│   ├── config.py       # 設定讀寫（data/config.json）
│   ├── db.py           # SQLite 資料表結構（jobs / conversations / messages / chunks）
│   └── skills/
│       └── llm-wiki/   # 內建 skill：提示詞、參考文件與頁面範本
├── frontend/
│   ├── index.html
│   ├── styles.css
│   └── app.js
├── tests/              # LangGraph 工作流 Pytest 單元測試
├── raw_data/           # 放置原始 PDF 檔案（不納入 git）
├── resources/          # 由 PDF 產生的來源檔案（不納入 git）
├── wiki/               # LLM 管理的知識庫（不納入 git，首次存入時自動初始化）
└── data/               # app.db + checkpoints.db + config.json（不納入 git）
```

## 測試

```bash
pytest -v tests/
```

## 使用指南

### 新增來源

**PDF → Embedding（本機推薦，速度快）**
1. 在「設定」確認 Ollama 的 `Embedding Model` 設為 `nomic-embed-text`
2. 切換至「轉換」分頁 → 選擇 PDF → 點擊紫色 **Embedding** 按鈕
3. 一本約 200 頁的書約需 30–90 秒即可完成

**PDF → Skill.md（雲端 LLM 推薦）**
1. 在「設定」切換至 Claude 或 Gemini 並填入 API Key
2. 切換至「轉換」分頁 → 選擇 PDF → 點擊藍色 **skill.md** 按鈕
3. 整本書約需 5–15 分鐘，花費約 $0.30–$2.00（Gemini 較便宜）
4. ⚠️ 本機 3B 模型通常無法穩定輸出合法 JSON，請使用 7B 以上模型或雲端 LLM

**將 AI 回覆存為來源**
- 點擊任一 AI 回覆下方的 **💾 存為來源** 並輸入標題即可

### 主題分類（Topics）

透過主題將來源分組，避免不同領域（如投資 / 哲學 / 工作）的內容互相干擾：

- 左側欄頂端的主題下拉選單會同時篩選來源清單與對話清單
- 點擊「主題」旁的 ⚙ 可新增 / 重新命名 / 刪除主題
- 新的轉換、Embedding 與「存為來源」動作會自動歸類至目前選中的主題（若選「全部」則歸入預設主題）
- 使用來源項目的 ⋮ 選單 → **🏷 主題分類…** 可將單一來源加入或移出多個主題
- 在主題管理視窗中點擊任一主題列的 **📋 管理來源**，可批次指派現有來源（支援搜尋過濾，且僅異動該主題的成員，不影響該來源在其他主題的歸屬）
- 「全部」顯示所有內容；系統會自動建立「預設」主題且不可刪除

### 對話

1. 在「對話」分頁勾選想要參考的來源
2. 在輸入列可切換 **`☑ 歷史對話`** 決定是否納入先前對話紀錄
3. 輸入問題並按 Enter 或 → 送出
4. 展開任一 AI 回覆下方的 **🔍 檢索軌跡**，可檢視每輪檢索挑選的章節、Wiki 頁面、改寫後的查詢詞與充分性評分

### 設定

在「設定」分頁可填寫 API Key、選擇模型、調整 Context 上限、設定 **智慧檢索路由 (LangGraph)**（`enabled` 開關與 `max_retrieval_rounds` 1–5，預設 `2`），以及設定 **LLM Wiki**（`auto_apply_ingest` 開關與 Prompt 模板）。儲存後立即生效。

API Key 儲存在本機 `data/config.json`，透過瀏覽器 API 採只寫（write-only）機制：設定頁可儲存或替換金鑰，但 `GET /api/config` 只回傳 `has_api_key` 而不會回傳實際金鑰，留白則保留既有金鑰。API Key 也絕對不會寫入 LangGraph 的 `data/checkpoints.db`（執行期設定皆透過 `RunnableConfig` 注入）。

雲端提供者會收到已勾選的來源內文、Wiki 頁面、對話歷史與當前使用者訊息。若重視資料隱私，請使用 Ollama 進行全本機處理。

PDF 上傳僅接受純檔名 `.pdf`、須具備 PDF 標頭且上限為 200 MB；文字擷取會拒絕加密 PDF、超過 1000 頁或擷取文字超過 5,000,000 字元的檔案。

## 模型選擇建議

| 使用情境 | 推薦選項 |
|----------|----------|
| PDF → skill.md 轉換 | Claude claude-opus-4-5 / Gemini Flash |
| 日常對話（預算考量） | Gemini Flash / Grok / OpenAI gpt-4o-mini |
| 全本機運行（隱私優先） | Ollama qwen2.5:7b（需約 4 GB 可用記憶體） |
| OpenAI 相容服務 | 選用 OpenAI 提供者並自訂 `base_url` |
| Embedding（必備） | Ollama nomic-embed-text（免費、本機執行） |

## RAG 檢索策略

對話預設使用 **LangGraph 自適應／修正型 RAG** 工作流（`backend/graphs/chat_rag.py`），嚴格限定在使用者勾選的來源範圍內（可在「設定 → 智慧檢索路由」切換）：

| 來源類型 | 自適應 RAG（預設，LangGraph） | 舊版模式（`rag.enabled = false`） |
|----------|-------------------------------|-----------------------------------|
| skill.md | 先讀取 `SKILL.md` 目錄並只載入相關的 1–3 個 `chapters/*.md`；若評分判定資訊不足則自動換章重試 | 將 `SKILL.md` 與所有章節全文依序注入至字元上限 |
| 僅 Embedding | Planner 改寫為獨立完整的查詢詞（消解代名詞、對齊原文語言）→ 檢索 Top-8 片段；若不足則換詞重試 | 直接以使用者原話算向量 → 注入 Top-8 片段 |
| 兩者皆有（`skill.md` + embedding） | 第 1 輪僅從 `SKILL.md` 挑選章節（結構乾淨）；第 2 輪起解鎖改寫後的向量檢索以補強細節／原文引述 | 優先採用 `skill.md` 全文注入 |
| LLM Wiki（有勾選時） | 大型 Wiki 由統一 Planner 透過 `index.md` 挑選頁面；小型 Wiki（< 8,000 字元）直接載入全部頁面並跳過多餘評分 | 兩段式檢索（`pick_pages` → 注入系統提示區塊） |
| 未勾選任何來源 | 完全跳過 Planner 與 Grader（單次 LLM 呼叫） | 直接呼叫 LLM |

## LLM Wiki

Wiki 層是由 LLM 管理的知識庫，參考 [Karpathy's LLM Wiki sketch](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) 設計，依概念組織原始資源的內容。檔案位於 `wiki/`，首次點擊 `📖 存入 Wiki` 時會自動建立。

**目錄結構**（由 `backend/skills/llm-wiki/templates/` 自動初始化）：

```
wiki/
├── SKILL.md     # Wiki 本身的維護手冊（Schema 與工作流）
├── index.md     # 每次更新自動重建的頁面目錄
├── log.md       # 僅追加（append-only）的操作日誌
├── concept/     # 概念頁
├── entity/      # 實體頁
├── summary/     # 原始來源摘要頁（slug 對應來源 slug）
├── compare/     # 比較頁
└── synthesis/   # 跨主題綜合敘事頁
```

**Wiki API**（皆位於 `/api` 下）：

| Method | Path | 用途 |
|--------|------|------|
| GET | `/wiki/info` | 頁數、各類型統計、最後更新時間、schema_version |
| GET | `/wiki/pages` | 列出所有頁面（含標題與描述） |
| GET | `/wiki/page?path=...` | 讀取單一頁面（路徑須為 `<type>/<slug>.md`） |
| GET | `/wiki/index` | 原始 `index.md` 內容 |
| GET | `/wiki/log` | 原始 `log.md` 內容 |
| POST | `/wiki/init` | 手動初始化 Wiki（否則於首次存入時自動建立） |
| POST | `/wiki/ingest/qa` | `{question, answer}` → LangGraph HITL 存入：暫停並回傳 `status="pending_review"` 與 Diff 預覽（`thread_id`）供確認或帶意見重規劃；若 `wiki.auto_apply_ingest=true` 則直接套用 |
| GET | `/wiki/ingest/source/preview?slug=...` | 預先計算既有來源會切出幾個 chunk（不花費 LLM） |
| POST | `/wiki/ingest/source` | `{slug}` → 分塊將既有 `skill.md` 或 `embedding` 來源全文灌入 Wiki（每個 chunk 執行一次 Plan+Apply） |
| POST | `/wiki/lint` | 輕量結構檢查（斷鏈、孤兒頁、缺欄位、空頁面）— 不花費 LLM |
| POST | `/wiki/lint/llm` | Map-Reduce 平行化 Smart LLM Lint（`Send` API）：優先採樣問題頁與近期修改頁、依模型預算分批，跨批去重語義問題 — 消耗 Token |
| POST | `/wiki/fix-broken-link` | `{from_path, to_path}` → 移除頁面中指向 `to_path` 的損壞連結，保留可見文字 |
| POST | `/wiki/migrate/sources-plaintext` | 一次性遷移：將所有頁面的 `## Sources` Markdown 連結轉為純文字（具冪等性） |
| POST | `/wiki/repair/orphan` | `{page}` → LLM 挑選關聯頁並建立雙向交叉引用 — 消耗 Token |
| POST | `/wiki/repair/discuss` | `{issue}` → 建立新對話並預填討論種子（常用於 `contradiction`），不呼叫 LLM |
| POST | `/wiki/repair/plan` | `{issue}`（僅限 `duplicate`）→ 啟動持久化於 `data/checkpoints.db` 的 LangGraph HITL `duplicate_merge` 執行緒；回傳 Diff 預覽且不寫入磁碟 — 消耗 Token |
| POST | `/wiki/repair/apply` | `{plan_id}` → 核准並套用暫停中的修復執行緒（轉交 `/wiki/hitl/resume`） |
| POST | `/wiki/hitl/resume` | `{thread_id, decision: "approve"|"replan"|"cancel", feedback}` → 恢復暫停的 HITL 存入或重複合併執行緒（套用時含樂觀過期檢查、`log.md` 快照與斷鏈掃描） |
| POST | `/wiki/maintain/start` | `{include_llm_lint}` → 啟動 Wiki 維護 Supervisor Agent（診斷 → 依類別平行分流 → 衝突偵測），並於 `interrupt()` 暫停回傳可勾選的維護任務總表 |
| POST | `/wiki/maintain/resume` | `{thread_id, decision: "apply"|"cancel", selected_ids}` → 在鎖內依安全順序執行勾選的維護提案（`duplicate` → `broken_link` → `orphan` → 建立 `contradiction` 討論串） |

**費用說明**：每次點擊 `📖 存入 Wiki` 通常會執行 1 次 Plan 呼叫 + 2–4 次 Apply 呼叫（每頁一次）。若對費用敏感，可在「設定」切換較便宜的模型 — Plan/Apply 提示詞為跨語言設計，五種提供者皆可運作。

**重用 Skill**：`backend/skills/llm-wiki/` 來自 `~/.claude/skills/llm-wiki/`，包含 `SKILL.md`、參考文件、Prompt 模板與起始檔案範本，任何專案皆可複製並撰寫自己的執行期呼叫相同 Prompt。

## 已知限制

- PDF → skill.md 需要 7B 以上等級的 LLM；3B 模型通常無法產生合法的 JSON 輸出
- Ollama 7B 模型約需 3.1 GiB 記憶體（系統需保留 4 GiB 以上可用空間）
- Embedding 搜尋採用純 Python 餘弦相似度計算；多來源時每次查詢約需 200–500 毫秒（對本機應用而言尚可接受）
