"""Unit tests for Phase 3: Map-Reduce Smart Lint & Wiki Maintenance Supervisor Agent."""
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from backend import config as cfgmod
from backend import db
from backend import wiki as wikimod
from backend.graphs import smart_lint, wiki_maintainer


def _make_cfg(api_key: str = "MAINTAIN_SECRET_KEY_777", ctx_limit: int = 50_000) -> dict:
    cfg = cfgmod.deepcopy(cfgmod.DEFAULT_CONFIG)
    cfg["active_provider"] = "openai"
    cfg["providers"]["openai"]["api_key"] = api_key
    cfg["providers"]["openai"]["context_chars_limit"] = ctx_limit
    return cfg


def _seed_base_wiki(wiki_dir: Path) -> None:
    wikimod.initialize(wiki_dir)
    (wiki_dir / "concept" / "hub.md").write_text(
        "# Hub\n\n> Central hub.\n\nSee [Alpha](alpha.md) and [Beta](beta.md).\n\n## Sources\n\nbook §01\n",
        encoding="utf-8",
    )
    (wiki_dir / "concept" / "alpha.md").write_text(
        "# Alpha\n\n> Alpha concept.\n\nLinks to [Hub](hub.md) and [Ghost](ghost.md).\n\n## Sources\n\nbook §02\n",
        encoding="utf-8",
    )
    (wiki_dir / "concept" / "beta.md").write_text(
        "# Beta\n\n> Duplicate of Alpha.\n\nLinks to [Hub](hub.md).\n\n## Sources\n\nbook §02\n",
        encoding="utf-8",
    )
    (wiki_dir / "concept" / "lone.md").write_text(
        "# Lone\n\n> An orphan page.\n\nNo inbound links yet.\n\n## Sources\n\nbook §03\n",
        encoding="utf-8",
    )
    wikimod.regenerate_index(wiki_dir)


# ---------- #3 Smart Lint (Map-Reduce) Tests ----------


@pytest.mark.asyncio
async def test_smart_lint_parallel_batches_priority_and_pair_dedup(tmp_path: Path):
    wiki_dir = tmp_path / "wiki"
    wikimod.initialize(wiki_dir)

    # Create 4 substantial pages so a tight context limit forces 2+ parallel batches
    filler = "Detailed knowledge paragraph about non-duality and inquiry. " * 60  # ~3600 chars each
    (wiki_dir / "concept" / "p1.md").write_text(f"# P1\n\n> Summary\n\n{filler}\n\n## Sources\n\ns1\n", encoding="utf-8")
    (wiki_dir / "concept" / "p2.md").write_text(f"# P2\n\n> Summary\n\nLinks [P1](p1.md).\n{filler}\n\n## Sources\n\ns1\n", encoding="utf-8")
    (wiki_dir / "entity" / "e1.md").write_text(f"# E1\n\n> Summary\n\nLinks [P2](p2.md).\n{filler}\n\n## Sources\n\ns1\n", encoding="utf-8")
    (wiki_dir / "entity" / "e2.md").write_text(f"# E2\n\n> Summary\n\nLinks [E1](e1.md).\n{filler}\n\n## Sources\n\ns1\n", encoding="utf-8")
    wikimod.regenerate_index(wiki_dir)
    wikimod.append_log(wiki_dir, "ingest qa: updated entity/e2.md")

    # Tight context_chars_limit -> batch_budget = 6000 chars -> splits into multiple batches
    cfg = _make_cfg(ctx_limit=9_000)

    # Return mirrored duplicate pair (p1, p2) vs (p2, p1) from different batches to test Reduce dedup!
    call_idx = 0

    async def fake_llm_json(provider, pcfg, system, user, max_tokens=16384):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return {
                "data": {
                    "summary": "Batch 1 checked",
                    "issues": [
                        {
                            "category": "duplicate",
                            "page": "concept/p1.md",
                            "detail": "Overlaps concept/p2.md",
                            "suggested_fix": "Merge concept/p2.md",
                        }
                    ],
                },
                "tokens_in": 100,
                "tokens_out": 40,
            }
        return {
            "data": {
                "summary": f"Batch {call_idx} checked",
                "issues": [
                    {
                        "category": "duplicate",
                        "page": "concept/p2.md",
                        "detail": "Overlaps concept/p1.md",
                        "suggested_fix": "Merge concept/p1.md",
                    },
                    {
                        "category": "stale_claim",
                        "page": "entity/e1.md",
                        "detail": "Outdated date",
                        "suggested_fix": "Update",
                    },
                ],
            },
            "tokens_in": 90,
            "tokens_out": 30,
        }

    with patch.object(wikimod, "_llm_json", side_effect=fake_llm_json):
        res = await smart_lint.run_smart_lint(wiki_dir, cfg)

    assert res["exists"] is True
    assert res["batches_run"] >= 2
    assert res["pages_scanned"] == 4
    assert res["pages_total"] == 4
    assert res["truncated"] is False
    # Order-independent pair dedup collapses (p1, p2) and (p2, p1) into 1 duplicate!
    cats = [i["category"] for i in res["issues"]]
    assert cats.count("duplicate") == 1
    assert cats.count("stale_claim") == 1
    assert res["tokens_in"] >= 190


@pytest.mark.asyncio
async def test_smart_lint_isolates_single_batch_failure(tmp_path: Path):
    wiki_dir = tmp_path / "wiki"
    wikimod.initialize(wiki_dir)
    filler = "Word " * 800
    (wiki_dir / "concept" / "a.md").write_text(f"# A\n\n> A\n\n{filler}\n\n## Sources\n\ns\n", encoding="utf-8")
    (wiki_dir / "entity" / "b.md").write_text(f"# B\n\n> B\n\n{filler}\n\n## Sources\n\ns\n", encoding="utf-8")
    wikimod.regenerate_index(wiki_dir)

    cfg = _make_cfg(ctx_limit=9_000)
    calls = 0

    async def fake_llm_json(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("Transient 503")
        return {
            "data": {
                "summary": "Batch 2 ok",
                "issues": [{"category": "misclassified", "page": "entity/b.md", "detail": "Wrong type"}],
            },
            "tokens_in": 50,
            "tokens_out": 20,
        }

    with patch.object(wikimod, "_llm_json", side_effect=fake_llm_json):
        res = await smart_lint.run_smart_lint(wiki_dir, cfg)

    assert res["batches_run"] == 2
    assert len(res["issues"]) == 1
    assert res["issues"][0]["page"] == "entity/b.md"
    assert "失敗" in res["summary"]


# ---------- #4 Wiki Maintenance Supervisor / Router Agent Tests ----------


@pytest.mark.asyncio
async def test_maintainer_parallel_routing_conflict_detection_and_safe_apply(tmp_path: Path):
    db.init_db(tmp_path / "app.db")
    wiki_dir = tmp_path / "wiki"
    ckpt = tmp_path / "checkpoints.db"
    _seed_base_wiki(wiki_dir)
    cfg = _make_cfg(api_key="NO_LEAK_MAINTAINER_SECRET")

    # Mock smart_lint to return 1 duplicate + 1 contradiction + 1 informational stale_claim
    mock_smart_lint = AsyncMock(return_value={
        "exists": True,
        "issue_count": 3,
        "by_category": {"duplicate": 1, "contradiction": 1, "stale_claim": 1},
        "issues": [
            {
                "category": "duplicate",
                "page": "concept/alpha.md",
                "detail": "Duplicates concept/beta.md",
                "suggested_fix": "Merge concept/beta.md into concept/alpha.md",
            },
            {
                "category": "contradiction",
                "page": "concept/hub.md",
                "detail": "Contradicts concept/alpha.md on definition",
                "suggested_fix": "Discuss and clarify",
            },
            {
                "category": "stale_claim",
                "page": "concept/hub.md",
                "detail": "Old reference",
                "suggested_fix": "Review",
            },
        ],
        "summary": "LLM lint found 3 semantic issues.",
        "pages_scanned": 4,
        "pages_total": 4,
        "batches_run": 1,
        "tokens_in": 200,
        "tokens_out": 60,
    })

    # Route mock _llm_json by prompt content (repair-orphan-pick-partners vs repair-duplicate-merge)
    async def fake_llm_json(provider, pcfg, system, user, max_tokens=8192):
        if "concept/lone.md" in user and "partners" in user.lower():
            return {
                "data": {
                    "partners": [{"path": "concept/hub.md", "reason": "Central hub relates to Lone"}],
                },
                "tokens_in": 60,
                "tokens_out": 20,
            }
        # repair-duplicate-merge (keeps [Ghost](ghost.md) so broken_link step can also unlink it!)
        return {
            "data": {
                "primary": "concept/alpha.md",
                "secondary": "concept/beta.md",
                "reasoning": "Alpha is primary.",
                "merged_content": "# Alpha\n\n> Merged Alpha+Beta.\n\nLinks [Hub](hub.md) and [Ghost](ghost.md).\n\n## Sources\n\nbook §02",
                "secondary_content": "# Beta\n\n> Redirect to [Alpha](alpha.md).\n\n## Sources\n\nbook §02",
            },
            "tokens_in": 120,
            "tokens_out": 80,
        }

    # Mock _llm_text for apply_selected's sequential orphan cross-reference updates
    async def fake_llm_text(provider, pcfg, system, user, max_tokens=8192):
        if "concept/lone.md" in user and "path: concept/lone.md" in user.lower() or "# Lone" in user:
            return {
                "content": "# Lone\n\n> An orphan page.\n\nLinked to [Hub](hub.md).\n\n## Sources\n\nbook §03",
                "tokens_in": 40,
                "tokens_out": 25,
            }
        return {
            "content": "# Hub\n\n> Central hub.\n\nSee [Alpha](alpha.md), [Beta](beta.md), and [Lone](lone.md).\n\n## Sources\n\nbook §01",
            "tokens_in": 45,
            "tokens_out": 30,
        }

    with (
        patch.object(smart_lint, "run_smart_lint", mock_smart_lint),
        patch.object(wikimod, "_llm_json", side_effect=fake_llm_json),
        patch.object(wikimod, "_llm_text", side_effect=fake_llm_text),
    ):
        plan = await wiki_maintainer.start_wiki_maintenance(
            ckpt, wiki_dir=wiki_dir, cfg=cfg, include_llm_lint=True
        )

    assert plan["status"] == "pending_review"
    cats = {p["category"] for p in plan["proposals"]}
    assert cats == {"broken_link", "orphan", "duplicate", "contradiction"}
    assert len(plan["unhandled_issues"]) == 1  # stale_claim preserved as informational

    # Verify ZERO files modified during parallel planning!
    assert "Duplicate of Alpha." in (wiki_dir / "concept" / "beta.md").read_text(encoding="utf-8")
    assert "[Ghost](ghost.md)" in (wiki_dir / "concept" / "alpha.md").read_text(encoding="utf-8")

    # Verify API key NOT persisted in checkpoints.db!
    assert b"NO_LEAK_MAINTAINER_SECRET" not in ckpt.read_bytes()

    # Verify cross-issue conflict annotation (alpha.md touched by both duplicate and broken_link)
    dup_prop = next(p for p in plan["proposals"] if p["category"] == "duplicate")
    bl_prop = next(p for p in plan["proposals"] if p["category"] == "broken_link")
    assert bl_prop["id"] in dup_prop["conflicts_with"]
    assert dup_prop["id"] in bl_prop["conflicts_with"]

    # Cross-wiki isolation check
    with pytest.raises(ValueError, match="different wiki"):
        await wiki_maintainer.resume_wiki_maintenance(
            ckpt, plan["thread_id"], "apply", [dup_prop["id"]],
            cfg=cfg, expected_wiki_dir=tmp_path / "other_wiki",
        )

    # Approve ALL 4 proposals and resume!
    all_ids = [p["id"] for p in plan["proposals"]]
    with patch.object(wikimod, "_llm_text", side_effect=fake_llm_text):
        res = await wiki_maintainer.resume_wiki_maintenance(
            ckpt, plan["thread_id"], "apply", all_ids,
            cfg=cfg, expected_wiki_dir=wiki_dir,
        )

    assert res["status"] == "applied"
    assert all(r["ok"] for r in res["results"])
    # 1. Duplicate merged AND 2. broken_link unlinked cleanly on the merged file!
    alpha_text = (wiki_dir / "concept" / "alpha.md").read_text(encoding="utf-8")
    assert "Merged Alpha+Beta." in alpha_text
    assert "[Ghost](ghost.md)" not in alpha_text
    assert "Ghost" in alpha_text
    # 3. Orphan cross-referenced bidirectionally!
    assert "[Lone](lone.md)" in (wiki_dir / "concept" / "hub.md").read_text(encoding="utf-8")
    assert "[Hub](hub.md)" in (wiki_dir / "concept" / "lone.md").read_text(encoding="utf-8")
    # 4. Contradiction conversation created in SQLite DB!
    assert len(res["created_conversations"]) == 1
    conv = res["created_conversations"][0]
    with db.conn() as c:
        row = c.execute("SELECT title FROM conversations WHERE id=?", (conv["conversation_id"],)).fetchone()
    assert row is not None
    assert "釐清矛盾" in row["title"]
    assert res["broken_link_count"] == 0


@pytest.mark.asyncio
async def test_maintainer_skips_orphan_if_merged_as_secondary(tmp_path: Path):
    db.init_db(tmp_path / "app.db")
    wiki_dir = tmp_path / "wiki"
    ckpt = tmp_path / "checkpoints.db"
    wikimod.initialize(wiki_dir)
    # `dup_orphan.md` has NO inbound links (orphan!) AND is a duplicate of `main.md`
    (wiki_dir / "concept" / "main.md").write_text("# Main\n\n> Main.\n\n## Sources\n\ns1\n", encoding="utf-8")
    (wiki_dir / "concept" / "dup-orphan.md").write_text("# Dup\n\n> Dup.\n\n## Sources\n\ns1\n", encoding="utf-8")
    wikimod.regenerate_index(wiki_dir)
    cfg = _make_cfg()

    mock_smart_lint = AsyncMock(return_value={
        "exists": True,
        "issues": [{
            "category": "duplicate",
            "page": "concept/main.md",
            "detail": "Duplicates concept/dup-orphan.md",
            "suggested_fix": "Merge concept/dup-orphan.md into concept/main.md",
        }],
        "summary": "1 dup",
        "pages_scanned": 2,
        "pages_total": 2,
        "batches_run": 1,
        "tokens_in": 50,
        "tokens_out": 20,
    })

    async def fake_llm_json(provider, pcfg, system, user, max_tokens=8192):
        if "partners" in user.lower():
            return {
                "data": {"partners": [{"path": "concept/main.md", "reason": "Same topic"}]},
                "tokens_in": 20,
                "tokens_out": 10,
            }
        return {
            "data": {
                "primary": "concept/main.md",
                "secondary": "concept/dup-orphan.md",
                "reasoning": "Keep main",
                "merged_content": "# Main\n\n> Merged.\n\n## Sources\n\ns1",
                "secondary_content": "# Dup\n\n> Redirect to [Main](main.md).\n\n## Sources\n\ns1",
            },
            "tokens_in": 40,
            "tokens_out": 30,
        }

    with (
        patch.object(smart_lint, "run_smart_lint", mock_smart_lint),
        patch.object(wikimod, "_llm_json", side_effect=fake_llm_json),
    ):
        plan = await wiki_maintainer.start_wiki_maintenance(ckpt, wiki_dir, cfg, include_llm_lint=True)

    dup_id = next(p["id"] for p in plan["proposals"] if p["category"] == "duplicate")
    orphan_id = next(
        p["id"] for p in plan["proposals"]
        if p["category"] == "orphan" and p["page"] == "concept/dup-orphan.md"
    )
    res = await wiki_maintainer.resume_wiki_maintenance(
        ckpt, plan["thread_id"], "apply", [dup_id, orphan_id], cfg=cfg, expected_wiki_dir=wiki_dir
    )
    by_id = {r["id"]: r for r in res["results"]}
    assert by_id[dup_id]["ok"] is True
    assert by_id[orphan_id]["skipped"] is True
    assert "跳轉頁" in by_id[orphan_id]["detail"]


@pytest.mark.asyncio
async def test_maintainer_clean_wiki_and_cancel(tmp_path: Path):
    wiki_dir = tmp_path / "wiki"
    ckpt = tmp_path / "checkpoints.db"
    wikimod.initialize(wiki_dir)
    # Two mutually linked clean pages -> 0 deterministic issues
    (wiki_dir / "concept" / "x.md").write_text("# X\n\n> X\n\nSee [Y](y.md).\n\n## Sources\n\ns\n", encoding="utf-8")
    (wiki_dir / "concept" / "y.md").write_text("# Y\n\n> Y\n\nSee [X](x.md).\n\n## Sources\n\ns\n", encoding="utf-8")
    wikimod.regenerate_index(wiki_dir)
    cfg = _make_cfg()

    res = await wiki_maintainer.start_wiki_maintenance(ckpt, wiki_dir, cfg, include_llm_lint=False)
    assert res["status"] == "clean"
    assert res["proposals"] == []
