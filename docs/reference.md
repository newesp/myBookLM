# myBookLM — Reference

Detailed tables and notes consulted only when working on specific subsystems.
See `CLAUDE.md` for the core architecture and gotchas.

---

## Database schema

```sql
jobs: id, pdf_path, book_title, skill_slug, skill_dir,
      status, job_type('skill'|'embedding'),
      current_step, total_chapters, completed_chapters, chapters_json,
      tokens_in, tokens_out, cost, error, provider, model,
      topic_id  -- which topic the produced source should be assigned to

conversations: id, title, created_at, updated_at, topic_id

messages: id, conversation_id, role, content,
          tokens_in, tokens_out, cost, sources_used, retrieval_trace, created_at
          -- `retrieval_trace` is nullable JSON array of per-round LangGraph RAG traces.

chunks: id, source_slug, chunk_idx, text, embedding BLOB
        INDEX idx_chunks_slug ON chunks(source_slug)
        UNIQUE INDEX idx_chunks_slug_idx ON chunks(source_slug, chunk_idx)

topics: id, name, created_at
        -- A "default" row is seeded by init_db (lowest id, name="預設").

source_topics: source_slug, topic_id   -- many-to-many; PK both columns
        INDEX idx_source_topics_topic, idx_source_topics_slug

source_pdf: slug PK, pdf_filename, created_at
        -- Records 'this slug came from this PDF'. Survives job-log deletion
        -- so the PDF panel can list its derived sources independently.
        -- Note: column is `slug` (not `source_slug`) for backward compat.
        INDEX idx_source_pdf_filename
```

### Migration history

`job_type`, `jobs.topic_id`, `conversations.topic_id`, `messages.retrieval_trace`, and `source_pdf` were added after initial release — `init_db()` runs `ALTER TABLE` migrations for existing databases, backfills any null `conversations.topic_id` to the default topic, backfills `source_pdf` from existing job rows (`os.path.basename(jobs.pdf_path)` keyed by `jobs.skill_slug`), deduplicates old chunk rows by `(source_slug, chunk_idx)`, and creates the unique chunk index.

LangGraph HITL workflows (`wiki_hitl.py` and `wiki_maintainer.py`) persist checkpoints separately in `data/checkpoints.db` via `AsyncSqliteSaver` (`app.state.checkpoints_path`). Provider configs / API keys are NEVER written into checkpoints — they are injected at runtime via `RunnableConfig["configurable"]["cfg"]`.

The DB column names `skill_slug` and `skill_dir` are legacy compatibility names. New code should treat them as source slug/source directory fields unless it specifically needs the `skill.md` source type.

---

## Config and local data safety

`GET /api/config` returns provider settings with `api_key` blanked and `has_api_key` set. `POST /api/config` accepts a non-empty `api_key` to replace the stored key; a blank key preserves the existing value.

Configurable upstream `base_url` values are constrained to official OpenAI (`https://api.openai.com/v1`) or local-only hosts for OpenAI-compatible and Ollama endpoints. This prevents accidental SSRF/key-forwarding through arbitrary remote URLs.

PDF uploads must be basename `.pdf` files, start with `%PDF-`, and be at most 200 MB. PDF extraction rejects encrypted PDFs, files over 1000 pages, and extracted text over 5,000,000 characters.

Source slugs are validated as safe single path segments before filesystem access. New conversion/embedding jobs use `unique_source_slug()` so reruns create `slug-2`, `slug-3`, etc. instead of mixing new output into existing files/chunks.

---

## Topics API

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/topics` | List topics with `source_count` |
| POST | `/api/topics` | `{name}` → create |
| PATCH | `/api/topics/{id}` | `{name}` → rename |
| DELETE | `/api/topics/{id}` | Delete (rejects default; reassigns conversations) |
| GET | `/api/sources/{slug}/topics` | Returns `{slug, topic_ids: [..]}` |
| PUT | `/api/sources/{slug}/topics` | `{topic_ids: [..]}` → replace this source's topic memberships |
| PUT | `/api/topics/{id}/sources` | `{slugs: [..]}` → replace this topic's source list (preserves each slug's other topic memberships) |
| GET | `/api/sources?topic_id=N` | `topic_id=0` (or omitted) returns all |
| GET | `/api/conversations?topic_id=N` | Same convention |
| POST | `/api/conversations` | Body `{topic_id}` (defaults to default topic) |
| POST | `/api/jobs`, `/api/pdfs/embed`, `/api/sources/from-response` | Accept optional `topic_id`; the resulting source is auto-assigned |

---

## Wiki API

All under `/api/wiki/*`. Wiki state is its own layer — not in `list_sources()`, unaffected by topics.

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/wiki/info` | `{exists, page_count, by_type, last_updated, index_summary, broken_link_count, broken_links[≤50], schema_version}` |
| GET | `/wiki/pages` | List of `{path, type, slug, title, description}` |
| GET | `/wiki/page?path=<type>/<slug>.md` | Read one page (path validated: `<type>/<slug>.md`, no `..`) |
| GET | `/wiki/index` | Raw `index.md` |
| GET | `/wiki/log` | Raw `log.md` |
| POST | `/wiki/init` | Manually scaffold (otherwise auto on first ingest) |
| POST | `/wiki/ingest/qa` | `{question, answer}` → starts `wiki_hitl` (`kind="ingest_qa"`). When `wiki.auto_apply_ingest=false` (default), pauses at `interrupt()` and returns `{status:"pending_review", thread_id, plan_id, attempt, reasoning, actions[], tokens_in, tokens_out}` without touching disk. When `auto_apply_ingest=true`, applies immediately and returns `{ok, status:"applied", operations, applied, broken_link_count, broken_links, tokens_in, tokens_out}`. |
| GET | `/wiki/ingest/source/preview?slug=...` | Pre-flight chunk count for an existing source. Returns `{slug, name, types, chunk_count}`. No LLM cost — used by frontend confirm dialog. |
| POST | `/wiki/ingest/source` | `{slug}` → chunked ingest. For skill.md sources, one chunk per chapter (further split if a chapter exceeds `SOURCE_INGEST_CHUNK_BUDGET=12000` chars). For embedding-only, consecutive DB chunks are batched until ~budget chars. Each chunk runs a full Plan+Apply pass. Returns `{ok, slug, name, chunks_total, operations, creates, updates, tokens_in, tokens_out, chunks:[{label, operations, tokens_in, tokens_out}]}`. Cost scales linearly — frontend warns user with the chunk count first. |
| POST | `/wiki/lint` | Cheap structural lint (no LLM). Returns `{exists, page_count, issue_count, by_category, issues:[{category, page, detail, [to]}]}`. Categories: `broken_link`, `orphan`, `empty_page`, `missing_h1`, `missing_header_blockquote`, `missing_sources_section`. |
| POST | `/wiki/lint/llm` | Map-Reduce Smart LLM lint via `backend/graphs/smart_lint.py` (`Send` API). Prioritizes flagged & recently modified pages (from `log.md`), groups remaining pages by `PAGE_TYPES` within model-safe budgets (never truncates mid-page), lints batches in parallel (`asyncio.Semaphore(4)`), and deduplicates cross-batch pairs. Returns `{exists, issue_count, by_category, issues, summary, pages_scanned, pages_total, truncated, truncated_recovery, batches_run, tokens_in, tokens_out, deterministic}`. |
| POST | `/wiki/fix-broken-link` | `{from_path, to_path}` → strip every `[text](href)` in `from_path` whose href resolves to `to_path`, leaving bare `text`. Returns `{ok, removed, from, to}`. Idempotent (`removed=0` when already clean). Logs each fix to `log.md`. |
| POST | `/wiki/migrate/sources-plaintext` | One-shot migration: every page's `## Sources` section gets its markdown links flattened to plain text. Returns `{pages_scanned, pages_changed, links_removed, changes}`. Idempotent. |
| POST | `/wiki/repair/orphan` | `{page}` → LLM picks 1-2 partner pages and runs `ingest-apply-update` on orphan + each partner to add bidirectional cross-references. Returns `{ok, orphan, partners, applied, skipped, [skip_reason], tokens_in, tokens_out}`. Costs tokens (1 + N LLM calls); frontend gates with confirm. |
| POST | `/wiki/repair/discuss` | `{issue}` → create a new conversation (under default topic) seeded for human-in-the-loop discussion of a lint issue (typically `contradiction`). Returns `{conversation_id, topic_id, title, seed_message, pages}`. No LLM call here — frontend pre-fills `seed_message` into the chat input; user reviews and sends, regular `/chat` path runs with wiki retrieval delivering the actual page content. |
| POST | `/wiki/repair/plan` | `{issue}` (must be `category=duplicate`) → starts `wiki_hitl` (`kind="duplicate_merge"`), persisted in `data/checkpoints.db`. Returns `{status:"pending_review", thread_id, plan_id, kind, attempt, primary, secondary, reasoning, actions:[{path, role, before, after}], tokens_in, tokens_out}`. **Plan-only — does NOT write any files.** |
| POST | `/wiki/repair/apply` | `{plan_id}` → backward-compatible alias that calls `wiki_hitl.resume_wiki_hitl(..., decision="approve")`. |
| POST | `/wiki/hitl/resume` | `{thread_id, decision: "approve"|"replan"|"cancel", feedback: ""}` → resumes a paused `wiki_hitl` thread (verifies `expected_wiki_dir`). `replan` injects previous draft summary + feedback and re-interrupts; `approve` checks optimistic staleness, snapshots old content to `log.md`, writes under per-wiki lock, regenerates `index.md`, and scans broken links. |
| POST | `/wiki/maintain/start` | `{include_llm_lint: true}` → runs `wiki_maintainer` graph (diagnostics → parallel read-only `Send` specialists for `broken_link`/`orphan`/`duplicate`/`contradiction` → cross-issue conflict detection → `interrupt()`). Returns `{status:"pending_review"|"clean", thread_id, pages_total, pages_scanned, batches_run, lint_summary, proposals[], unhandled_issues[], tokens_in, tokens_out}`. |
| POST | `/wiki/maintain/resume` | `{thread_id, decision: "apply"|"cancel", selected_ids: [...]}` → resumes `wiki_maintainer` (verifies `expected_wiki_dir`). Executes selected proposals sequentially under lock (`duplicate` → `broken_link` → `orphan` → index/broken-link scan → `contradiction` DB conversations). Returns `{ok, status, results[], created_conversations[], broken_link_count, broken_links[], tokens_in, tokens_out}`. |

**Sources convention**: page Sources entries are always plain text references to raw resources by **slug** (the stable identifier — does not change when the resource is renamed in the UI), e.g. `- jed-mckenna-notebook §06 "Blues for Buddha"`. The ingest-apply prompts enforce this rule for new pages; the migration above retrofits existing pages.

After every ingest, `wiki.find_broken_links()` scans every page body for `[text](*.md)` references that resolve to non-existent pages and appends a `⚠ broken links: N` line to `log.md` if any are present. The same scan runs on every `GET /wiki/info` so the frontend can show a count badge and a collapsible list in the viewer modal. The lint/maintenance actions are user-triggered from the wiki viewer (`🩺 結構檢查` / `🧠 用 LLM 深度檢查` / `🤖 自動維護 Agent`).

`config.json` blocks:
- `rag`: `enabled` (bool, default `true`), `max_retrieval_rounds` (int 1–5, default `2`). Deep-merged on load; patchable via `POST /api/config { "rag": {...} }`.
- `wiki`: `system_prompt_template` (with `{{wiki_content}}` placeholder), `page_separator`, and `auto_apply_ingest` (bool, default `false`). Deep-merged on load; patchable via `POST /api/config { "wiki": {...} }`.

`POST /api/chat` accepts `{conversation_id, message, sources: [...], use_history: true}` and returns `{content, tokens_in, tokens_out, cost, sources_used, wiki_pages_used, retrieval_trace}`.

---

## Sources API (partial delete)

`DELETE /api/sources/{slug}?type=embedding|skill|all`

- omitted / `all` — full delete: files + chunks + topic/pdf links
- `embedding` — drop DB chunks only, keep SKILL.md/chapters/META.json and topic/pdf links
- `skill` — drop on-disk files only, keep DB chunks

Frontend ⋮ menu shows partial options only when the source has both types.

---

## Frontend conventions (detailed)

- `data-p="ollama" data-f="embed_model"` — settings input binding. `data-f` supports dot notation (`pricing.input_per_mtok`). `data-r="..."` binds RAG settings (`enabled`, `max_retrieval_rounds`); `data-w="..."` binds wiki settings (`auto_apply_ingest`, `system_prompt_template`, `page_separator`).
- `#use-history-toggle` — persisted in `localStorage` (`useHistory`), passed as `use_history` in `POST /api/chat`.
- Assistant messages render `retrieval_trace` (live array or JSON string from DB) in a collapsible `<details class="retrieval-trace">` above `.meta`.
- `#repair-modal` serves both `ingest_qa` and `duplicate_merge` HITL diff previews with a feedback input (`#repair-feedback-input`) driving `POST /api/wiki/hitl/resume`; closing via `✕` or backdrop cancels the active thread unless a request is in flight (`_repairModalBusy`).
- `#maintain-modal` renders the Maintenance Agent Action Queue (`POST /api/wiki/maintain/start` → `resume`) with per-item checkboxes, conflict badges, expandable previews, and one-click `💬 前往討論` links for created contradiction conversations.
- `state.wikiInfo` is set by `loadSources()` (parallel `/api/wiki/info` fetch). `renderSources()` always prepends the wiki entry (CSS class `source-wiki`, badge `badge-wiki`) regardless of filter or topic. The "選取所有來源" checkbox includes the wiki sentinel when `wikiInfo.exists`; `syncSelectAll()` counts it in the total.
- Assistant messages render markdown via `renderMarkdown()` (marked.js); `.content.markdown-body` in CSS resets `white-space` and styles headings/lists/code/blockquote/table. User messages stay plain (`escapeHtml`).
- `state.topicId` (number, 0 = "全部") persisted in `localStorage` under `myBookLM.topicId`. Switching topics clears `state.selected` and `state.convId`.
- AI message actions: `📖 存入 Wiki` walks `previousElementSibling` to find the user message, then `POST /api/wiki/ingest/qa`. Settings binds wiki fields with `data-w="..."`.
- PDF button disable pattern: `runConvert()` disables both buttons + spinner; on success `loadJobs()` re-renders (buttons restore naturally); on error, re-enable manually.
- Sidebar width persisted in `localStorage` via the resizer drag handler.
