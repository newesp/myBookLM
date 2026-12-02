"""Wiki Maintenance Supervisor / Router Agent built with LangGraph.

Graph topology:
    START
      └─► run_diagnostics (deterministic_lint + optional Map-Reduce smart_lint)
            └─[route_issues via Send API — parallel by category]─────────┐
                 ├─► plan_broken_link   (deterministic unlink plan)      │
                 ├─► plan_orphan        (LLM partner picker — read-only) │
                 ├─► plan_duplicate     (LLM merge draft — read-only)    │
                 └─► plan_contradiction (deterministic discussion seed)  │
            ┌────────────────────────────────────────────────────────────┘
            ▼
      aggregate_proposals (Reduce + cross-issue page conflict detection)
            └─► human_select (interrupt() — Maintenance Action Queue)
                  ├─ ("apply" & selected_ids) ─► apply_selected ─► END
                  └─ ("cancel" / empty)       ─► END

Design invariants:
- Phase 1 (Parallel Map): All workers are strictly READ-ONLY — zero files touched on disk.
- Phase 2 (HITL + Serialized Apply): Human reviews the aggregated Maintenance Action Queue
  (with conflict warnings and per-item previews/diffs), checks which items to execute, and
  `apply_selected` runs approved mutations safely and sequentially under `_lock_for(wiki_dir)`
  in conflict-safe order: duplicate merges → broken_link unlinks → orphan cross-references →
  index rebuild & broken-link scan → contradiction discussion thread creation.
- Secrets (`cfg`) are passed strictly via `RunnableConfig["configurable"]`, NEVER persisted
  inside `data/checkpoints.db`.
"""
from __future__ import annotations

import asyncio
import operator
import secrets
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, Send, interrupt

from .. import db
from .. import topics as topicmod
from .. import wiki as wikimod
from .checkpointer import open_checkpointer
from . import smart_lint, wiki_hitl

MAX_LLM_ISSUES_PER_RUN = 12
DEFAULT_CONCURRENCY = 4

ROUTABLE_CATEGORIES = ("broken_link", "orphan", "duplicate", "contradiction")


class WorkerTaskInput(TypedDict):
    proposal_id: str
    wiki_dir: str
    issue: dict[str, Any]


class MaintainerState(TypedDict, total=False):
    # --- Inputs (NO secrets / cfg stored here!) ---
    wiki_dir: str
    include_llm_lint: bool
    max_llm_issues: int

    # --- Stage 1: Diagnostics ---
    exists: bool
    pages_total: int
    pages_scanned: int
    batches_run: int
    lint_summary: str
    routable_tasks: list[WorkerTaskInput]
    unhandled_issues: list[dict[str, Any]]
    diag_tokens_in: int
    diag_tokens_out: int

    # --- Stage 2: Parallel Map worker outputs (aggregated via reducer) ---
    raw_proposals: Annotated[list[dict[str, Any]], operator.add]

    # --- Stage 3: Reduced Action Queue ---
    proposals: list[dict[str, Any]]
    tokens_in: int
    tokens_out: int

    # --- Stage 4: Human Selection ---
    decision: Literal["apply", "cancel"]
    selected_ids: list[str]

    # --- Stage 5: Execution Report ---
    status: Literal["applied", "cancelled", "clean"]
    results: list[dict[str, Any]]
    created_conversations: list[dict[str, Any]]
    broken_link_count: int
    broken_links: list[dict[str, str]]


# ---------- Stage 1: Diagnostics ----------


async def run_diagnostics(state: MaintainerState, config: RunnableConfig) -> dict[str, Any]:
    """Run deterministic_lint + optional Map-Reduce smart_lint and classify issues."""
    wiki_dir = Path(state["wiki_dir"])
    cfg = (config.get("configurable") or {}).get("cfg")
    if not isinstance(cfg, dict):
        raise ValueError("Runtime config missing 'cfg'")

    if not wikimod.is_initialized(wiki_dir):
        return {
            "exists": False,
            "pages_total": 0,
            "pages_scanned": 0,
            "batches_run": 0,
            "lint_summary": "Wiki 尚未初始化。",
            "routable_tasks": [],
            "unhandled_issues": [],
            "diag_tokens_in": 0,
            "diag_tokens_out": 0,
        }

    det = wikimod.deterministic_lint(wiki_dir)
    all_issues: list[dict[str, Any]] = list(det.get("issues") or [])
    pages_total = det.get("page_count", 0)
    pages_scanned = pages_total
    batches_run = 0
    lint_summary = f"結構檢查發現 {len(all_issues)} 個項目。"
    diag_in = 0
    diag_out = 0

    if state.get("include_llm_lint", True) and pages_total > 0:
        llm_res = await smart_lint.run_smart_lint(wiki_dir, cfg)
        llm_issues = llm_res.get("issues") or []
        all_issues.extend(llm_issues)
        pages_scanned = llm_res.get("pages_scanned", pages_total)
        batches_run = llm_res.get("batches_run", 0)
        diag_in = llm_res.get("tokens_in", 0)
        diag_out = llm_res.get("tokens_out", 0)
        llm_sum = llm_res.get("summary") or f"LLM 深度檢查發現 {len(llm_issues)} 個語義項目。"
        lint_summary = f"{lint_summary} {llm_sum}".strip()

    # Split into routable tasks vs informational/unhandled issues
    # Deduplicate routable issues and cap LLM-heavy issues (duplicate + orphan)
    max_llm = max(1, int(state.get("max_llm_issues") or MAX_LLM_ISSUES_PER_RUN))
    seen_keys: set[tuple[str, ...]] = set()
    routable: list[WorkerTaskInput] = []
    unhandled: list[dict[str, Any]] = []
    llm_count = 0

    # Priority order for routing: duplicate > broken_link > orphan > contradiction
    cat_priority = {"duplicate": 0, "broken_link": 1, "orphan": 2, "contradiction": 3}
    sorted_issues = sorted(
        all_issues,
        key=lambda i: (cat_priority.get((i.get("category") or "").strip(), 99), i.get("page", "")),
    )

    idx = 0
    for iss in sorted_issues:
        cat = (iss.get("category") or "").strip()
        if cat not in ROUTABLE_CATEGORIES:
            unhandled.append(iss)
            continue

        # Dedup key
        if cat == "broken_link":
            key = ("broken_link", iss.get("page", ""), iss.get("to", ""))
        elif cat == "orphan":
            key = ("orphan", iss.get("page", ""))
        else:
            key = smart_lint._issue_dedup_key(wiki_dir, iss)
        if key in seen_keys:
            continue
        seen_keys.add(key)

        if cat in ("duplicate", "orphan"):
            if llm_count >= max_llm:
                unhandled.append({
                    **iss,
                    "detail": f"(超過單次維護上限 {max_llm} 項，留待下次) {iss.get('detail', '')}".strip(),
                })
                continue
            llm_count += 1

        idx += 1
        routable.append({
            "proposal_id": f"prop-{idx}",
            "wiki_dir": str(wiki_dir),
            "issue": iss,
        })

    return {
        "exists": True,
        "pages_total": pages_total,
        "pages_scanned": pages_scanned,
        "batches_run": batches_run,
        "lint_summary": lint_summary,
        "routable_tasks": routable,
        "unhandled_issues": unhandled,
        "diag_tokens_in": diag_in,
        "diag_tokens_out": diag_out,
    }


def _route_issues(state: MaintainerState) -> list[Send] | str:
    """Supervisor Router: dynamically fan out each issue to its category specialist."""
    tasks = state.get("routable_tasks") or []
    if not state.get("exists") or not tasks:
        return "aggregate_proposals"

    node_map = {
        "broken_link": "plan_broken_link",
        "orphan": "plan_orphan",
        "duplicate": "plan_duplicate",
        "contradiction": "plan_contradiction",
    }
    sends: list[Send] = []
    for t in tasks:
        cat = (t["issue"].get("category") or "").strip()
        target = node_map.get(cat)
        if target:
            sends.append(Send(target, t))
    return sends or "aggregate_proposals"


# ---------- Stage 2: Parallel Read-Only Specialist Workers ----------


async def plan_broken_link(task: WorkerTaskInput) -> dict[str, Any]:
    """Specialist 1: Propose deterministic broken-link removal (0 LLM cost)."""
    iss = task["issue"]
    from_path = (iss.get("page") or "").strip()
    to_path = (iss.get("to") or "").strip()

    if not from_path or not to_path:
        return {
            "raw_proposals": [{
                "id": task["proposal_id"],
                "category": "broken_link",
                "page": from_path,
                "title": f"移除斷鏈：{from_path}",
                "summary": "缺少來源或目標路徑，略過。",
                "detail": iss.get("detail", ""),
                "affected_pages": [from_path] if from_path else [],
                "status": "skipped",
                "skip_reason": "missing from/to path",
                "payload": {},
                "tokens_in": 0,
                "tokens_out": 0,
            }]
        }

    return {
        "raw_proposals": [{
            "id": task["proposal_id"],
            "category": "broken_link",
            "page": from_path,
            "title": f"移除斷鏈：{from_path} → {to_path}",
            "summary": f"將指向不存在頁面 `{to_path}` 的連結還原為純文字（無損保留文字）。",
            "detail": iss.get("detail", ""),
            "affected_pages": [from_path],
            "status": "ready",
            "skip_reason": "",
            "payload": {"from_path": from_path, "to_path": to_path},
            "tokens_in": 0,
            "tokens_out": 0,
        }]
    }


async def plan_orphan(task: WorkerTaskInput, config: RunnableConfig) -> dict[str, Any]:
    """Specialist 2: Pick 1-2 partner pages for an orphan (READ-ONLY — no file writes!)."""
    cfg = (config.get("configurable") or {}).get("cfg")
    sem: asyncio.Semaphore | None = (config.get("configurable") or {}).get("semaphore")
    if not isinstance(cfg, dict):
        raise ValueError("Runtime config missing 'cfg'")

    wiki_dir = Path(task["wiki_dir"])
    iss = task["issue"]
    orphan_path = (iss.get("page") or "").strip()

    try:
        p = wikimod._safe_rel_path(orphan_path)
        full = wiki_dir / p
        if not full.exists():
            raise FileNotFoundError(orphan_path)

        pages = wikimod.list_pages(wiki_dir)
        orphan_content = full.read_text(encoding="utf-8")
        skill_md = (wiki_dir / "SKILL.md").read_text(encoding="utf-8")

        summary_lines = [
            f"- `{pg['path']}` — **{pg['title']}** — {pg.get('description', '') or ''}"
            for pg in pages
            if pg["path"] != orphan_path
        ]
        pages_summary = "\n".join(summary_lines) or "(no other pages exist)"

        pick_prompt = wikimod._render(
            wikimod._load_prompt("repair-orphan-pick-partners"),
            wiki_skill_md=skill_md,
            orphan_path=orphan_path,
            orphan_content=orphan_content,
            pages_summary=pages_summary,
        )

        provider = cfg["active_provider"]
        pcfg = cfg["providers"][provider]
        if sem is not None:
            async with sem:
                res = await wikimod._llm_json(provider, pcfg, system="", user=pick_prompt, max_tokens=1024)
        else:
            res = await wikimod._llm_json(provider, pcfg, system="", user=pick_prompt, max_tokens=1024)

        data = res["data"]
        raw_partners = data.get("partners", []) or []
        valid: list[dict[str, str]] = []
        for raw in raw_partners:
            if not isinstance(raw, dict):
                continue
            path_s = wikimod._strip_autolinks(raw.get("path", "") or "")
            try:
                wikimod._safe_rel_path(path_s)
            except ValueError:
                continue
            if path_s == orphan_path or not (wiki_dir / path_s).exists():
                continue
            if any(v["path"] == path_s for v in valid):
                continue
            valid.append({"path": path_s, "reason": str(raw.get("reason") or "").strip()})

        if not valid:
            reason = str(data.get("skip_reason") or "找不到合適的關聯頁面").strip()
            return {
                "raw_proposals": [{
                    "id": task["proposal_id"],
                    "category": "orphan",
                    "page": orphan_path,
                    "title": f"孤兒頁：{orphan_path}",
                    "summary": f"略過：{reason}",
                    "detail": iss.get("detail", ""),
                    "affected_pages": [orphan_path],
                    "status": "skipped",
                    "skip_reason": reason,
                    "payload": {"orphan_path": orphan_path, "partners": []},
                    "tokens_in": res.get("tokens_in", 0),
                    "tokens_out": res.get("tokens_out", 0),
                }]
            }

        partner_paths = [v["path"] for v in valid]
        return {
            "raw_proposals": [{
                "id": task["proposal_id"],
                "category": "orphan",
                "page": orphan_path,
                "title": f"補建雙向連結：{orphan_path}",
                "summary": f"建議與 {', '.join(partner_paths)} 建立雙向交叉引用（套用時依序讀取最新檔案寫入）。",
                "detail": iss.get("detail", ""),
                "affected_pages": [orphan_path, *partner_paths],
                "status": "ready",
                "skip_reason": "",
                "payload": {"orphan_path": orphan_path, "partners": valid},
                "tokens_in": res.get("tokens_in", 0),
                "tokens_out": res.get("tokens_out", 0),
            }]
        }
    except Exception as e:
        return {
            "raw_proposals": [{
                "id": task["proposal_id"],
                "category": "orphan",
                "page": orphan_path,
                "title": f"孤兒頁：{orphan_path}",
                "summary": f"規劃失敗：{type(e).__name__}: {e}",
                "detail": iss.get("detail", ""),
                "affected_pages": [orphan_path] if orphan_path else [],
                "status": "error",
                "skip_reason": f"{type(e).__name__}: {e}",
                "payload": {},
                "tokens_in": 0,
                "tokens_out": 0,
            }]
        }


async def plan_duplicate(task: WorkerTaskInput, config: RunnableConfig) -> dict[str, Any]:
    """Specialist 3: Draft duplicate-merge diff preview (READ-ONLY — no file writes!)."""
    cfg = (config.get("configurable") or {}).get("cfg")
    sem: asyncio.Semaphore | None = (config.get("configurable") or {}).get("semaphore")
    if not isinstance(cfg, dict):
        raise ValueError("Runtime config missing 'cfg'")

    wiki_dir = Path(task["wiki_dir"])
    iss = task["issue"]
    page_a = (iss.get("page") or "").strip()

    try:
        if sem is not None:
            async with sem:
                draft = await wiki_hitl._draft_duplicate_merge(wiki_dir, iss, cfg, feedback="")
        else:
            draft = await wiki_hitl._draft_duplicate_merge(wiki_dir, iss, cfg, feedback="")

        primary = draft["primary"]
        secondary = draft["secondary"]
        return {
            "raw_proposals": [{
                "id": task["proposal_id"],
                "category": "duplicate",
                "page": primary,
                "title": f"合併重複頁：{primary} ← {secondary}",
                "summary": draft["reasoning"] or f"保留 {primary} 為主頁，將 {secondary} 改為跳轉頁。",
                "detail": iss.get("detail", ""),
                "affected_pages": [primary, secondary],
                "status": "ready",
                "skip_reason": "",
                "payload": {
                    "primary": primary,
                    "secondary": secondary,
                    "reasoning": draft["reasoning"],
                    "actions": draft["actions"],
                },
                "tokens_in": draft["tokens_in"],
                "tokens_out": draft["tokens_out"],
            }]
        }
    except Exception as e:
        return {
            "raw_proposals": [{
                "id": task["proposal_id"],
                "category": "duplicate",
                "page": page_a,
                "title": f"合併重複頁：{page_a}",
                "summary": f"規劃失敗：{type(e).__name__}: {e}",
                "detail": iss.get("detail", ""),
                "affected_pages": [page_a] if page_a else [],
                "status": "error",
                "skip_reason": f"{type(e).__name__}: {e}",
                "payload": {},
                "tokens_in": 0,
                "tokens_out": 0,
            }]
        }


async def plan_contradiction(task: WorkerTaskInput) -> dict[str, Any]:
    """Specialist 4: Build human discussion seed for contradiction (0 LLM cost)."""
    wiki_dir = Path(task["wiki_dir"])
    iss = task["issue"]
    seed = wikimod.build_contradiction_seed(wiki_dir, iss)
    pages = seed.get("pages") or []
    return {
        "raw_proposals": [{
            "id": task["proposal_id"],
            "category": "contradiction",
            "page": pages[0] if pages else (iss.get("page") or ""),
            "title": seed["title"],
            "summary": "套用後會建立專屬討論對話串並預填問題，由你與 AI 釐清矛盾後再手動存入 Wiki。",
            "detail": iss.get("detail", ""),
            "affected_pages": pages,
            "status": "ready",
            "skip_reason": "",
            "payload": seed,
            "tokens_in": 0,
            "tokens_out": 0,
        }]
    }


# ---------- Stage 3: Reduce & Cross-Issue Conflict Detection ----------


async def aggregate_proposals(state: MaintainerState) -> dict[str, Any]:
    """Reduce all worker proposals, sort by priority, and annotate page overlaps."""
    raw = list(state.get("raw_proposals") or [])
    cat_order = {"duplicate": 0, "broken_link": 1, "orphan": 2, "contradiction": 3}
    raw.sort(key=lambda p: (cat_order.get(p.get("category", ""), 9), p.get("id", "")))

    # Build page -> list of ready mutating proposal IDs to warn human of overlaps
    # (contradiction doesn't mutate files, so it never causes write conflicts)
    page_writers: dict[str, list[str]] = {}
    for prop in raw:
        if prop.get("status") != "ready" or prop.get("category") == "contradiction":
            continue
        for pg in prop.get("affected_pages") or []:
            page_writers.setdefault(pg, []).append(prop["id"])

    proposals: list[dict[str, Any]] = []
    worker_in = 0
    worker_out = 0
    for prop in raw:
        worker_in += prop.get("tokens_in", 0)
        worker_out += prop.get("tokens_out", 0)
        conflicts: set[str] = set()
        if prop.get("status") == "ready" and prop.get("category") != "contradiction":
            for pg in prop.get("affected_pages") or []:
                for other_id in page_writers.get(pg, []):
                    if other_id != prop["id"]:
                        conflicts.add(other_id)
        sorted_conflicts = sorted(conflicts)
        # Default selection: ready proposals without duplicate-vs-duplicate overlap
        auto_selected = prop.get("status") == "ready"
        proposals.append({
            **prop,
            "conflicts_with": sorted_conflicts,
            "auto_selected": auto_selected,
        })

    return {
        "proposals": proposals,
        "tokens_in": state.get("diag_tokens_in", 0) + worker_in,
        "tokens_out": state.get("diag_tokens_out", 0) + worker_out,
    }


# ---------- Stage 4: Human Selection (HITL Interrupt) ----------


async def human_select(state: MaintainerState) -> dict[str, Any]:
    """Pause with `interrupt()` to present the Maintenance Action Queue for selection."""
    proposals = state.get("proposals") or []
    ready = [p for p in proposals if p.get("status") == "ready"]
    if not ready:
        return {"decision": "cancel", "selected_ids": [], "status": "clean"}

    payload = {
        "pages_total": state.get("pages_total", 0),
        "pages_scanned": state.get("pages_scanned", 0),
        "batches_run": state.get("batches_run", 0),
        "lint_summary": state.get("lint_summary", ""),
        "proposals": proposals,
        "unhandled_issues": state.get("unhandled_issues") or [],
        "tokens_in": state.get("tokens_in", 0),
        "tokens_out": state.get("tokens_out", 0),
    }
    response = interrupt(payload)

    if isinstance(response, dict):
        decision = response.get("decision", "cancel")
        raw_ids = response.get("selected_ids") or []
        selected_ids = [str(x) for x in raw_ids if isinstance(x, str)]
    else:
        decision = "cancel"
        selected_ids = []

    if decision != "apply" or not selected_ids:
        return {"decision": "cancel", "selected_ids": [], "status": "cancelled"}
    return {"decision": "apply", "selected_ids": selected_ids}


def _route_after_select(state: MaintainerState) -> Literal["apply_selected", "__end__"]:
    if state.get("decision") == "apply" and state.get("selected_ids"):
        return "apply_selected"
    return END


# ---------- Stage 5: Safe Serialized Apply ----------


async def _apply_orphan_under_lock(
    wiki_dir: Path,
    orphan_path: str,
    partners: list[dict[str, str]],
    cfg: dict,
) -> tuple[list[dict[str, str]], int, int]:
    """Execute bidirectional cross-reference updates on live disk files (caller holds lock)."""
    pages = wikimod.list_pages(wiki_dir)
    skill_md = (wiki_dir / "SKILL.md").read_text(encoding="utf-8")
    provider = cfg["active_provider"]
    pcfg = cfg["providers"][provider]
    tok_in = 0
    tok_out = 0
    applied: list[dict[str, str]] = []

    async def _update_one(target_path: str, change_brief: str) -> bool:
        nonlocal tok_in, tok_out
        tp = wikimod._safe_rel_path(target_path)
        tfull = wiki_dir / tp
        if not tfull.exists():
            return False
        cur = tfull.read_text(encoding="utf-8")
        # Snapshot before writing
        wikimod.append_log(
            wiki_dir,
            f"maintenance orphan repair — snapshot:\n"
            f"--- BEFORE {target_path} ---\n{cur}\n--- END BEFORE ---",
        )
        related = wikimod._select_related_pages(pages, change_brief, exclude=target_path)
        update_prompt = wikimod._render(
            wikimod._load_prompt("ingest-apply-update"),
            wiki_skill_md=skill_md,
            path=target_path,
            reason="repair orphan: add bidirectional cross-reference",
            change_brief=change_brief,
            current_content=cur,
            related_pages=related,
            new_content="(no new external content; integrate the cross-reference described in the change brief)",
        )
        res = await wikimod._llm_text(provider, pcfg, system="", user=update_prompt)
        tok_in += res.get("tokens_in", 0)
        tok_out += res.get("tokens_out", 0)
        wikimod._write_page(wiki_dir, target_path, res["content"].strip() + "\n")
        return True

    # 1. Update orphan to link to each partner
    orphan_lines = ["Add a sentence (or short paragraph) cross-referencing the following related page(s):"]
    for v in partners:
        link = wikimod._relative_link_from(orphan_path, v["path"])
        title = wikimod._page_title_for(pages, v["path"])
        orphan_lines.append(f"- [{title}]({link}) (`{v['path']}`): {v.get('reason', '')}")
    if await _update_one(orphan_path, "\n".join(orphan_lines)):
        applied.append({"action": "update", "path": orphan_path})

    # 2. Update each partner to link back to orphan
    orphan_title = wikimod._page_title_for(pages, orphan_path)
    for v in partners:
        link_back = wikimod._relative_link_from(v["path"], orphan_path)
        partner_brief = (
            f"Add a natural cross-reference to [{orphan_title}]({link_back}) "
            f"(`{orphan_path}`): {v.get('reason', '')}"
        )
        if await _update_one(v["path"], partner_brief):
            applied.append({"action": "update", "path": v["path"]})

    return applied, tok_in, tok_out


async def apply_selected(state: MaintainerState, config: RunnableConfig) -> dict[str, Any]:
    """Execute human-approved proposals sequentially under per-wiki lock."""
    cfg = (config.get("configurable") or {}).get("cfg")
    if not isinstance(cfg, dict):
        raise ValueError("Runtime config missing 'cfg'")

    wiki_dir = Path(state["wiki_dir"])
    selected_set = set(state.get("selected_ids") or [])
    by_id = {p["id"]: p for p in (state.get("proposals") or [])}
    chosen = [by_id[pid] for pid in (state.get("selected_ids") or []) if pid in by_id and by_id[pid].get("status") == "ready"]

    # Conflict-safe execution order:
    # 1. duplicate (exact diff with staleness check)
    # 2. broken_link (idempotent regex unlink on live text)
    # 3. orphan (reads live disk text sequentially so shared partners compose cleanly!)
    # 4. contradiction (creates SQLite discussion conversation)
    order = {"duplicate": 0, "broken_link": 1, "orphan": 2, "contradiction": 3}
    chosen.sort(key=lambda p: (order.get(p["category"], 9), p["id"]))

    results: list[dict[str, Any]] = []
    created_conversations: list[dict[str, Any]] = []
    merged_secondaries: set[str] = set()
    any_file_mutated = False
    extra_in = 0
    extra_out = 0

    # --- File mutations inside per-wiki lock ---
    file_props = [p for p in chosen if p["category"] in ("duplicate", "broken_link", "orphan")]
    broken_after: list[dict[str, str]] = []

    if file_props:
        async with wikimod._lock_for(wiki_dir):
            for prop in file_props:
                cat = prop["category"]
                payload = prop.get("payload") or {}
                try:
                    if cat == "duplicate":
                        actions = payload.get("actions") or []
                        # Staleness check
                        stale = []
                        for act in actions:
                            full = wiki_dir / wikimod._safe_rel_path(act["path"])
                            if not full.exists() or full.read_text(encoding="utf-8") != act.get("before", ""):
                                stale.append(act["path"])
                        if stale:
                            results.append({
                                "id": prop["id"],
                                "category": cat,
                                "title": prop["title"],
                                "ok": False,
                                "skipped": True,
                                "detail": f"頁面已在預覽後被修改（{', '.join(stale)}），略過此合併。",
                            })
                            continue

                        # Snapshot before writing
                        snap = [f"maintenance duplicate merge ({prop['id']}) — snapshot:"]
                        for act in actions:
                            full = wiki_dir / wikimod._safe_rel_path(act["path"])
                            snap.append(
                                f"--- BEFORE {act['path']} ---\n"
                                f"{full.read_text(encoding='utf-8')}\n"
                                f"--- END BEFORE ---"
                            )
                        wikimod.append_log(wiki_dir, "\n".join(snap))
                        for act in actions:
                            wikimod._write_page(wiki_dir, act["path"], act["after"])
                        merged_secondaries.add(payload.get("secondary", ""))
                        any_file_mutated = True
                        results.append({
                            "id": prop["id"],
                            "category": cat,
                            "title": prop["title"],
                            "ok": True,
                            "detail": f"已合併 {payload.get('secondary')} → {payload.get('primary')}",
                        })

                    elif cat == "broken_link":
                        res = wikimod.unlink_broken(
                            wiki_dir, payload["from_path"], payload["to_path"]
                        )
                        if res.get("removed", 0) > 0:
                            any_file_mutated = True
                        results.append({
                            "id": prop["id"],
                            "category": cat,
                            "title": prop["title"],
                            "ok": True,
                            "detail": f"已移除 {res.get('removed', 0)} 處斷鏈",
                        })

                    elif cat == "orphan":
                        orphan_path = payload.get("orphan_path", "")
                        if orphan_path in merged_secondaries:
                            results.append({
                                "id": prop["id"],
                                "category": cat,
                                "title": prop["title"],
                                "ok": False,
                                "skipped": True,
                                "detail": "該孤兒頁已在同批次中合併為跳轉頁，略過補鏈。",
                            })
                            continue
                        partners = [
                            v for v in (payload.get("partners") or [])
                            if v.get("path") not in merged_secondaries
                        ]
                        if not partners:
                            results.append({
                                "id": prop["id"],
                                "category": cat,
                                "title": prop["title"],
                                "ok": False,
                                "skipped": True,
                                "detail": "目標關聯頁已被合併為跳轉頁，略過補鏈。",
                            })
                            continue
                        applied_ops, tin, tout = await _apply_orphan_under_lock(
                            wiki_dir, orphan_path, partners, cfg
                        )
                        extra_in += tin
                        extra_out += tout
                        if applied_ops:
                            any_file_mutated = True
                        results.append({
                            "id": prop["id"],
                            "category": cat,
                            "title": prop["title"],
                            "ok": True,
                            "detail": f"已更新 {len(applied_ops)} 頁雙向連結",
                        })
                except Exception as e:
                    results.append({
                        "id": prop["id"],
                        "category": cat,
                        "title": prop["title"],
                        "ok": False,
                        "detail": f"執行失敗：{type(e).__name__}: {e}",
                    })

            if any_file_mutated:
                wikimod.regenerate_index(wiki_dir)
                broken_after = wikimod.find_broken_links(wiki_dir)
                ok_count = sum(1 for r in results if r.get("ok"))
                wikimod.append_log(
                    wiki_dir,
                    f"maintenance agent applied {ok_count}/{len(file_props)} file repairs "
                    f"(extra tokens: {extra_in} in / {extra_out} out)",
                )
                if broken_after:
                    sample = broken_after[0]
                    wikimod.append_log(
                        wiki_dir,
                        f"⚠ broken links: {len(broken_after)} "
                        f"(e.g. {sample['from']} → {sample['to']})",
                    )

    # --- Contradiction discussions (SQLite conversations, outside file lock) ---
    for prop in chosen:
        if prop["category"] != "contradiction":
            continue
        seed = prop.get("payload") or {}
        try:
            tid = topicmod.default_topic_id()
            with db.conn() as c:
                cur = c.execute(
                    "INSERT INTO conversations (title, topic_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (seed.get("title", "釐清矛盾"), tid, db.now(), db.now()),
                )
                cid = cur.lastrowid
                c.commit()
            conv_entry = {
                "proposal_id": prop["id"],
                "conversation_id": cid,
                "topic_id": tid,
                "title": seed.get("title", "釐清矛盾"),
                "seed_message": seed.get("seed_message", ""),
                "pages": seed.get("pages") or [],
            }
            created_conversations.append(conv_entry)
            results.append({
                "id": prop["id"],
                "category": "contradiction",
                "title": prop["title"],
                "ok": True,
                "detail": f"已建立討論對話 #{cid}",
                "conversation": conv_entry,
            })
        except Exception as e:
            results.append({
                "id": prop["id"],
                "category": "contradiction",
                "title": prop["title"],
                "ok": False,
                "detail": f"建立討論對話失敗：{type(e).__name__}: {e}",
            })

    return {
        "status": "applied",
        "results": results,
        "created_conversations": created_conversations,
        "broken_link_count": len(broken_after),
        "broken_links": broken_after[:20],
        "tokens_in": state.get("tokens_in", 0) + extra_in,
        "tokens_out": state.get("tokens_out", 0) + extra_out,
    }


def _build_maintainer_graph(checkpointer):
    builder = StateGraph(MaintainerState)
    builder.add_node("run_diagnostics", run_diagnostics)
    builder.add_node("plan_broken_link", plan_broken_link)
    builder.add_node("plan_orphan", plan_orphan)
    builder.add_node("plan_duplicate", plan_duplicate)
    builder.add_node("plan_contradiction", plan_contradiction)
    builder.add_node("aggregate_proposals", aggregate_proposals)
    builder.add_node("human_select", human_select)
    builder.add_node("apply_selected", apply_selected)

    builder.add_edge(START, "run_diagnostics")
    builder.add_conditional_edges(
        "run_diagnostics",
        _route_issues,
        [
            "plan_broken_link",
            "plan_orphan",
            "plan_duplicate",
            "plan_contradiction",
            "aggregate_proposals",
        ],
    )
    builder.add_edge("plan_broken_link", "aggregate_proposals")
    builder.add_edge("plan_orphan", "aggregate_proposals")
    builder.add_edge("plan_duplicate", "aggregate_proposals")
    builder.add_edge("plan_contradiction", "aggregate_proposals")
    builder.add_edge("aggregate_proposals", "human_select")
    builder.add_conditional_edges(
        "human_select",
        _route_after_select,
        {
            "apply_selected": "apply_selected",
            END: END,
        },
    )
    builder.add_edge("apply_selected", END)
    return builder.compile(checkpointer=checkpointer)


def _format_output(thread_id: str, result: dict[str, Any]) -> dict[str, Any]:
    interrupts = result.get("__interrupt__")
    if interrupts:
        payload = interrupts[0].value if hasattr(interrupts[0], "value") else interrupts[0]
        return {
            "status": "pending_review",
            "thread_id": thread_id,
            **payload,
        }
    return {
        "ok": True,
        "status": result.get("status", "clean"),
        "thread_id": thread_id,
        "pages_total": result.get("pages_total", 0),
        "pages_scanned": result.get("pages_scanned", 0),
        "batches_run": result.get("batches_run", 0),
        "lint_summary": result.get("lint_summary", ""),
        "proposals": result.get("proposals") or [],
        "unhandled_issues": result.get("unhandled_issues") or [],
        "results": result.get("results") or [],
        "created_conversations": result.get("created_conversations") or [],
        "broken_link_count": result.get("broken_link_count", 0),
        "broken_links": result.get("broken_links") or [],
        "tokens_in": result.get("tokens_in", 0),
        "tokens_out": result.get("tokens_out", 0),
    }


async def start_wiki_maintenance(
    checkpoints_path: Path,
    wiki_dir: Path,
    cfg: dict,
    *,
    include_llm_lint: bool = True,
    max_llm_issues: int = MAX_LLM_ISSUES_PER_RUN,
    concurrency: int = DEFAULT_CONCURRENCY,
) -> dict[str, Any]:
    """Start a Wiki Maintenance Agent run (diagnostics → parallel routing → interrupt)."""
    thread_id = f"wiki-maintain-{secrets.token_urlsafe(8)}"
    sem = asyncio.Semaphore(max(1, concurrency))
    config: RunnableConfig = {
        "configurable": {"thread_id": thread_id, "cfg": cfg, "semaphore": sem}
    }
    initial_state: MaintainerState = {
        "wiki_dir": str(wiki_dir),
        "include_llm_lint": include_llm_lint,
        "max_llm_issues": max_llm_issues,
        "raw_proposals": [],
    }
    async with open_checkpointer(checkpoints_path) as saver:
        graph = _build_maintainer_graph(saver)
        result = await graph.ainvoke(initial_state, config=config)
    return _format_output(thread_id, result)


async def resume_wiki_maintenance(
    checkpoints_path: Path,
    thread_id: str,
    decision: Literal["apply", "cancel"],
    selected_ids: list[str] | None = None,
    *,
    cfg: dict,
    expected_wiki_dir: Path | None = None,
) -> dict[str, Any]:
    """Resume an interrupted Wiki Maintenance Agent with human-selected proposal IDs."""
    if not thread_id or len(thread_id) > 128:
        raise ValueError("Invalid thread_id")
    if decision not in ("apply", "cancel"):
        raise ValueError(f"Invalid decision: {decision}")

    config: RunnableConfig = {
        "configurable": {"thread_id": thread_id, "cfg": cfg}
    }
    async with open_checkpointer(checkpoints_path) as saver:
        graph = _build_maintainer_graph(saver)
        snapshot = await graph.aget_state(config)
        if not snapshot or not snapshot.values:
            raise ValueError("Maintenance thread not found")
        if expected_wiki_dir is not None and snapshot.values.get("wiki_dir") != str(expected_wiki_dir):
            raise ValueError("Maintenance thread belongs to a different wiki")
        if not snapshot.next:
            raise ValueError("Maintenance thread is already completed")

        result = await graph.ainvoke(
            Command(resume={"decision": decision, "selected_ids": list(selected_ids or [])}),
            config=config,
        )
    return _format_output(thread_id, result)
