# myBookLM — Claude Code Development Guide

> **Maintenance rule**: this file is loaded into context every Claude Code
> session, so keep it lean. Only put information that is needed for **most**
> tasks here (architecture overview, key gotchas that prevent bugs, sentinel
> constants). Subsystem-specific reference material — full API tables, DB
> schema, frontend conventions, planned features — lives in:
> - `docs/reference.md` — DB schema, API tables, detailed frontend notes
> - `docs/future-features.md` — designed-but-not-yet-implemented work
> 
> When adding new docs, ask: "would Claude need this on EVERY task?" If no,
> put it in `docs/`.

## Architecture

**Backend**: FastAPI + uvicorn + LangGraph (`backend/graphs/`). Single `app.py` entry point; all logic lives in `backend/` modules.  
**Frontend**: Vanilla HTML/CSS/JS, no build tool. Static files served from `/static`.  
**Database**: SQLite (`data/app.db` for app state; `data/checkpoints.db` for LangGraph `AsyncSqliteSaver`). Schema in `backend/db.py`.  
**Config**: `data/config.json`. Read/write in `backend/config.py` (deep-merge on load).

## Running

```bash
python app.py   # http://127.0.0.1:8765
```

Uvicorn runs with `reload=True`. On startup, any `status='running'` job is reset to `'paused'`.

## Directory layers

- **`raw_data/`** — raw PDFs (immutable input)
- **`resources/`** — LLM-converted sources (renamed from `skills/`). Variable is `resources_dir` everywhere; app state: `app.state.resources_dir`.
- **`wiki/`** — LLM-managed knowledge layer at project root. Not in `list_sources()`. Own routes at `/api/wiki/*`. Lazy-init from templates on first ingest.

`backend/skills/llm-wiki/` is the vendored skill powering the wiki layer — separate concept from the `skills/` → `resources/` rename, stays under `backend/skills/`.

## Source types

| Type | Storage | Detected by |
|------|---------|-------------|
| skill.md | `resources/{slug}/SKILL.md` + `resources/{slug}/chapters/*.md` | File exists |
| embedding | `data/app.db` chunks table + `resources/{slug}/META.json` | DB chunks exist |
| Both | Both of the above | skill.md full-text injection takes priority in RAG |

## Key modules

**`backend/llm.py`** — `chat()` unified interface. Always use `or` for config fallbacks (`cfg.get("key") or "default"`), not `.get("key", "default")` — empty string won't trigger the default but will break the URL.

**`backend/embedding.py`** — `chunk_text()` (CHUNK_SIZE=800, OVERLAP=100) → Ollama `/api/embed` with `/api/embeddings` fallback → cosine similarity. `has_embedding(slug)` checks DB. `_running_tasks` dict (same pattern as `conversion.py`).

**`backend/chat.py`** — delegates to `backend/graphs/chat_rag.py` when `cfg["rag"]["enabled"]` is true (default), or falls back to legacy direct injection (`build_source_context` + wiki two-pass). Respects `use_history` (isolating prior messages when false) and persists `retrieval_trace` JSON into `messages`. Ollama config always read for embedding even when another chat provider is active. Sentinel `__wiki__` in slugs list triggers wiki retrieval.

**`backend/graphs/`** — LangGraph workflows reusing `backend/llm.py` directly (all use `active_provider`). **CRITICAL**: never put `cfg` (API keys) inside persisted graph State — pass `cfg` and semaphores via runtime `RunnableConfig["configurable"]`.
- `checkpointer.py` — `open_checkpointer(db_path)` wrapping `AsyncSqliteSaver` (`app.state.checkpoints_path` = `data/checkpoints.db`).
- `chat_rag.py` — Adaptive/Corrective RAG (`inspect_and_plan` → `execute_retrieval` → `evaluate_context` retry loop → `generate_answer`). Strictly whitelisted to `selected_slugs`; hybrid sources use chapters only on round 1 and unlock embedding on round 2+.
- `wiki_hitl.py` — HITL `interrupt()` + `Command(resume=...)` for `ingest_qa` and `duplicate_merge` (feedback replanning with previous-draft summary, optimistic staleness check, `log.md` snapshots, broken-link scan, `expected_wiki_dir` isolation).
- `smart_lint.py` — Map-Reduce Smart LLM Lint (`Send` API over priority-ordered whole-page batches → order-independent pair dedup); powers `POST /api/wiki/lint/llm`.
- `wiki_maintainer.py` — Maintenance Supervisor Agent (`run_diagnostics` → parallel read-only `Send` workers by category → conflict annotation → `interrupt()` selection → serialized apply under per-wiki lock).

**`backend/wiki.py`** — `ingest_qa()` runs Plan → N × Apply → `regenerate_index()` → `append_log()`. Per-wiki `asyncio.Lock`. `pick_pages()` skipped when total wiki content < 8000 chars (dumps all pages). Paths validated via `_safe_rel_path()` (`<type>/<slug>.md`, no `..`). `find_broken_links()` scans every page after ingest and on every `/wiki/info` call; surfaces count + sample list to frontend, also writes `⚠ broken links: N` to log.md. `deterministic_lint()` runs cheap structural checks (broken_link / orphan / empty_page / missing_h1 / missing_header_blockquote / missing_sources_section); `llm_lint()` dumps pages (capped at `LINT_PAGES_DUMP_BUDGET=50000` chars) into the `lint.md` prompt and returns semantic findings (duplicate/contradiction/stale_claim/misclassified). `unlink_broken(from, to)` rewrites a single page in place, replacing every `[text](href)` whose href resolves to `to` with bare `text`; idempotent (returns `removed=0` when nothing matches). Used by the per-issue 🔧 button and the bulk-fix flow. `migrate_sources_to_plaintext()` flattens markdown links inside every page's `## Sources` section to plain text — Sources should reference raw resources by stable slug + chapter (e.g. `jed-mckenna-notebook §06 "Blues for Buddha"`), never as `[label](path.md)`. The `ingest-apply-create.md` / `ingest-apply-update.md` prompts also enforce this rule when writing new pages. `repair_orphan(orphan_path, cfg)` runs the `repair-orphan-pick-partners` prompt to pick 1-2 partner pages, then runs `ingest-apply-update` on the orphan + each partner to add bidirectional cross-references; per-wiki lock prevents racing with ingest. `build_contradiction_seed(wiki_dir, issue)` composes a framing user message for the discuss-contradiction flow (no LLM call) — `POST /wiki/repair/discuss` creates a fresh conversation seeded with this text; the frontend pre-fills the chat input and the user finishes the discussion manually, then 📖 存入 Wiki via the regular ingest path. `plan_repair_duplicate(wiki_dir, issue, cfg)` runs the `repair-duplicate-merge` prompt to pick primary/secondary and produce both new bodies, returning a `plan_id` cached in `_REPAIR_PLAN_CACHE` (process-local, 5-min TTL); does NOT touch files. `apply_repair_plan(wiki_dir, plan_id)` looks up the plan, snapshots every target's old content into `log.md` between `--- BEFORE <path> ---` markers, then writes new content under the per-wiki lock and consumes the plan. Frontend renders plan actions as side-by-side LCS line diffs in a dedicated repair modal; ✅ 套用 / 🔄 重新生成 / ❌ 取消. `ingest_source(wiki_dir, slug, source, cfg)` runs a chunked ingest of an existing skill.md or embedding source: `_source_to_chunks()` produces one chunk per chapter (skill.md) or grouped DB chunks (embedding-only) up to `SOURCE_INGEST_CHUNK_BUDGET=12000` chars each, then each chunk goes through one Plan+Apply pass. `count_source_chunks()` is a no-LLM pre-flight for the frontend confirm dialog (`GET /wiki/ingest/source/preview?slug=...`); the actual run is `POST /wiki/ingest/source {slug}`. Cost scales linearly with chunk count.

**`backend/conversion.py`** — `slugify()` defined here (reuse it). Chapter files are the resume checkpoint — existing files are skipped.

**`backend/sources.py`** — validates source slugs as single safe path segments before filesystem access. `unique_source_slug()` avoids mixing new conversion/embedding output with existing source files or chunks. `delete_source(resources_dir, slug, kind=None)`: `kind=None/"all"` = full delete; `kind="embedding"` = chunks only; `kind="skill"` = files only. Route: `DELETE /api/sources/{slug}?type=embedding|skill|all`. `list_sources()` never returns the wiki. `link_source_pdf()` is idempotent.

**`backend/topics.py`** — `default_topic_id()` returns lowest-id topic. `add_source_to_topic()` is idempotent (`INSERT OR IGNORE`).

## Frontend — key sentinels

- `WIKI_SLUG = "__wiki__"` — mirrors `wiki.WIKI_SLUG_SENTINEL`; peeled out before `build_source_context`.
- `state.selected` (`Set<string>`) — includes `WIKI_SLUG` when wiki checkbox checked. `syncSelectAll()` counts wiki in total when `wikiInfo.exists`.
- `state.topicId` (0 = "全部") — persisted in `localStorage`. Switching topic clears `state.selected` and `state.convId`.
- `data-p` / `data-f` — provider settings binding. `data-r` — RAG settings binding (`enabled`, `max_retrieval_rounds`). `data-w` — wiki settings binding (`auto_apply_ingest`, templates).
- `#use-history-toggle` — chat input checkbox persisted in `localStorage` (`useHistory`), sent as `use_history` in `POST /api/chat`.

## Important notes

- `.gitignore` excludes `data/`, `raw_data/*` (except `.gitkeep`), `resources/`, `wiki/`, `.venv/`
- `raw_data/` keeps a `.gitkeep`
- `GET /api/config` returns sanitized provider settings only; API keys are write-only from the frontend, and blank key fields preserve existing keys.
- PDF uploads must be basename `.pdf` files with a PDF header and are capped at 200 MB; extraction rejects encrypted PDFs, PDFs over 1000 pages, and extracted text over 5,000,000 characters.
- Cloud chat providers receive selected source/wiki/conversation text. Use Ollama for fully local processing when source privacy matters.
- skill.md conversion requires a 7B+ LLM — 3B models reliably fail JSON planning
- Wiki ingest = 1 Plan + N Apply LLM calls per click. Use a cheaper provider if budget-sensitive.
- Vendored skill `backend/skills/llm-wiki/` is a copy of `~/.claude/skills/llm-wiki/`. `schema_version` in frontmatter signals drift.
- Deleting an embedding job removes DB chunks; only removes the directory if no `SKILL.md` present.
- PDF text extraction (`pdf_utils.py`) returns empty for scanned/image PDFs — no OCR fallback. Embedding those produces garbage chunks.
