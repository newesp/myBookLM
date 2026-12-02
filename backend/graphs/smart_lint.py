"""Map-Reduce Parallel Smart Lint built with LangGraph `Send` API.

Graph topology:
    START ─► plan_batches ─[Send("lint_batch", ...)]─► lint_batch (parallel × M) ─► reduce_issues ─► END

Replaces naive first-N truncation in `wiki.llm_lint()` with:
1. Priority sampling:
   - Tier 1: pages flagged by `deterministic_lint()` + recently modified pages from `log.md`.
   - Tier 2: remaining pages grouped by `PAGE_TYPES` (maximizing cross-page duplicate/contradiction recall).
2. Whole-page batching within model-aware character budgets (never slices mid-page).
3. Dynamic parallel Map via LangGraph `Send` API with concurrency semaphore.
4. Reduce & deduplication across batches (including order-independent pair dedup for
   `duplicate` and `contradiction` issues).
"""
from __future__ import annotations

import asyncio
import operator
import re
from pathlib import Path
from typing import Annotated, Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from .. import wiki as wikimod

MAX_LINT_BATCHES = 6
DEFAULT_CONCURRENCY = 4
_LOG_PAGE_RE = re.compile(
    r"\b(?:concept|entity|summary|compare|synthesis)/[a-z0-9][a-z0-9\-]*\.md\b"
)


class SmartLintBatchInput(TypedDict):
    batch_idx: int
    total_batches: int
    wiki_dir: str
    focus_paths: list[str]
    page_paths: list[str]
    batch_label: str


class SmartLintState(TypedDict, total=False):
    # --- Inputs ---
    wiki_dir: str
    max_batches: int

    # --- Planned by `plan_batches` ---
    exists: bool
    pages_total: int
    pages_scanned: int
    truncated: bool
    deterministic: dict[str, Any]
    batches: list[SmartLintBatchInput]

    # --- Map results aggregated via reducer ---
    batch_results: Annotated[list[dict[str, Any]], operator.add]

    # --- Reduced outputs ---
    issues: list[dict[str, Any]]
    summary: str
    tokens_in: int
    tokens_out: int
    batches_run: int
    truncated_recovery: bool


def _recent_log_pages(wiki_dir: Path, tail_lines: int = 80) -> list[str]:
    """Extract recently mentioned wiki page paths from the tail of `log.md`."""
    log_path = wiki_dir / "log.md"
    if not log_path.exists():
        return []
    try:
        lines = log_path.read_text(encoding="utf-8").splitlines()[-tail_lines:]
    except Exception:
        return []
    seen: set[str] = set()
    ordered: list[str] = []
    for line in reversed(lines):
        for m in _LOG_PAGE_RE.findall(line):
            if m not in seen:
                seen.add(m)
                ordered.append(m)
    return ordered


def _compute_batch_budget(cfg: dict) -> int:
    """Choose a per-batch dump budget safe for the active provider's context limit."""
    provider = cfg["active_provider"]
    pcfg = cfg["providers"][provider]
    ctx_limit = int(pcfg.get("context_chars_limit") or wikimod.LINT_PAGES_DUMP_BUDGET)
    # Leave headroom for SKILL.md + index.md + prompt template + JSON output
    model_safe = max(6_000, int(ctx_limit * 0.65))
    return min(wikimod.LINT_PAGES_DUMP_BUDGET, model_safe)


def _build_prioritized_batches(
    wiki_dir: Path,
    pages: list[dict[str, Any]],
    det_result: dict[str, Any],
    batch_budget: int,
    max_batches: int,
) -> tuple[list[SmartLintBatchInput], int, bool]:
    """Group pages into whole-page batches prioritizing flagged & recent pages."""
    if not pages:
        return [], 0, False

    flagged_paths = {
        iss.get("page", "") for iss in (det_result.get("issues") or []) if iss.get("page")
    }
    recent_paths = set(_recent_log_pages(wiki_dir))
    priority_set = flagged_paths | recent_paths

    # Measure each page once
    page_sizes: dict[str, int] = {}
    for pg in pages:
        rel = pg["path"]
        try:
            body = (wiki_dir / rel).read_text(encoding="utf-8")
            page_sizes[rel] = len(f"### {rel}\n\n{body}\n\n")
        except Exception:
            page_sizes[rel] = 0

    # Tier 1: priority pages (flagged or recently modified)
    tier1 = [pg for pg in pages if pg["path"] in priority_set]
    # Tier 2: remaining pages ordered by PAGE_TYPES so same-type pages stay together
    type_order = {t: idx for idx, t in enumerate(wikimod.PAGE_TYPES)}
    tier2 = sorted(
        [pg for pg in pages if pg["path"] not in priority_set],
        key=lambda pg: (type_order.get(pg.get("type", ""), 99), pg["path"]),
    )

    ordered_groups: list[tuple[str, list[dict[str, Any]], bool]] = []
    if tier1:
        ordered_groups.append(("priority (flagged/recent)", tier1, True))
    # Split tier2 by type so batches have strong semantic cohesion
    by_type: dict[str, list[dict[str, Any]]] = {}
    for pg in tier2:
        by_type.setdefault(pg.get("type", "other"), []).append(pg)
    for t, grp in by_type.items():
        ordered_groups.append((f"type:{t}", grp, False))

    raw_batches: list[dict[str, Any]] = []
    cur_paths: list[str] = []
    cur_focus: list[str] = []
    cur_size = 0
    cur_labels: list[str] = []

    def _flush() -> None:
        nonlocal cur_paths, cur_focus, cur_size, cur_labels
        if cur_paths:
            raw_batches.append({
                "page_paths": cur_paths,
                "focus_paths": cur_focus,
                "batch_label": ", ".join(dict.fromkeys(cur_labels)),
            })
            cur_paths = []
            cur_focus = []
            cur_size = 0
            cur_labels = []

    for label, grp, is_focus in ordered_groups:
        for pg in grp:
            rel = pg["path"]
            sz = page_sizes.get(rel, 0)
            if cur_paths and cur_size + sz > batch_budget:
                _flush()
                if len(raw_batches) >= max_batches:
                    break
            cur_paths.append(rel)
            if is_focus:
                cur_focus.append(rel)
            cur_size += sz
            cur_labels.append(label)
        if len(raw_batches) >= max_batches:
            break

    if len(raw_batches) < max_batches:
        _flush()

    total_batches = len(raw_batches)
    batches: list[SmartLintBatchInput] = []
    scanned = 0
    for idx, rb in enumerate(raw_batches, start=1):
        scanned += len(rb["page_paths"])
        batches.append({
            "batch_idx": idx,
            "total_batches": total_batches,
            "wiki_dir": str(wiki_dir),
            "page_paths": rb["page_paths"],
            "focus_paths": rb["focus_paths"],
            "batch_label": rb["batch_label"],
        })

    truncated = scanned < len(pages)
    return batches, scanned, truncated


# ---------- Graph Nodes ----------


async def plan_batches(state: SmartLintState, config: RunnableConfig) -> dict[str, Any]:
    """Node 1: Run deterministic lint + smart priority batching."""
    wiki_dir = Path(state["wiki_dir"])
    cfg = (config.get("configurable") or {}).get("cfg")
    if not isinstance(cfg, dict):
        raise ValueError("Runtime config missing 'cfg'")

    if not wikimod.is_initialized(wiki_dir):
        return {
            "exists": False,
            "pages_total": 0,
            "pages_scanned": 0,
            "truncated": False,
            "deterministic": {"exists": False, "page_count": 0, "issue_count": 0, "by_category": {}, "issues": []},
            "batches": [],
        }

    pages = wikimod.list_pages(wiki_dir)
    det = wikimod.deterministic_lint(wiki_dir)
    budget = _compute_batch_budget(cfg)
    max_batches = max(1, int(state.get("max_batches") or MAX_LINT_BATCHES))

    batches, scanned, truncated = _build_prioritized_batches(
        wiki_dir, pages, det, budget, max_batches
    )
    return {
        "exists": True,
        "pages_total": len(pages),
        "pages_scanned": scanned,
        "truncated": truncated,
        "deterministic": det,
        "batches": batches,
    }


def _fan_out_batches(state: SmartLintState) -> list[Send] | str:
    """Conditional edge: dynamically fan out one `lint_batch` worker per batch."""
    batches = state.get("batches") or []
    if not state.get("exists") or not batches:
        return "reduce_issues"
    return [Send("lint_batch", batch) for batch in batches]


async def lint_batch(batch: SmartLintBatchInput, config: RunnableConfig) -> dict[str, Any]:
    """Map Worker: Run semantic LLM lint on a single cohesive batch of wiki pages."""
    cfg = (config.get("configurable") or {}).get("cfg")
    sem: asyncio.Semaphore | None = (config.get("configurable") or {}).get("semaphore")
    if not isinstance(cfg, dict):
        raise ValueError("Runtime config missing 'cfg'")

    wiki_dir = Path(batch["wiki_dir"])
    skill_md = (wiki_dir / "SKILL.md").read_text(encoding="utf-8")
    index_md = (wiki_dir / "index.md").read_text(encoding="utf-8")

    chunks: list[str] = []
    for rel in batch["page_paths"]:
        try:
            body = (wiki_dir / wikimod._safe_rel_path(rel)).read_text(encoding="utf-8")
        except Exception:
            continue
        chunks.append(f"### {rel}\n\n{body}\n\n")
    pages_dump = "".join(chunks).rstrip() or "(no pages)"

    focus_note = ""
    if batch.get("focus_paths"):
        focus_list = ", ".join(batch["focus_paths"])
        focus_note = (
            f"\n\n[Batch {batch['batch_idx']}/{batch['total_batches']} — {batch['batch_label']}. "
            f"Priority focus pages (flagged/recent): {focus_list}. "
            "Treat pages not included in this dump as out-of-scope for this batch.]"
        )
    elif batch["total_batches"] > 1:
        focus_note = (
            f"\n\n[Batch {batch['batch_idx']}/{batch['total_batches']} — {batch['batch_label']}. "
            "Treat pages not included in this dump as out-of-scope for this batch.]"
        )

    user = wikimod._render(
        wikimod._load_prompt("lint"),
        wiki_skill_md=skill_md,
        index_md=index_md,
        pages_dump=pages_dump + focus_note,
    )

    provider = cfg["active_provider"]
    pcfg = cfg["providers"][provider]

    async def _call_llm():
        truncated_recovery = False
        try:
            res = await wikimod._llm_json(
                provider, pcfg, system="", user=user, max_tokens=16384
            )
            return res["data"], res["tokens_in"], res["tokens_out"], truncated_recovery
        except RuntimeError as e:
            recovered = wikimod._try_recover_truncated_lint(e)
            if recovered is None:
                raise
            return (
                recovered["data"],
                recovered["tokens_in"],
                recovered["tokens_out"],
                True,
            )

    try:
        if sem is not None:
            async with sem:
                data, tok_in, tok_out, trunc_rec = await _call_llm()
        else:
            data, tok_in, tok_out, trunc_rec = await _call_llm()

        raw_issues = data.get("issues", []) or []
        norm_issues = [wikimod._normalize_lint_issue(i) for i in raw_issues if isinstance(i, dict)]
        summary = (data.get("summary") or "").strip()
        return {
            "batch_results": [{
                "batch_idx": batch["batch_idx"],
                "label": batch["batch_label"],
                "issues": norm_issues,
                "summary": summary,
                "tokens_in": tok_in,
                "tokens_out": tok_out,
                "truncated_recovery": trunc_rec,
                "error": None,
            }]
        }
    except Exception as e:
        return {
            "batch_results": [{
                "batch_idx": batch["batch_idx"],
                "label": batch["batch_label"],
                "issues": [],
                "summary": "",
                "tokens_in": 0,
                "tokens_out": 0,
                "truncated_recovery": False,
                "error": f"{type(e).__name__}: {e}",
            }]
        }


def _issue_dedup_key(wiki_dir: Path, iss: dict[str, Any]) -> tuple[str, ...]:
    """Generate a canonical deduplication key (order-independent for page pairs)."""
    cat = (iss.get("category") or "other").strip().lower()
    page = (iss.get("page") or "").strip()
    detail = (iss.get("detail") or "").strip()
    suggested = (iss.get("suggested_fix") or "").strip()

    if cat in ("duplicate", "contradiction") and page:
        other = wikimod._detect_other_page_in_text(wiki_dir, page, f"{detail}\n{suggested}")
        if other:
            pair = tuple(sorted((page, other)))
            return (cat, pair[0], pair[1])
    return (cat, page, detail[:80].lower())


async def reduce_issues(state: SmartLintState) -> dict[str, Any]:
    """Reduce Node: Merge, deduplicate, and summarize all parallel batch results."""
    wiki_dir = Path(state["wiki_dir"])
    if not state.get("exists"):
        return {
            "issues": [],
            "summary": "",
            "tokens_in": 0,
            "tokens_out": 0,
            "batches_run": 0,
            "truncated_recovery": False,
        }

    results = sorted(
        state.get("batch_results") or [],
        key=lambda r: r.get("batch_idx", 0),
    )

    seen: set[tuple[str, ...]] = set()
    merged_issues: list[dict[str, Any]] = []
    summaries: list[str] = []
    errors: list[str] = []
    tokens_in = 0
    tokens_out = 0
    any_trunc_rec = False

    for br in results:
        tokens_in += br.get("tokens_in", 0)
        tokens_out += br.get("tokens_out", 0)
        if br.get("truncated_recovery"):
            any_trunc_rec = True
        if br.get("error"):
            errors.append(f"batch #{br.get('batch_idx')} ({br.get('label', '')}): {br['error']}")
            continue
        if br.get("summary"):
            summaries.append(br["summary"])
        for iss in br.get("issues") or []:
            key = _issue_dedup_key(wiki_dir, iss)
            if key not in seen:
                seen.add(key)
                merged_issues.append(iss)

    summary_parts: list[str] = []
    if any_trunc_rec:
        summary_parts.append("(部分批次 LLM 回應遭截斷，已盡量還原 issues。)")
    if errors:
        summary_parts.append(f"(有 {len(errors)} 個批次失敗：{'; '.join(errors)})")
    if summaries:
        summary_parts.append(" / ".join(summaries))
    combined_summary = " ".join(summary_parts).strip()

    batches_run = len(results)
    if batches_run > 0:
        wikimod.append_log(
            wiki_dir,
            f"smart llm lint: {len(merged_issues)} issues across {batches_run} batch(es) "
            f"(scanned {state.get('pages_scanned', 0)}/{state.get('pages_total', 0)} pages, "
            f"{tokens_in} in / {tokens_out} out)",
        )

    return {
        "issues": merged_issues,
        "summary": combined_summary,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "batches_run": batches_run,
        "truncated_recovery": any_trunc_rec,
    }


def build_smart_lint_graph():
    builder = StateGraph(SmartLintState)
    builder.add_node("plan_batches", plan_batches)
    builder.add_node("lint_batch", lint_batch)
    builder.add_node("reduce_issues", reduce_issues)

    builder.add_edge(START, "plan_batches")
    builder.add_conditional_edges(
        "plan_batches",
        _fan_out_batches,
        ["lint_batch", "reduce_issues"],
    )
    builder.add_edge("lint_batch", "reduce_issues")
    builder.add_edge("reduce_issues", END)
    return builder.compile()


_COMPILED_SMART_LINT = build_smart_lint_graph()


async def run_smart_lint(
    wiki_dir: Path,
    cfg: dict,
    *,
    max_batches: int = MAX_LINT_BATCHES,
    concurrency: int = DEFAULT_CONCURRENCY,
) -> dict[str, Any]:
    """Run Map-Reduce Smart LLM Lint and return backward-compatible lint dict."""
    sem = asyncio.Semaphore(max(1, concurrency))
    config: RunnableConfig = {"configurable": {"cfg": cfg, "semaphore": sem}}
    initial: SmartLintState = {
        "wiki_dir": str(wiki_dir),
        "max_batches": max_batches,
        "batch_results": [],
    }
    final = await _COMPILED_SMART_LINT.ainvoke(initial, config=config)

    issues = final.get("issues") or []
    by_cat: dict[str, int] = {}
    for iss in issues:
        cat = iss.get("category", "other")
        by_cat[cat] = by_cat.get(cat, 0) + 1

    return {
        "exists": bool(final.get("exists", False)),
        "issue_count": len(issues),
        "by_category": by_cat,
        "issues": issues,
        "summary": final.get("summary", ""),
        "pages_scanned": final.get("pages_scanned", 0),
        "pages_total": final.get("pages_total", 0),
        "truncated": bool(final.get("truncated", False)),
        "truncated_recovery": bool(final.get("truncated_recovery", False)),
        "batches_run": final.get("batches_run", 0),
        "tokens_in": final.get("tokens_in", 0),
        "tokens_out": final.get("tokens_out", 0),
        "deterministic": final.get("deterministic") or {},
    }
