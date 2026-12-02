# myBookLM

**English** | [繁體中文](README.zh-TW.md)

A local alternative to NotebookLM. The purpose is not to replicate NotebookLM’s functionality, but rather to enable choosing different AI providers for information retrieval and answering questions.

## Features

- **PDF → Skill.md**: Use an LLM to rewrite a PDF as structured chapter knowledge files (slow, high quality, great for deep reading)
- **PDF → Embedding**: Vectorize PDF text directly for similarity-based retrieval at query time (fast, 30–90 seconds, preserves original text)
- **Adaptive / Corrective RAG chat (LangGraph)**: Strictly scoped to sources you check in the left panel. Reads lightweight indexes (`SKILL.md` chapter tables & `wiki/index.md`) first to pick relevant chapters/pages and rewrite embedding queries, evaluates context sufficiency, retries automatically up to the configured round limit, and displays a collapsible **🔍 檢索軌跡** (retrieval trace) per reply. Includes a **`☑ 歷史對話`** toggle in the chat bar to choose whether prior turns are included in retrieval and generation, plus a legacy fallback toggle in Settings.
- **LLM Wiki + HITL & Maintenance Agent (LangGraph)**: An LLM-managed knowledge layer (concept / entity / summary / compare / synthesis pages) sitting on top of raw resources, powered by the portable [llm-wiki skill](backend/skills/llm-wiki/).
  - **HITL Diff Preview (`interrupt()` + SQLite checkpointer)**: Clicking `📖 存入 Wiki` or repairing `duplicate` pages drafts changes in memory and pauses with a side-by-side LCS diff preview, optional human feedback replanning (`🔄 重新生成`), optimistic staleness checks, and automatic `log.md` snapshots (or enable one-click auto-apply for ingest in Settings).
  - **Map-Reduce Smart Lint (`Send` API)**: Prioritizes structurally flagged & recently modified pages, groups remaining pages by type within model-safe budgets, lints batches in parallel, and deduplicates cross-batch findings.
  - **Automated Maintenance Agent (`🤖 自動維護 Agent`)**: Runs structural + Map-Reduce LLM lint, fans out issues in parallel by category (`broken_link` / `orphan` / `duplicate` / `contradiction`), detects cross-issue page overlaps, pauses for human selection in a Maintenance Action Queue, and executes approved fixes safely in serialized order under lock.
- **Save as source**: Save any AI reply as a new mini skill.md source
- **Topics**: Group sources by topic — pick a topic in the sidebar to scope the source list and conversation history; sources can belong to multiple topics
- **Multiple AI providers**: Claude / Gemini / Grok / OpenAI (ChatGPT) / Ollama (local) — switchable at any time
- **Conversation management**: Multiple conversations, clear history, token and cost display per message
- **Job management**: Conversions can be paused, resumed, and deleted (single or bulk-clear all completed log rows); resumes automatically from the last completed chapter after restart

## Tech Stack

- **Backend**:
  - **[FastAPI](https://fastapi.tiangolo.com/)**: Asynchronous Python web framework providing high-performance REST APIs
  - **[Uvicorn](https://www.uvicorn.org/)**: ASGI server for running the FastAPI application
  - **[LangGraph](https://langchain-ai.github.io/langgraph/)** + **`langgraph-checkpoint-sqlite`** / **`aiosqlite`**: Stateful workflow orchestration (`StateGraph`, conditional retry loops, `Send` API Map-Reduce, `interrupt()` / `Command(resume=...)` HITL, and persistent SQLite checkpoints in `data/checkpoints.db`)
  - **[SQLite](https://sqlite.org/)**: Embedded relational database for persistent storage (`data/app.db` for jobs, conversations, chat messages, topics, and vector chunks; `data/checkpoints.db` for LangGraph HITL state)
  - **[HTTPX](https://www.python-httpx.org/)**: Fully async HTTP client for connecting to LLM provider APIs and local Ollama
  - **[pypdf](https://pypdf.readthedocs.io/)**: Pure-Python library for PDF text extraction and document handling
  - **[Pydantic](https://docs.pydantic.dev/)**: Data validation and configuration management
  - **[python-multipart](https://andrew-d.github.io/python-multipart/)**: Streaming multipart parser for handling PDF file uploads
- **Frontend**:
  - **Vanilla JavaScript (ES6+), HTML5, CSS3**: Pure, lightweight single-page interface without heavy frameworks or build tools
  - **[Marked](https://marked.js.org/)**: High-speed Markdown parser and renderer for AI responses and source views
- **AI & RAG Engine**:
  - **[Ollama](https://ollama.com/)**: Local LLM runner and embedding service (`nomic-embed-text`)
  - **Multi-Provider LLM Integration**: Anthropic Claude, Google Gemini, xAI Grok, OpenAI (ChatGPT / compatible APIs), and Ollama
  - **Adaptive Hybrid RAG**: LangGraph planner/retriever/grader loop over `SKILL.md` chapter indexes, rewritten embedding queries, and [LLM Wiki](backend/skills/llm-wiki/) pages (with optional legacy direct-injection mode)
- **DevOps & Testing**:
  - **GitHub Actions**: Automated CI workflow verifying Python compilation, FastAPI smoke testing, and JavaScript syntax
  - **Pytest + `pytest-asyncio`**: Unit tests covering LangGraph Adaptive RAG, HITL checkpoints, Map-Reduce Smart Lint, and Maintenance Agent workflows

## Installation

**Requirements**: Python 3.10+, [Ollama](https://ollama.com) (for local inference and embedding)

```bash
# 1. Install Python dependencies (choose one)

# Option A: Conda (recommended)
conda create --name myBookLm python=3.11 -y
conda activate myBookLm
pip install -r requirements.txt

# Option B: venv
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate   # macOS / Linux
pip install -r requirements.txt

# 2. Pull the embedding model (free, local)
ollama pull nomic-embed-text

# 3. Optional: pull a chat model for fully local use (requires 8 GB+ RAM)
ollama pull qwen2.5:7b
```

## Start

```bash
python app.py
```

Open **http://127.0.0.1:8765** in your browser.

## Continuous Integration

GitHub Actions runs on pull requests and pushes to `main`. The CI job installs Python dependencies, compiles the Python sources, smoke-imports the FastAPI app, and checks the frontend JavaScript syntax.

## Project Structure

```
myBookLM/
├── app.py              # Entry point (uvicorn)
├── backend/
│   ├── app.py          # FastAPI app factory
│   ├── routes.py       # REST API endpoints
│   ├── chat.py         # Chat orchestration (delegates to LangGraph RAG or legacy path)
│   ├── graphs/         # LangGraph workflows
│   │   ├── chat_rag.py         # Adaptive / Corrective RAG (plan → retrieve → evaluate loop)
│   │   ├── checkpointer.py     # AsyncSqliteSaver helper for data/checkpoints.db
│   │   ├── wiki_hitl.py        # HITL Wiki ingest & duplicate merge (interrupt + replan)
│   │   ├── smart_lint.py       # Map-Reduce parallel Smart LLM Lint (Send API)
│   │   └── wiki_maintainer.py  # Supervisor/Router Maintenance Agent (parallel plan → HITL → serialized apply)
│   ├── conversion.py   # PDF → skill.md pipeline (multi-step LLM)
│   ├── embedding.py    # PDF → embedding (Ollama nomic-embed-text)
│   ├── llm.py          # Unified LLM interface (5 providers)
│   ├── sources.py      # Source listing and deletion (clears DB chunks too)
│   ├── topics.py       # Topic CRUD + many-to-many source membership
│   ├── wiki.py         # LLM Wiki core operations, deterministic lint, broken-link/orphan helpers
│   ├── pdf_utils.py    # PDF text extraction (pypdf)
│   ├── config.py       # Config read/write (data/config.json)
│   ├── db.py           # SQLite schema (jobs / conversations / messages / chunks)
│   └── skills/
│       └── llm-wiki/   # Vendored skill: prompts, reference docs, page templates
├── frontend/
│   ├── index.html
│   ├── styles.css
│   └── app.js
├── tests/              # Pytest unit tests for LangGraph workflows
├── raw_data/           # Place PDF files here (excluded from git)
├── resources/          # Generated sources from PDFs (excluded from git)
├── wiki/               # LLM-managed wiki (excluded from git, lazy-init on first ingest)
└── data/               # app.db + checkpoints.db + config.json (excluded from git)
```

## Testing

```bash
pytest -v tests/
```

## Usage

### Adding sources

**PDF → Embedding (recommended for local use, fast)**
1. In Settings, confirm Ollama `Embedding Model` is set to `nomic-embed-text`
2. Go to the Convert tab → select a PDF → click the purple **Embedding** button
3. A 200-page book finishes in about 30–90 seconds

**PDF → Skill.md (recommended with a cloud LLM)**
1. In Settings, switch to Claude or Gemini and enter your API key
2. Go to the Convert tab → select a PDF → click the blue **skill.md** button
3. A book takes 5–15 minutes; cost is roughly $0.30–$2.00 (Gemini is cheaper)
4. ⚠️ Local 3B models usually cannot produce correct JSON output — use 7B+ or a cloud LLM

**Save an AI reply as a source**
- Click **💾 Save as source** below any AI reply and enter a title

### Topics

Sources can be grouped into topics so you can keep separate domains (e.g. 投資 / 哲學 / 工作) from polluting each other.

- The topic dropdown at the top of the sidebar filters both the source list and the conversation list
- Click ⚙ next to "主題" to add / rename / delete topics
- New conversions, embeddings, and "save as source" actions are auto-assigned to the currently selected topic (or the default topic if "全部" is selected)
- Use a source's ⋮ menu → **🏷 主題分類…** to add or remove a single source from any number of topics
- In the topic manager, click **📋 管理來源** on any topic row to batch-assign existing sources to it — there's a search box for filtering when the source list is long, and saving here only changes membership for the selected topic (each source's other topic memberships are preserved)
- "全部" shows everything regardless of topic; the default "預設" topic is created automatically and cannot be deleted

### Chat

1. Go to the Chat tab and check the sources you want to reference
2. Toggle **`☑ 歷史對話`** in the input bar if you want to include or isolate prior conversation history
3. Type your question and press Enter or →
4. Expand **🔍 檢索軌跡** below any AI reply to inspect which chapters, wiki pages, rewritten queries, and sufficiency evaluations ran in each retrieval round

### Settings

Fill in API keys, select models, adjust context limits, configure **智慧檢索路由 (LangGraph)** (`enabled` toggle + `max_retrieval_rounds` 1–5, default `2`), and configure **LLM Wiki** (`auto_apply_ingest` toggle + prompt template) in the Settings tab. Changes take effect immediately after saving.

API keys are stored locally in `data/config.json` and are write-only through the browser API: the settings page can save or replace a key, but `GET /api/config` returns only `has_api_key`, not the key value. Leaving an API-key field blank preserves the existing key. API keys are never persisted in LangGraph's `data/checkpoints.db` (runtime config is injected via `RunnableConfig`).

Cloud providers receive selected source text, wiki pages, conversation history, and the current user message. Use Ollama for fully local processing when source privacy matters.

PDF uploads are accepted only as basename `.pdf` files, must start with a PDF header, and are capped at 200 MB. Extraction rejects encrypted PDFs, PDFs over 1000 pages, and extracted text over 5,000,000 characters.

## Provider recommendations

| Use case | Recommendation |
|----------|----------------|
| PDF → skill.md conversion | Claude claude-opus-4-5 / Gemini Flash |
| Everyday chat (cost-conscious) | Gemini Flash / Grok / OpenAI gpt-4o-mini |
| Fully local (privacy) | Ollama qwen2.5:7b (needs ~4 GB free RAM) |
| OpenAI-compatible services | OpenAI provider with custom `base_url` |
| Embedding (required) | Ollama nomic-embed-text (free, local) |

## RAG strategy

By default, chat uses the **LangGraph Adaptive / Corrective RAG** workflow (`backend/graphs/chat_rag.py`), strictly bounded to the sources checked by the user (toggleable in Settings → 智慧檢索路由):

| Source type | Adaptive RAG (default, LangGraph) | Legacy mode (`rag.enabled = false`) |
|-------------|-----------------------------------|-------------------------------------|
| skill.md | Reads `SKILL.md` index first and loads only the 1–3 relevant `chapters/*.md`; if the grader flags missing info, retries with different chapters | Full text of `SKILL.md` + all chapters injected up to char limit |
| Embedding only | Planner rewrites self-contained queries (resolving pronouns / matching source language) → retrieves top-8 chunks; retries with refined queries if insufficient | Raw user query embedded → top-8 chunks injected |
| Both (`skill.md` + embedding) | Round 1 picks `SKILL.md` chapters only (clean structure); Round 2+ unlocks rewritten embedding queries for fine-grained quotes/details | `skill.md` full-text injection takes priority |
| LLM Wiki (when checked) | Large wikis pick pages via `index.md` inside the unified planner; small wikis (< 8,000 chars) dump all pages directly and skip redundant grading | Two-pass retrieval (`pick_pages` → system prompt block) |
| No sources selected | Skips planner and grader completely (single LLM call) | Direct LLM call |

## LLM Wiki

The wiki layer is an LLM-managed, concept-organized rewrite of your raw resources, modeled after [Karpathy's LLM Wiki sketch](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f). It lives in `wiki/` and is created on first `📖 存入 Wiki` click.

**Layout** (auto-created from `backend/skills/llm-wiki/templates/`):

```
wiki/
├── SKILL.md     # the wiki's own maintenance manual (schema + workflows)
├── index.md     # auto-regenerated catalog of all pages
├── log.md       # append-only operation log
├── concept/     # concept pages
├── entity/      # named entities
├── summary/     # one page per ingested raw source (slug = source slug)
├── compare/     # comparison pages
└── synthesis/   # narrative cross-cutting summaries
```

**Wiki API** (all under `/api`):

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/wiki/info` | Page count, by-type breakdown, last-updated, schema_version |
| GET | `/wiki/pages` | List all pages with title and description |
| GET | `/wiki/page?path=...` | Read one page (path must be `<type>/<slug>.md`) |
| GET | `/wiki/index` | Raw `index.md` content |
| GET | `/wiki/log` | Raw `log.md` content |
| POST | `/wiki/init` | Manually scaffold the wiki (otherwise auto-init on first ingest) |
| POST | `/wiki/ingest/qa` | `{question, answer}` → LangGraph HITL ingest: pauses with `status="pending_review"` + diff preview (`thread_id`) for approval/feedback replanning, or applies immediately when `wiki.auto_apply_ingest=true` |
| GET | `/wiki/ingest/source/preview?slug=...` | Pre-flight count of how many chunks an existing source would produce. No LLM cost |
| POST | `/wiki/ingest/source` | `{slug}` → chunked ingest of an existing skill.md or embedding source's full content. One Plan+Apply pass per chunk |
| POST | `/wiki/lint` | Cheap structural lint (broken links, orphans, missing sections, empty pages) — no LLM cost |
| POST | `/wiki/lint/llm` | Map-Reduce parallel Smart LLM lint (`Send` API): prioritizes flagged/recent pages, batches within model-safe budgets, and deduplicates semantic issues across batches — costs tokens |
| POST | `/wiki/fix-broken-link` | `{from_path, to_path}` → unlinks every broken `[text](to)` in the page, keeping the visible text |
| POST | `/wiki/migrate/sources-plaintext` | One-shot: flatten every page's `## Sources` markdown links to plain text (idempotent) |
| POST | `/wiki/repair/orphan` | `{page}` → LLM picks partners and adds bidirectional cross-references — costs tokens |
| POST | `/wiki/repair/discuss` | `{issue}` → create a fresh conversation seeded for human-in-the-loop discussion of a lint issue (typically `contradiction`); returns `{conversation_id, seed_message, ...}`. No LLM call here |
| POST | `/wiki/repair/plan` | `{issue}` (duplicate only) → starts a LangGraph HITL `duplicate_merge` thread persisted in `data/checkpoints.db`; returns diff preview without touching disk — costs tokens |
| POST | `/wiki/repair/apply` | `{plan_id}` → approves and applies a paused repair thread (delegates to `/wiki/hitl/resume`) |
| POST | `/wiki/hitl/resume` | `{thread_id, decision: "approve"|"replan"|"cancel", feedback}` → resumes a paused HITL ingest or duplicate-merge thread (with optimistic staleness check, `log.md` snapshots, and broken-link scan on apply) |
| POST | `/wiki/maintain/start` | `{include_llm_lint}` → runs the Wiki Maintenance Supervisor Agent (diagnostics → parallel category routing → conflict detection) and pauses at `interrupt()` with a selectable Action Queue |
| POST | `/wiki/maintain/resume` | `{thread_id, decision: "apply"|"cancel", selected_ids}` → executes selected maintenance proposals sequentially under lock (`duplicate` → `broken_link` → `orphan` → `contradiction` conversations) |

**Cost note**: Each `📖 存入 Wiki` typically runs 1 Plan call + 2–4 Apply calls (one per page). Use a cheaper model in Settings if budget-sensitive — the Plan/Apply prompts are language-neutral and work with all five providers.

**Reusing the skill**: `backend/skills/llm-wiki/` is a vendored copy of `~/.claude/skills/llm-wiki/`. It contains `SKILL.md`, reference docs, prompt templates, and starter file templates — language-neutral, so any project can vendor it and write its own runtime against the same prompts.

## Known limitations

- PDF → skill.md requires a 7B+ LLM; 3B models typically fail to produce valid JSON output
- Ollama 7B models need ~3.1 GiB of RAM (system needs 4 GiB+ available)
- Embedding search uses pure-Python cosine similarity; expect 200–500 ms per query with multiple sources (acceptable for a local app)
