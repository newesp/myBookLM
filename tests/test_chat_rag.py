"""Unit tests for Phase 1: LangGraph Adaptive / Corrective RAG chat."""
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from backend import chat as chatmod
from backend import config as cfgmod
from backend import db
from backend import embedding as emb_mod
from backend.graphs import chat_rag


def _make_cfg(rag_enabled: bool = True, max_rounds: int = 2) -> dict:
    cfg = cfgmod.deepcopy(cfgmod.DEFAULT_CONFIG)
    cfg["active_provider"] = "openai"
    cfg["providers"]["openai"]["api_key"] = "test-key"
    cfg["providers"]["openai"]["context_chars_limit"] = 50_000
    cfg["rag"]["enabled"] = rag_enabled
    cfg["rag"]["max_retrieval_rounds"] = max_rounds
    return cfg


def _seed_skill_book(resources_dir: Path, slug: str = "demo-book") -> None:
    book_dir = resources_dir / slug
    ch_dir = book_dir / "chapters"
    ch_dir.mkdir(parents=True, exist_ok=True)
    (book_dir / "SKILL.md").write_text(
        "# Demo Book\n\n| # | File | When to load |\n|---|---|---|\n"
        "| 1 | `chapters/01-intro.md` | Basics |\n"
        "| 2 | `chapters/02-deep.md` | Deep details |\n",
        encoding="utf-8",
    )
    (ch_dir / "01-intro.md").write_text("# Chapter 1\nIntro content.", encoding="utf-8")
    (ch_dir / "02-deep.md").write_text("# Chapter 2\nDeep secret answer: 42.", encoding="utf-8")


def _seed_embedding_chunks(slug: str, texts: list[str]) -> None:
    vec = emb_mod._pack([1.0, 0.0, 0.0])
    with db.conn() as c:
        for i, t in enumerate(texts):
            c.execute(
                "INSERT INTO chunks (source_slug, chunk_idx, text, embedding) VALUES (?, ?, ?, ?)",
                (slug, i, t, vec),
            )
        c.commit()


def _create_conv_with_history() -> int:
    with db.conn() as c:
        cur = c.execute(
            "INSERT INTO conversations (title, topic_id, created_at, updated_at) VALUES (?, ?, ?, ?)",
            ("Test", 1, db.now(), db.now()),
        )
        cid = cur.lastrowid
        c.execute(
            "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, 'user', ?, ?)",
            (cid, "SECRET_PRIOR_TOPIC_XYZ", db.now()),
        )
        c.execute(
            "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, 'assistant', ?, ?)",
            (cid, "Acknowledged SECRET_PRIOR_TOPIC_XYZ", db.now()),
        )
        c.commit()
    return cid


@pytest.fixture
def env(tmp_path: Path):
    db_path = tmp_path / "app.db"
    db.init_db(db_path)
    resources_dir = tmp_path / "resources"
    resources_dir.mkdir()
    wiki_dir = tmp_path / "wiki"
    return {"tmp": tmp_path, "resources": resources_dir, "wiki": wiki_dir}


@pytest.mark.asyncio
async def test_no_sources_skips_planner_and_grader(env):
    cid = _create_conv_with_history()
    cfg = _make_cfg(rag_enabled=True, max_rounds=3)

    mock_chat = AsyncMock(return_value={"content": "Direct answer", "tokens_in": 10, "tokens_out": 5})
    with patch.object(chat_rag.llm, "chat", mock_chat):
        res = await chatmod.run_chat(
            cid, "Hello", [], env["resources"], cfg, wiki_dir=env["wiki"], use_history=True
        )

    assert mock_chat.call_count == 1
    assert res["content"] == "Direct answer"
    assert res["tokens_in"] == 10
    assert res["tokens_out"] == 5
    assert res["retrieval_trace"] is None


@pytest.mark.asyncio
async def test_max_rounds_1_skips_evaluator(env):
    _seed_skill_book(env["resources"], "demo-book")
    cid = _create_conv_with_history()
    cfg = _make_cfg(rag_enabled=True, max_rounds=1)

    responses = [
        {
            "content": json.dumps({
                "reasoning": "Pick chapter 1",
                "wiki_pages": [],
                "skill_chapters": {"demo-book": ["01-intro.md"]},
                "embedding_queries": {},
            }),
            "tokens_in": 100,
            "tokens_out": 30,
        },
        {"content": "Answer from ch1", "tokens_in": 200, "tokens_out": 50},
    ]
    mock_chat = AsyncMock(side_effect=responses)
    with patch.object(chat_rag.llm, "chat", mock_chat):
        res = await chatmod.run_chat(
            cid, "What is basics?", ["demo-book"], env["resources"], cfg, wiki_dir=env["wiki"]
        )

    # 1 Planner + 1 Generator (Grader skipped!)
    assert mock_chat.call_count == 2
    assert res["tokens_in"] == 300
    assert res["tokens_out"] == 80
    assert len(res["retrieval_trace"]) == 1
    assert res["retrieval_trace"][0]["evaluation"] is None
    assert res["retrieval_trace"][0]["skill_chapters"] == {"demo-book": ["01-intro.md"]}


@pytest.mark.asyncio
async def test_hybrid_source_round1_chapters_only_round2_unlocks_embedding(env):
    _seed_skill_book(env["resources"], "hybrid-book")
    _seed_embedding_chunks("hybrid-book", ["Exact quote: the answer is 42."])
    cid = _create_conv_with_history()
    cfg = _make_cfg(rag_enabled=True, max_rounds=2)

    responses = [
        # Round 1 Planner tries to sneak an embedding query + an unchecked slug!
        {
            "content": json.dumps({
                "reasoning": "Try chapter 1 first",
                "wiki_pages": ["concepts/fake.md"],
                "skill_chapters": {
                    "hybrid-book": ["chapters/01-intro.md", "99-nonexistent.md"],
                    "unchecked-book": ["01.md"],
                },
                "embedding_queries": {
                    "hybrid-book": ["should be ignored in round 1"],
                    "unchecked-book": ["ignored"],
                },
            }),
            "tokens_in": 100,
            "tokens_out": 40,
        },
        # Round 1 Grader says insufficient
        {
            "content": json.dumps({
                "sufficient": False,
                "reason": "Chapter 1 lacks exact number.",
                "missing_info": "Find the deep secret number.",
            }),
            "tokens_in": 120,
            "tokens_out": 25,
        },
        # Round 2 Planner picks chapter 2 + embedding query (now unlocked!)
        {
            "content": json.dumps({
                "reasoning": "Load chapter 2 and search exact quote via embedding",
                "wiki_pages": [],
                "skill_chapters": {"hybrid-book": ["02-deep.md"]},
                "embedding_queries": {"hybrid-book": ["exact quote answer 42"]},
            }),
            "tokens_in": 150,
            "tokens_out": 45,
        },
        # Final Generator
        {"content": "The answer is 42.", "tokens_in": 300, "tokens_out": 60},
    ]

    mock_chat = AsyncMock(side_effect=responses)
    mock_embed = AsyncMock(return_value=[1.0, 0.0, 0.0])

    with patch.object(chat_rag.llm, "chat", mock_chat), patch.object(emb_mod, "embed_text", mock_embed):
        res = await chatmod.run_chat(
            cid, "What is the exact number?", ["hybrid-book"], env["resources"], cfg, wiki_dir=env["wiki"]
        )

    assert mock_chat.call_count == 4  # Plan1 + Grade1 + Plan2 + Gen (Grade2 skipped at max_rounds=2)
    assert mock_embed.call_count == 1  # Only called in round 2!
    assert res["tokens_in"] == 100 + 120 + 150 + 300
    assert res["tokens_out"] == 40 + 25 + 45 + 60
    assert res["sources_used"] == ["hybrid-book"]

    trace = res["retrieval_trace"]
    assert len(trace) == 2
    assert trace[0]["skill_chapters"] == {"hybrid-book": ["01-intro.md"]}
    assert trace[0]["embedding_queries"] == {}  # blocked on round 1
    assert trace[0]["evaluation"]["sufficient"] is False
    assert trace[1]["skill_chapters"] == {"hybrid-book": ["02-deep.md"]}
    assert "hybrid-book" in trace[1]["embedding_queries"]
    assert trace[1]["evaluation"] is None

    # Verify generator received both chapters and the embedding chunk
    gen_system = mock_chat.call_args_list[-1].kwargs["system"]
    assert "Intro content." in gen_system
    assert "Deep secret answer: 42." in gen_system
    assert "Exact quote: the answer is 42." in gen_system

    # Verify trace persisted in DB
    with db.conn() as c:
        row = c.execute(
            "SELECT retrieval_trace FROM messages WHERE conversation_id=? AND role='assistant' ORDER BY id DESC LIMIT 1",
            (cid,),
        ).fetchone()
    assert json.loads(row["retrieval_trace"]) == trace


@pytest.mark.asyncio
async def test_use_history_false_isolates_prior_messages(env):
    _seed_skill_book(env["resources"], "demo-book")
    cid = _create_conv_with_history()
    cfg = _make_cfg(rag_enabled=True, max_rounds=1)

    responses = [
        {
            "content": json.dumps({
                "reasoning": "Pick ch1",
                "wiki_pages": [],
                "skill_chapters": {"demo-book": ["01-intro.md"]},
                "embedding_queries": {},
            }),
            "tokens_in": 50,
            "tokens_out": 20,
        },
        {"content": "Isolated answer", "tokens_in": 80, "tokens_out": 15},
    ]
    mock_chat = AsyncMock(side_effect=responses)
    with patch.object(chat_rag.llm, "chat", mock_chat):
        await chatmod.run_chat(
            cid, "Fresh question", ["demo-book"], env["resources"], cfg,
            wiki_dir=env["wiki"], use_history=False,
        )

    # Planner prompt must NOT contain prior history
    planner_messages = mock_chat.call_args_list[0].args[2]
    assert "SECRET_PRIOR_TOPIC_XYZ" not in planner_messages[0]["content"]
    # Generator messages must ONLY contain the latest user message
    gen_messages = mock_chat.call_args_list[1].args[2]
    assert len(gen_messages) == 1
    assert gen_messages[0]["content"] == "Fresh question"


@pytest.mark.asyncio
async def test_planner_json_failure_falls_back_gracefully(env):
    _seed_skill_book(env["resources"], "demo-book")
    cid = _create_conv_with_history()
    cfg = _make_cfg(rag_enabled=True, max_rounds=1)

    responses = [
        {"content": "NOT VALID JSON AT ALL {{{", "tokens_in": 40, "tokens_out": 10},
        {"content": "Fallback worked", "tokens_in": 100, "tokens_out": 20},
    ]
    mock_chat = AsyncMock(side_effect=responses)
    with patch.object(chat_rag.llm, "chat", mock_chat):
        res = await chatmod.run_chat(
            cid, "Tell me about it", ["demo-book"], env["resources"], cfg, wiki_dir=env["wiki"]
        )

    assert res["content"] == "Fallback worked"
    assert res["retrieval_trace"][0]["fallback"] is True
    assert res["retrieval_trace"][0]["skill_chapters"]["demo-book"] == ["01-intro.md", "02-deep.md"]


def test_config_rag_bounds(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"rag": {"enabled": False, "max_retrieval_rounds": 99}}),
        encoding="utf-8",
    )
    loaded = cfgmod.load_config(cfg_path)
    assert loaded["rag"]["enabled"] is False
    assert loaded["rag"]["max_retrieval_rounds"] == 5

    cfg_path.write_text(
        json.dumps({"rag": {"max_retrieval_rounds": 0}}),
        encoding="utf-8",
    )
    loaded2 = cfgmod.load_config(cfg_path)
    assert loaded2["rag"]["enabled"] is True
    assert loaded2["rag"]["max_retrieval_rounds"] == 1


def _seed_wiki(wiki_dir: Path, large: bool = False) -> None:
    (wiki_dir / "concept").mkdir(parents=True, exist_ok=True)
    (wiki_dir / "SKILL.md").write_text("# Wiki Skill\n", encoding="utf-8")
    body = ("Long concept content. " * 250) if large else "Short concept content."
    (wiki_dir / "concept" / "alpha.md").write_text(
        f"# Alpha\n\n> Alpha summary\n\n{body}\n", encoding="utf-8"
    )
    (wiki_dir / "concept" / "beta.md").write_text(
        f"# Beta\n\n> Beta summary\n\n{body}\n", encoding="utf-8"
    )
    (wiki_dir / "index.md").write_text(
        "# Wiki Index\n\n- [Alpha](concept/alpha.md) — Alpha summary\n"
        "- [Beta](concept/beta.md) — Beta summary\n",
        encoding="utf-8",
    )
    (wiki_dir / "log.md").write_text("# Log\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_large_wiki_uses_planner_and_small_wiki_skips_grader(env):
    cid = _create_conv_with_history()
    cfg = _make_cfg(rag_enabled=True, max_rounds=2)

    # 1. Small wiki (< 8000 chars): dumps all pages directly without Planner or Grader!
    small_wiki = env["tmp"] / "small_wiki"
    _seed_wiki(small_wiki, large=False)
    mock_chat = AsyncMock(return_value={"content": "Small wiki answer", "tokens_in": 50, "tokens_out": 20})
    with patch.object(chat_rag.llm, "chat", mock_chat):
        res = await chatmod.run_chat(
            cid, "What is alpha?", ["__wiki__"], env["resources"], cfg, wiki_dir=small_wiki
        )
    assert mock_chat.call_count == 1  # Fast path + no remaining candidates -> Grader skipped!
    assert set(res["wiki_pages_used"]) == {"concept/alpha.md", "concept/beta.md"}

    # 2. Large wiki (>= 8000 chars): Planner reads index.md and picks only alpha.md
    large_wiki = env["tmp"] / "large_wiki"
    _seed_wiki(large_wiki, large=True)
    responses = [
        {
            "content": json.dumps({
                "reasoning": "Only alpha is relevant",
                "wiki_pages": ["concept/alpha.md"],
                "skill_chapters": {},
                "embedding_queries": {},
            }),
            "tokens_in": 80,
            "tokens_out": 25,
        },
        {
            "content": json.dumps({"sufficient": True, "reason": "Alpha covers it", "missing_info": ""}),
            "tokens_in": 90,
            "tokens_out": 15,
        },
        {"content": "Large wiki answer", "tokens_in": 150, "tokens_out": 30},
    ]
    mock_chat2 = AsyncMock(side_effect=responses)
    with patch.object(chat_rag.llm, "chat", mock_chat2):
        res2 = await chatmod.run_chat(
            cid, "Explain alpha", ["__wiki__"], env["resources"], cfg, wiki_dir=large_wiki
        )
    assert mock_chat2.call_count == 3  # Planner + Grader + Generator
    assert res2["wiki_pages_used"] == ["concept/alpha.md"]


@pytest.mark.asyncio
async def test_char_limit_exhausted_reports_only_included_sources(env):
    _seed_skill_book(env["resources"], "book-a")
    _seed_skill_book(env["resources"], "book-b")
    cid = _create_conv_with_history()
    cfg = _make_cfg(rag_enabled=True, max_rounds=1)
    # Very tight limit: fits book-a SKILL.md (truncated), leaves 0 chars for book-b
    cfg["providers"]["openai"]["context_chars_limit"] = 120

    responses = [
        {
            "content": json.dumps({
                "reasoning": "Pick both",
                "wiki_pages": [],
                "skill_chapters": {"book-a": ["01-intro.md"], "book-b": ["01-intro.md"]},
                "embedding_queries": {},
            }),
            "tokens_in": 50,
            "tokens_out": 20,
        },
        {"content": "Tight answer", "tokens_in": 60, "tokens_out": 10},
    ]
    mock_chat = AsyncMock(side_effect=responses)
    with patch.object(chat_rag.llm, "chat", mock_chat):
        res = await chatmod.run_chat(
            cid, "Compare", ["book-a", "book-b"], env["resources"], cfg, wiki_dir=env["wiki"]
        )
    assert res["sources_used"] == ["book-a"]


@pytest.mark.asyncio
async def test_legacy_mode_respects_use_history_false(env):
    cid = _create_conv_with_history()
    cfg = _make_cfg(rag_enabled=False, max_rounds=2)

    mock_chat = AsyncMock(return_value={"content": "Legacy reply", "tokens_in": 30, "tokens_out": 10})
    with patch.object(chatmod.llm, "chat", mock_chat):
        res = await chatmod.run_chat(
            cid, "Standalone", [], env["resources"], cfg, wiki_dir=env["wiki"], use_history=False
        )
    assert res["retrieval_trace"] is None
    sent_msgs = mock_chat.call_args.args[2]
    assert len(sent_msgs) == 1
    assert sent_msgs[0]["content"] == "Standalone"

