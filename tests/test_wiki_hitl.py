"""Unit tests for Phase 2: LangGraph HITL Wiki Ingest & Duplicate Repair."""
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from backend import config as cfgmod
from backend import wiki as wikimod
from backend.graphs import wiki_hitl


def _make_cfg(api_key: str = "SECRET_API_KEY_999") -> dict:
    cfg = cfgmod.deepcopy(cfgmod.DEFAULT_CONFIG)
    cfg["active_provider"] = "openai"
    cfg["providers"]["openai"]["api_key"] = api_key
    return cfg


@pytest.mark.asyncio
async def test_ingest_qa_hitl_interrupt_then_approve_and_no_secret_in_ckpt(tmp_path: Path):
    wiki_dir = tmp_path / "wiki"
    ckpt = tmp_path / "checkpoints.db"
    cfg = _make_cfg(api_key="SUPER_SECRET_KEY_DO_NOT_PERSIST")

    mock_json = AsyncMock(return_value={
        "data": {
            "reasoning": "Create a new concept page for non-duality.",
            "log_entry": "ingest qa: added non-duality",
            "operations": [
                {
                    "action": "create",
                    "type": "concept",
                    "slug": "non-duality",
                    "title": "Non-Duality",
                    "reason": "Core concept from QA",
                    "content_brief": "Explain non-duality.",
                }
            ],
        },
        "tokens_in": 100,
        "tokens_out": 40,
    })
    mock_text = AsyncMock(return_value={
        "content": "# Non-Duality\n\n> Beyond subject and object. See [Ghost](ghost.md).\n\n## Sources\n\nQA\n",
        "tokens_in": 120,
        "tokens_out": 60,
    })

    with patch.object(wikimod, "_llm_json", mock_json), patch.object(wikimod, "_llm_text", mock_text):
        res = await wiki_hitl.start_wiki_hitl(
            ckpt,
            kind="ingest_qa",
            wiki_dir=wiki_dir,
            cfg=cfg,
            question="What is non-duality?",
            answer="Beyond subject and object.",
            auto_apply=False,
        )

    assert res["status"] == "pending_review"
    assert res["attempt"] == 1
    assert len(res["actions"]) == 1
    assert res["actions"][0]["path"] == "concept/non-duality.md"
    assert res["actions"][0]["role"] == "create"
    assert res["tokens_in"] == 220
    assert res["tokens_out"] == 100
    assert not (wiki_dir / "concept" / "non-duality.md").exists()

    # Security invariant: API key must NEVER be persisted in checkpoints.db!
    raw_ckpt_bytes = ckpt.read_bytes()
    assert b"SUPER_SECRET_KEY_DO_NOT_PERSIST" not in raw_ckpt_bytes

    # Cross-wiki isolation check
    with pytest.raises(ValueError, match="different wiki"):
        await wiki_hitl.resume_wiki_hitl(
            ckpt,
            thread_id=res["thread_id"],
            decision="approve",
            cfg=cfg,
            expected_wiki_dir=tmp_path / "other_wiki",
        )

    # Resume with approve (uses persisted SQLite checkpoint)
    applied = await wiki_hitl.resume_wiki_hitl(
        ckpt,
        thread_id=res["thread_id"],
        decision="approve",
        cfg=cfg,
        expected_wiki_dir=wiki_dir,
    )
    assert applied["ok"] is True
    assert applied["status"] == "applied"
    assert applied["applied"] == [{"action": "create", "path": "concept/non-duality.md"}]
    assert applied["broken_link_count"] == 1
    assert (wiki_dir / "concept" / "non-duality.md").exists()
    assert "concept/non-duality.md" in (wiki_dir / "index.md").read_text(encoding="utf-8")
    log_text = (wiki_dir / "log.md").read_text(encoding="utf-8")
    assert "ingest qa: added non-duality" in log_text
    assert "broken links: 1" in log_text

    # Resuming an already completed thread raises ValueError
    with pytest.raises(ValueError, match="already completed"):
        await wiki_hitl.resume_wiki_hitl(ckpt, thread_id=res["thread_id"], decision="approve", cfg=cfg)


@pytest.mark.asyncio
async def test_ingest_qa_hitl_replan_sees_previous_draft_and_feedback(tmp_path: Path):
    wiki_dir = tmp_path / "wiki"
    ckpt = tmp_path / "checkpoints.db"
    cfg = _make_cfg()

    plan_calls = [
        {
            "data": {
                "reasoning": "Draft 1 reasoning",
                "operations": [
                    {"action": "create", "type": "concept", "slug": "draft-one", "title": "Draft 1", "content_brief": "v1"}
                ],
            },
            "tokens_in": 50,
            "tokens_out": 20,
        },
        {
            "data": {
                "reasoning": "Draft 2 per feedback",
                "operations": [
                    {"action": "create", "type": "concept", "slug": "revised-slug", "title": "Revised", "content_brief": "v2"}
                ],
            },
            "tokens_in": 60,
            "tokens_out": 25,
        },
    ]
    text_calls = [
        {"content": "# Draft 1\n\n> v1\n", "tokens_in": 40, "tokens_out": 15},
        {"content": "# Revised\n\n> v2\n", "tokens_in": 45, "tokens_out": 20},
    ]

    mock_json = AsyncMock(side_effect=plan_calls)
    mock_text = AsyncMock(side_effect=text_calls)

    with patch.object(wikimod, "_llm_json", mock_json), patch.object(wikimod, "_llm_text", mock_text):
        r1 = await wiki_hitl.start_wiki_hitl(
            ckpt, kind="ingest_qa", wiki_dir=wiki_dir, cfg=cfg,
            question="Q", answer="A", auto_apply=False,
        )
        assert r1["status"] == "pending_review"
        assert r1["attempt"] == 1
        assert r1["actions"][0]["path"] == "concept/draft-one.md"

        r2 = await wiki_hitl.resume_wiki_hitl(
            ckpt, thread_id=r1["thread_id"], decision="replan",
            feedback="Please use slug revised-slug instead",
            cfg=cfg,
        )
        assert r2["status"] == "pending_review"
        assert r2["attempt"] == 2
        assert r2["actions"][0]["path"] == "concept/revised-slug.md"
        # Verify BOTH previous draft context and feedback were passed into attempt 2 prompt
        second_prompt = mock_json.call_args_list[1].kwargs["user"]
        assert "concept/draft-one.md" in second_prompt
        assert "Please use slug revised-slug instead" in second_prompt

        r3 = await wiki_hitl.resume_wiki_hitl(
            ckpt, thread_id=r1["thread_id"], decision="approve", cfg=cfg
        )
        assert r3["status"] == "applied"
        assert not (wiki_dir / "concept" / "draft-one.md").exists()
        assert (wiki_dir / "concept" / "revised-slug.md").exists()


@pytest.mark.asyncio
async def test_ingest_qa_hitl_cancel_and_auto_apply(tmp_path: Path):
    wiki_dir = tmp_path / "wiki"
    ckpt = tmp_path / "checkpoints.db"
    cfg = _make_cfg()

    mock_json = AsyncMock(return_value={
        "data": {
            "reasoning": "Create page",
            "operations": [
                {"action": "create", "type": "concept", "slug": "ego", "title": "Ego", "content_brief": "Ego"}
            ],
        },
        "tokens_in": 30,
        "tokens_out": 10,
    })
    mock_text = AsyncMock(return_value={"content": "# Ego\n\n> Ego.\n", "tokens_in": 30, "tokens_out": 10})

    with patch.object(wikimod, "_llm_json", mock_json), patch.object(wikimod, "_llm_text", mock_text):
        r1 = await wiki_hitl.start_wiki_hitl(
            ckpt, kind="ingest_qa", wiki_dir=wiki_dir, cfg=cfg,
            question="Ego?", answer="Illusion.", auto_apply=False,
        )
        cancelled = await wiki_hitl.resume_wiki_hitl(
            ckpt, thread_id=r1["thread_id"], decision="cancel", cfg=cfg
        )
        assert cancelled["status"] == "cancelled"
        assert not (wiki_dir / "concept" / "ego.md").exists()

        r2 = await wiki_hitl.start_wiki_hitl(
            ckpt, kind="ingest_qa", wiki_dir=wiki_dir, cfg=cfg,
            question="Ego?", answer="Illusion.", auto_apply=True,
        )
        assert r2["status"] == "applied"
        assert (wiki_dir / "concept" / "ego.md").exists()


@pytest.mark.asyncio
async def test_duplicate_merge_hitl_stale_conflict_and_recovery(tmp_path: Path):
    wiki_dir = tmp_path / "wiki"
    wikimod.initialize(wiki_dir)
    (wiki_dir / "concept" / "a.md").write_text("# A\n\n> Old A\n", encoding="utf-8")
    (wiki_dir / "concept" / "b.md").write_text("# B\n\n> Old B\n", encoding="utf-8")
    ckpt = tmp_path / "checkpoints.db"
    cfg = _make_cfg()

    mock_json = AsyncMock(side_effect=[
        {
            "data": {
                "primary": "concept/a.md",
                "secondary": "concept/b.md",
                "reasoning": "A is broader",
                "merged_content": "# A\n\n> Merged A+B (v1)",
                "secondary_content": "# B\n\n> Redirect to [A](a.md)",
            },
            "tokens_in": 100,
            "tokens_out": 80,
        },
        {
            "data": {
                "primary": "concept/a.md",
                "secondary": "concept/b.md",
                "reasoning": "Merged with latest disk edit",
                "merged_content": "# A\n\n> Merged External+B (v2)",
                "secondary_content": "# B\n\n> Redirect to [A](a.md)",
            },
            "tokens_in": 110,
            "tokens_out": 85,
        },
    ])
    issue = {
        "category": "duplicate",
        "page": "concept/a.md",
        "detail": "Duplicates concept/b.md",
        "suggested_fix": "Merge concept/b.md into concept/a.md",
    }

    with patch.object(wikimod, "_llm_json", mock_json):
        r1 = await wiki_hitl.start_wiki_hitl(
            ckpt, kind="duplicate_merge", wiki_dir=wiki_dir, cfg=cfg,
            issue=issue, auto_apply=False,
        )
        assert r1["status"] == "pending_review"

        # Simulate external modification while paused at interrupt()
        (wiki_dir / "concept" / "a.md").write_text("# A\n\n> Concurrent external edit\n", encoding="utf-8")

        # Approve must fail loudly instead of silently clobbering the external edit!
        with pytest.raises(ValueError, match="外部修改"):
            await wiki_hitl.resume_wiki_hitl(ckpt, thread_id=r1["thread_id"], decision="approve", cfg=cfg)
        assert "Concurrent external edit" in (wiki_dir / "concept" / "a.md").read_text(encoding="utf-8")

        # Recover cleanly via replan -> approve
        r2 = await wiki_hitl.resume_wiki_hitl(
            ckpt, thread_id=r1["thread_id"], decision="replan", feedback="Keep external edit", cfg=cfg
        )
        assert r2["status"] == "pending_review"
        assert r2["attempt"] == 2
        assert "Concurrent external edit" in r2["actions"][0]["before"]

        r3 = await wiki_hitl.resume_wiki_hitl(
            ckpt, thread_id=r1["thread_id"], decision="approve", cfg=cfg
        )
        assert r3["status"] == "applied"
        assert "Merged External+B (v2)" in (wiki_dir / "concept" / "a.md").read_text(encoding="utf-8")
        log_text = (wiki_dir / "log.md").read_text(encoding="utf-8")
        assert "--- BEFORE concept/a.md ---" in log_text
        assert "--- BEFORE concept/b.md ---" in log_text


@pytest.mark.asyncio
async def test_ingest_qa_deduplicates_same_target_path(tmp_path: Path):
    wiki_dir = tmp_path / "wiki"
    ckpt = tmp_path / "checkpoints.db"
    cfg = _make_cfg()

    mock_json = AsyncMock(return_value={
        "data": {
            "reasoning": "Create then refine same page",
            "operations": [
                {"action": "create", "type": "concept", "slug": "truth", "title": "Truth", "content_brief": "part 1"},
                {"action": "update", "path": "concept/truth.md", "change_brief": "part 2"},
            ],
        },
        "tokens_in": 40,
        "tokens_out": 20,
    })
    mock_text = AsyncMock(side_effect=[
        {"content": "# Truth\n\n> Part 1\n", "tokens_in": 20, "tokens_out": 10},
        {"content": "# Truth\n\n> Part 1 + Part 2\n", "tokens_in": 25, "tokens_out": 15},
    ])

    with patch.object(wikimod, "_llm_json", mock_json), patch.object(wikimod, "_llm_text", mock_text):
        r1 = await wiki_hitl.start_wiki_hitl(
            ckpt, kind="ingest_qa", wiki_dir=wiki_dir, cfg=cfg,
            question="Truth?", answer="Part 1 and 2", auto_apply=False,
        )
    assert len(r1["actions"]) == 1
    assert r1["actions"][0]["path"] == "concept/truth.md"
    assert r1["actions"][0]["role"] == "create"
    assert "Part 1 + Part 2" in r1["actions"][0]["after"]
