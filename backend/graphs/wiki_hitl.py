"""Human-in-the-Loop (HITL) LangGraph for Wiki Ingest & Duplicate Repair.

Graph topology:
    START ─► plan_and_draft ─► human_review (interrupt if not auto_apply)
                   ▲                 │
                   │  (replan + feedback)
                   └─────────────────┤
                                     ├─ (approve) ─► apply_changes ─► END
                                     └─ (cancel)  ─► END

Design invariants:
- Uses `AsyncSqliteSaver` (`data/checkpoints.db`) so interrupted plans survive
  server restarts and support multi-turn human feedback loops via `Command(resume=...)`.
- NEVER stores `cfg` (which contains provider API keys) inside graph state /
  checkpoints; `cfg` is passed at runtime via `RunnableConfig["configurable"]["cfg"]`
  so secrets stay out of `checkpoints.db` and replans always pick up fresh settings.
- Performs an optimistic staleness check inside the per-wiki lock before writing
  so a long-paused draft cannot silently clobber newer edits on disk.
"""
from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Any, Literal, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .. import wiki as wikimod
from .checkpointer import open_checkpointer


class WikiHitlState(TypedDict, total=False):
    # --- Inputs (NO secrets / cfg stored here!) ---
    kind: Literal["ingest_qa", "duplicate_merge"]
    wiki_dir: str
    auto_apply: bool
    # For ingest_qa
    question: str
    answer: str
    # For duplicate_merge
    issue: dict

    # --- Replan feedback loop ---
    feedback: str
    attempt: int

    # --- Proposed changes (read-only until apply_changes) ---
    reasoning: str
    log_entry: str
    primary: str
    secondary: str
    # [{"path": str, "role": "create"|"update"|"primary"|"secondary", "before": str, "after": str}]
    actions: list[dict[str, str]]

    # --- Human decision ---
    decision: Literal["approve", "replan", "cancel"]

    # --- Outputs & accounting ---
    applied: list[dict[str, str]]
    broken_link_count: int
    broken_links: list[dict[str, str]]
    status: Literal["applied", "cancelled", "empty"]
    tokens_in: int
    tokens_out: int


def _summarize_previous_draft(
    previous_actions: list[dict[str, str]],
    previous_reasoning: str,
) -> str:
    """Build a compact summary of the prior draft so replanning understands user feedback."""
    if not previous_actions and not previous_reasoning:
        return ""
    lines = []
    if previous_reasoning:
        lines.append(f"Previous reasoning: {previous_reasoning}")
    if previous_actions:
        lines.append("Previous proposed operations:")
        for act in previous_actions:
            preview = (act.get("after") or "").strip().splitlines()
            first_line = preview[0] if preview else ""
            lines.append(f"- {act.get('role', 'update')} `{act.get('path', '')}` ({first_line[:80]})")
    return "\n".join(lines)


async def _draft_ingest_qa(
    wiki_dir: Path,
    question: str,
    answer: str,
    cfg: dict,
    feedback: str,
    previous_summary: str = "",
) -> dict[str, Any]:
    """Run ingest-plan + create/update prompts in memory WITHOUT writing to disk."""
    wikimod.initialize(wiki_dir)
    new_content = wikimod._format_qa(question, answer)

    provider = cfg["active_provider"]
    pcfg = cfg["providers"][provider]
    tokens_in = 0
    tokens_out = 0

    skill_md = (wiki_dir / "SKILL.md").read_text(encoding="utf-8")
    index_md = (wiki_dir / "index.md").read_text(encoding="utf-8")

    plan_prompt = wikimod._render(
        wikimod._load_prompt("ingest-plan"),
        wiki_skill_md=skill_md,
        index_md=index_md,
        ingest_type="qa",
        new_content=new_content,
    )
    if feedback or previous_summary:
        parts = ["\n\n---\n### Revision Context"]
        if previous_summary:
            parts.append(previous_summary)
        if feedback:
            parts.append(f"Human Reviewer Feedback:\n{feedback}")
        parts.append("Please revise the plan and operations accordingly.")
        plan_prompt += "\n\n".join(parts)

    plan_res = await wikimod._llm_json(provider, pcfg, system="", user=plan_prompt)
    tokens_in += plan_res.get("tokens_in", 0)
    tokens_out += plan_res.get("tokens_out", 0)
    plan = plan_res["data"]

    operations = plan.get("operations", []) or []
    existing_pages = wikimod.list_pages(wiki_dir)
    actions: list[dict[str, str]] = []
    seen_paths: dict[str, int] = {}  # rel_path -> index in actions (prevents duplicate-target overwrite)
    reasons: list[str] = []

    for op in operations:
        action = op.get("action")
        if action == "create":
            t = op.get("type")
            slug = op.get("slug")
            if t not in wikimod.PAGE_TYPES or not slug:
                continue
            slug = re.sub(r"[^a-z0-9\-]", "-", slug.lower()).strip("-")
            if not slug:
                continue
            rel = f"{t}/{slug}.md"
            if (wiki_dir / rel).exists() or rel in seen_paths:
                op = {
                    **op,
                    "action": "update",
                    "path": rel,
                    "reason": op.get("reason", ""),
                    "change_brief": op.get("content_brief", ""),
                }
                action = "update"
            else:
                related = wikimod._select_related_pages(existing_pages, op.get("content_brief", ""))
                create_prompt = wikimod._render(
                    wikimod._load_prompt("ingest-apply-create"),
                    wiki_skill_md=skill_md,
                    type=t,
                    slug=slug,
                    title=op.get("title", slug),
                    reason=op.get("reason", ""),
                    content_brief=op.get("content_brief", ""),
                    related_pages=related,
                    new_content=new_content,
                )
                if feedback:
                    create_prompt += f"\n\n### Human Feedback\n{feedback}"
                res = await wikimod._llm_text(provider, pcfg, system="", user=create_prompt)
                tokens_in += res.get("tokens_in", 0)
                tokens_out += res.get("tokens_out", 0)
                proposed = res["content"].strip() + "\n"
                seen_paths[rel] = len(actions)
                actions.append({
                    "path": rel,
                    "role": "create",
                    "before": "",
                    "after": proposed,
                })
                if op.get("reason"):
                    reasons.append(f"create {rel}: {op['reason']}")

        if action == "update":
            rel = op.get("path", "")
            try:
                p = wikimod._safe_rel_path(rel)
            except ValueError:
                continue
            full = wiki_dir / p
            if rel in seen_paths:
                # Chain update onto the already-drafted in-memory version
                cur = actions[seen_paths[rel]]["after"]
            elif full.exists():
                cur = full.read_text(encoding="utf-8")
            else:
                continue
            related = wikimod._select_related_pages(
                existing_pages, op.get("change_brief", ""), exclude=rel
            )
            update_prompt = wikimod._render(
                wikimod._load_prompt("ingest-apply-update"),
                wiki_skill_md=skill_md,
                path=rel,
                reason=op.get("reason", ""),
                change_brief=op.get("change_brief", ""),
                current_content=cur,
                related_pages=related,
                new_content=new_content,
            )
            if feedback:
                update_prompt += f"\n\n### Human Feedback\n{feedback}"
            res = await wikimod._llm_text(provider, pcfg, system="", user=update_prompt)
            tokens_in += res.get("tokens_in", 0)
            tokens_out += res.get("tokens_out", 0)
            proposed = res["content"].strip() + "\n"
            if rel in seen_paths:
                actions[seen_paths[rel]]["after"] = proposed
            else:
                seen_paths[rel] = len(actions)
                actions.append({
                    "path": rel,
                    "role": "update",
                    "before": cur,
                    "after": proposed,
                })
            if op.get("reason"):
                reasons.append(f"update {rel}: {op['reason']}")

    reasoning = (plan.get("reasoning") or "").strip() or "；".join(reasons)
    return {
        "reasoning": reasoning,
        "log_entry": (plan.get("log_entry") or "").strip(),
        "primary": "",
        "secondary": "",
        "actions": actions,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
    }


async def _draft_duplicate_merge(
    wiki_dir: Path,
    issue: dict,
    cfg: dict,
    feedback: str,
    previous_summary: str = "",
) -> dict[str, Any]:
    """Run repair-duplicate-merge prompt in memory WITHOUT writing to disk."""
    issue = issue or {}
    page_a = (issue.get("page") or "").strip()
    if not page_a:
        raise ValueError("issue.page required")
    detail = (issue.get("detail") or "").strip()
    suggested_fix = (issue.get("suggested_fix") or "").strip()
    page_b = wikimod._detect_other_page_in_text(
        wiki_dir, page_a, f"{detail}\n{suggested_fix}"
    )
    if not page_b:
        raise ValueError(
            "could not locate the second duplicate page; lint detail must "
            "reference its path explicitly"
        )

    pa = wikimod._safe_rel_path(page_a)
    pb = wikimod._safe_rel_path(page_b)
    fa = wiki_dir / pa
    fb = wiki_dir / pb
    if not fa.exists():
        raise FileNotFoundError(page_a)
    if not fb.exists():
        raise FileNotFoundError(page_b)

    content_a = fa.read_text(encoding="utf-8")
    content_b = fb.read_text(encoding="utf-8")
    skill_md = (wiki_dir / "SKILL.md").read_text(encoding="utf-8")
    ctx_lines = []
    if detail:
        ctx_lines.append(f"detail: {detail}")
    if suggested_fix:
        ctx_lines.append(f"suggested_fix: {suggested_fix}")
    if previous_summary:
        ctx_lines.append(previous_summary)
    if feedback:
        ctx_lines.append(f"human_feedback: {feedback}")
    lint_context = "\n".join(ctx_lines) or "(none)"

    prompt = wikimod._render(
        wikimod._load_prompt("repair-duplicate-merge"),
        wiki_skill_md=skill_md,
        path_a=page_a,
        content_a=content_a,
        path_b=page_b,
        content_b=content_b,
        lint_context=lint_context,
    )

    provider = cfg["active_provider"]
    pcfg = cfg["providers"][provider]
    res = await wikimod._llm_json(
        provider, pcfg, system="", user=prompt, max_tokens=8192
    )
    data = res["data"]

    primary = wikimod._strip_autolinks((data.get("primary") or "").strip())
    secondary = wikimod._strip_autolinks((data.get("secondary") or "").strip())
    if {primary, secondary} != {page_a, page_b}:
        raise ValueError(
            f"LLM picked invalid primary/secondary: "
            f"{primary!r} / {secondary!r} (expected {page_a!r} or {page_b!r})"
        )
    merged_content = (data.get("merged_content") or "").strip()
    secondary_content = (data.get("secondary_content") or "").strip()
    if not merged_content or not secondary_content:
        raise ValueError(
            "LLM did not produce both merged_content and secondary_content"
        )
    merged_content += "\n"
    secondary_content += "\n"

    primary_full = wiki_dir / wikimod._safe_rel_path(primary)
    secondary_full = wiki_dir / wikimod._safe_rel_path(secondary)
    actions = [
        {
            "path": primary,
            "role": "primary",
            "before": primary_full.read_text(encoding="utf-8"),
            "after": merged_content,
        },
        {
            "path": secondary,
            "role": "secondary",
            "before": secondary_full.read_text(encoding="utf-8"),
            "after": secondary_content,
        },
    ]

    return {
        "reasoning": (data.get("reasoning") or "").strip(),
        "log_entry": "",
        "primary": primary,
        "secondary": secondary,
        "actions": actions,
        "tokens_in": res.get("tokens_in", 0),
        "tokens_out": res.get("tokens_out", 0),
    }


# ---------- Graph Nodes ----------


async def plan_and_draft(state: WikiHitlState, config: RunnableConfig) -> dict[str, Any]:
    """Node 1: Draft proposed Wiki edits without touching files on disk."""
    cfg = (config.get("configurable") or {}).get("cfg")
    if not isinstance(cfg, dict):
        raise ValueError("Runtime config missing 'cfg'")

    wiki_dir = Path(state["wiki_dir"])
    kind = state["kind"]
    feedback = (state.get("feedback") or "").strip()
    attempt = state.get("attempt", 0) + 1
    prev_summary = (
        _summarize_previous_draft(state.get("actions") or [], state.get("reasoning", ""))
        if attempt >= 2
        else ""
    )

    if kind == "ingest_qa":
        draft = await _draft_ingest_qa(
            wiki_dir,
            state.get("question", ""),
            state.get("answer", ""),
            cfg,
            feedback,
            previous_summary=prev_summary,
        )
    elif kind == "duplicate_merge":
        draft = await _draft_duplicate_merge(
            wiki_dir,
            state.get("issue") or {},
            cfg,
            feedback,
            previous_summary=prev_summary,
        )
    else:
        raise ValueError(f"Unsupported HITL kind: {kind}")

    return {
        "attempt": attempt,
        "reasoning": draft["reasoning"],
        "log_entry": draft.get("log_entry", ""),
        "primary": draft["primary"],
        "secondary": draft["secondary"],
        "actions": draft["actions"],
        "tokens_in": state.get("tokens_in", 0) + draft["tokens_in"],
        "tokens_out": state.get("tokens_out", 0) + draft["tokens_out"],
    }


async def human_review(state: WikiHitlState) -> dict[str, Any]:
    """Node 2: Pause via `interrupt()` for human Diff review (unless auto_apply)."""
    actions = state.get("actions") or []
    if not actions:
        return {"decision": "cancel", "status": "empty"}

    if state.get("auto_apply"):
        return {"decision": "approve"}

    payload = {
        "kind": state["kind"],
        "attempt": state.get("attempt", 1),
        "reasoning": state.get("reasoning", ""),
        "primary": state.get("primary", ""),
        "secondary": state.get("secondary", ""),
        "actions": actions,
        "tokens_in": state.get("tokens_in", 0),
        "tokens_out": state.get("tokens_out", 0),
    }
    response = interrupt(payload)

    if isinstance(response, dict):
        decision = response.get("decision", "cancel")
        feedback = str(response.get("feedback") or "").strip()
    else:
        decision = str(response or "cancel")
        feedback = ""

    if decision not in ("approve", "replan", "cancel"):
        decision = "cancel"

    updates: dict[str, Any] = {"decision": decision, "feedback": feedback}
    if decision == "cancel":
        updates["status"] = "cancelled"
    return updates


async def apply_changes(state: WikiHitlState) -> dict[str, Any]:
    """Node 3: Verify no stale conflicts, snapshot to log.md, write pages, scan broken links."""
    wiki_dir = Path(state["wiki_dir"])
    actions = state.get("actions") or []
    kind = state["kind"]

    applied: list[dict[str, str]] = []
    async with wikimod._lock_for(wiki_dir):
        # Optimistic concurrency / staleness check before mutating disk
        stale_paths: list[str] = []
        for act in actions:
            p = wikimod._safe_rel_path(act["path"])
            full = wiki_dir / p
            expected_before = act.get("before", "")
            if act.get("role") == "create":
                if full.exists():
                    stale_paths.append(act["path"])
            else:
                if not full.exists() or full.read_text(encoding="utf-8") != expected_before:
                    stale_paths.append(act["path"])
        if stale_paths:
            joined = ", ".join(stale_paths)
            raise ValueError(
                f"頁面已在預覽後被外部修改（{joined}），請點「🔄 重新生成」取得最新 Diff。"
            )

        # Snapshot existing target pages before writing for manual rollback
        snapshot_parts = [f"apply HITL plan ({kind}) — snapshot:"]
        has_snapshot = False
        for act in actions:
            p = wikimod._safe_rel_path(act["path"])
            full = wiki_dir / p
            if full.exists():
                has_snapshot = True
                snapshot_parts.append(
                    f"--- BEFORE {act['path']} ---\n"
                    f"{full.read_text(encoding='utf-8')}\n"
                    f"--- END BEFORE ---"
                )
        if has_snapshot:
            wikimod.append_log(wiki_dir, "\n".join(snapshot_parts))

        for act in actions:
            wikimod._write_page(wiki_dir, act["path"], act["after"])
            op_action = "create" if act.get("role") == "create" else "update"
            applied.append({"action": op_action, "path": act["path"]})

        wikimod.regenerate_index(wiki_dir)
        if kind == "duplicate_merge":
            wikimod.append_log(
                wiki_dir,
                f"apply HITL duplicate_merge: primary={state.get('primary')} secondary={state.get('secondary')}",
            )
        else:
            q_tag = (state.get("question") or "")[:60]
            log_line = state.get("log_entry") or (
                f"ingest qa tag={q_tag!r} applied={len(applied)}"
            )
            wikimod.append_log(wiki_dir, log_line)

        broken_after = wikimod.find_broken_links(wiki_dir)
        if broken_after:
            sample = broken_after[0]
            wikimod.append_log(
                wiki_dir,
                f"⚠ broken links: {len(broken_after)} "
                f"(e.g. {sample['from']} → {sample['to']})",
            )

    return {
        "applied": applied,
        "broken_link_count": len(broken_after),
        "broken_links": broken_after[:20],
        "status": "applied",
    }


def _route_after_review(state: WikiHitlState) -> Literal["apply_changes", "plan_and_draft", "__end__"]:
    decision = state.get("decision", "cancel")
    if decision == "approve":
        return "apply_changes"
    if decision == "replan":
        return "plan_and_draft"
    return END


def _build_wiki_hitl_graph(checkpointer):
    builder = StateGraph(WikiHitlState)
    builder.add_node("plan_and_draft", plan_and_draft)
    builder.add_node("human_review", human_review)
    builder.add_node("apply_changes", apply_changes)

    builder.add_edge(START, "plan_and_draft")
    builder.add_edge("plan_and_draft", "human_review")
    builder.add_conditional_edges(
        "human_review",
        _route_after_review,
        {
            "apply_changes": "apply_changes",
            "plan_and_draft": "plan_and_draft",
            END: END,
        },
    )
    builder.add_edge("apply_changes", END)
    return builder.compile(checkpointer=checkpointer)


def _format_graph_output(thread_id: str, result: dict[str, Any]) -> dict[str, Any]:
    """Normalize LangGraph output (either interrupted for review or completed)."""
    interrupts = result.get("__interrupt__")
    if interrupts:
        payload = interrupts[0].value if hasattr(interrupts[0], "value") else interrupts[0]
        return {
            "status": "pending_review",
            "thread_id": thread_id,
            "plan_id": thread_id,  # alias for backward compatibility with repair modal
            **payload,
        }
    applied = result.get("applied") or []
    return {
        "ok": True,
        "status": result.get("status", "applied"),
        "thread_id": thread_id,
        "plan_id": thread_id,
        "applied": applied,
        "operations": applied,
        "broken_link_count": result.get("broken_link_count", 0),
        "broken_links": result.get("broken_links", []),
        "tokens_in": result.get("tokens_in", 0),
        "tokens_out": result.get("tokens_out", 0),
    }


async def start_wiki_hitl(
    checkpoints_path: Path,
    kind: Literal["ingest_qa", "duplicate_merge"],
    wiki_dir: Path,
    cfg: dict,
    *,
    question: str = "",
    answer: str = "",
    issue: dict | None = None,
    auto_apply: bool = False,
) -> dict[str, Any]:
    """Start a new HITL Wiki workflow thread."""
    thread_id = f"wiki-{kind}-{secrets.token_urlsafe(8)}"
    # Pass `cfg` via configurable (runtime-only, NOT persisted into checkpoints.db)
    config: RunnableConfig = {"configurable": {"thread_id": thread_id, "cfg": cfg}}
    initial_state: WikiHitlState = {
        "kind": kind,
        "wiki_dir": str(wiki_dir),
        "auto_apply": auto_apply,
        "question": question,
        "answer": answer,
        "issue": issue or {},
        "feedback": "",
        "attempt": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "applied": [],
    }
    async with open_checkpointer(checkpoints_path) as saver:
        graph = _build_wiki_hitl_graph(saver)
        result = await graph.ainvoke(initial_state, config=config)
    return _format_graph_output(thread_id, result)


async def resume_wiki_hitl(
    checkpoints_path: Path,
    thread_id: str,
    decision: Literal["approve", "replan", "cancel"],
    feedback: str = "",
    *,
    cfg: dict | None = None,
    expected_wiki_dir: Path | None = None,
) -> dict[str, Any]:
    """Resume an interrupted HITL Wiki workflow with approve / replan / cancel."""
    if not thread_id or len(thread_id) > 128:
        raise ValueError("Invalid thread_id")
    if decision not in ("approve", "replan", "cancel"):
        raise ValueError(f"Invalid decision: {decision}")

    configurable: dict[str, Any] = {"thread_id": thread_id}
    if cfg is not None:
        configurable["cfg"] = cfg
    config: RunnableConfig = {"configurable": configurable}

    async with open_checkpointer(checkpoints_path) as saver:
        graph = _build_wiki_hitl_graph(saver)
        snapshot = await graph.aget_state(config)
        if not snapshot or not snapshot.values:
            raise ValueError("HITL thread not found")
        if expected_wiki_dir is not None and snapshot.values.get("wiki_dir") != str(expected_wiki_dir):
            raise ValueError("HITL thread belongs to a different wiki")
        if not snapshot.next:
            raise ValueError("HITL thread is already completed")

        # Recovery path: if an earlier `replan` crashed inside `plan_and_draft`
        # (e.g. transient LLM 503), the checkpoint stopped BEFORE `plan_and_draft`
        # rather than at `human_review`'s interrupt. Handle replan/cancel cleanly.
        if "plan_and_draft" in snapshot.next:
            if decision == "cancel":
                await graph.aupdate_state(
                    config, {"decision": "cancel", "status": "cancelled"}, as_node="human_review"
                )
                return {
                    "ok": True,
                    "status": "cancelled",
                    "thread_id": thread_id,
                    "plan_id": thread_id,
                    "applied": [],
                    "operations": [],
                    "broken_link_count": 0,
                    "broken_links": [],
                    "tokens_in": snapshot.values.get("tokens_in", 0),
                    "tokens_out": snapshot.values.get("tokens_out", 0),
                }
            if decision == "replan":
                if feedback.strip():
                    await graph.aupdate_state(
                        config, {"feedback": feedback.strip()}, as_node="human_review"
                    )
                result = await graph.ainvoke(None, config=config)
                return _format_graph_output(thread_id, result)
            raise ValueError("前一次重新規劃未完成，請先點「🔄 重新生成」再套用。")

        # Recovery path: if `apply_changes` failed (e.g. stale conflict), let user replan/cancel
        if "apply_changes" in snapshot.next:
            if decision == "cancel":
                await graph.aupdate_state(
                    config, {"decision": "cancel", "status": "cancelled"}, as_node="human_review"
                )
                return {
                    "ok": True,
                    "status": "cancelled",
                    "thread_id": thread_id,
                    "plan_id": thread_id,
                    "applied": [],
                    "operations": [],
                    "broken_link_count": 0,
                    "broken_links": [],
                    "tokens_in": snapshot.values.get("tokens_in", 0),
                    "tokens_out": snapshot.values.get("tokens_out", 0),
                }
            if decision == "replan":
                await graph.aupdate_state(
                    config,
                    {"decision": "replan", "feedback": feedback.strip()},
                    as_node="human_review",
                )
                result = await graph.ainvoke(None, config=config)
                return _format_graph_output(thread_id, result)
            # Re-attempt apply_changes
            result = await graph.ainvoke(None, config=config)
            return _format_graph_output(thread_id, result)

        # Standard path: paused at `human_review`'s interrupt()
        result = await graph.ainvoke(
            Command(resume={"decision": decision, "feedback": feedback}),
            config=config,
        )
    return _format_graph_output(thread_id, result)
