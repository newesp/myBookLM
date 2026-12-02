import json
import re
import shutil
import time
from urllib.parse import urlparse
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, Request, HTTPException, UploadFile, File
from pydantic import BaseModel

from . import db, config as cfgmod, sources, conversion, chat as chatmod, embedding as embmod, topics as topicmod, wiki as wikimod
from .graphs import smart_lint, wiki_hitl, wiki_maintainer

router = APIRouter()
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
WINDOWS_RESERVED_FILENAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
WINDOWS_INVALID_FILENAME_CHARS = set('<>:"/\\|?*')


def _public_config(cfg: dict) -> dict:
    """Return config safe for the browser: API keys are write-only."""
    public = json.loads(json.dumps(cfg))
    for provider in public.get("providers", {}).values():
        key = provider.get("api_key") or ""
        provider["has_api_key"] = bool(key)
        if "api_key" in provider:
            provider["api_key"] = ""
    return public


def _validate_provider_url(provider: str, value: str) -> str:
    """Constrain configurable upstream URLs to official or local endpoints."""
    url = (value or "").strip().rstrip("/")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    local_hosts = {"localhost", "127.0.0.1", "::1"}
    if provider == "openai":
        if url == "https://api.openai.com/v1":
            return url
        if parsed.scheme in ("http", "https") and host in local_hosts:
            return url
    if provider == "ollama":
        if parsed.scheme in ("http", "https") and host in local_hosts:
            return url
    raise HTTPException(
        400,
        f"{provider} base_url must be an official endpoint or a local-only URL",
    )


def _safe_pdf_filename(filename: str | None) -> str:
    """Return a plain PDF file name or raise before touching disk."""
    name = (filename or "").strip()
    if not name:
        raise HTTPException(400, "PDF filename is required")
    if any(sep in name for sep in ("/", "\\")) or Path(name).name != name or Path(name).drive:
        raise HTTPException(400, "PDF filename must be a file name, not a path")
    if any(ch in WINDOWS_INVALID_FILENAME_CHARS or ord(ch) < 32 for ch in name):
        raise HTTPException(400, "PDF filename contains invalid characters")
    if name.endswith((" ", ".")):
        raise HTTPException(400, "PDF filename cannot end with space or dot")
    if Path(name).stem.upper() in WINDOWS_RESERVED_FILENAMES:
        raise HTTPException(400, "PDF filename uses a reserved Windows device name")
    if not name.lower().endswith(".pdf"):
        raise HTTPException(400, "Only PDF files are accepted")
    return name


# ---------- Config ----------

class ConfigUpdate(BaseModel):
    active_provider: Optional[str] = None
    providers: Optional[dict] = None
    wiki: Optional[dict] = None
    rag: Optional[dict] = None


@router.get("/config")
def get_config(request: Request):
    return _public_config(cfgmod.load_config(request.app.state.config_path))


@router.post("/config")
def update_config(body: ConfigUpdate, request: Request):
    cfg = cfgmod.load_config(request.app.state.config_path)
    if body.active_provider:
        if body.active_provider not in cfg["providers"]:
            raise HTTPException(400, "Unknown provider")
        cfg["active_provider"] = body.active_provider
    if body.providers:
        for name, updates in body.providers.items():
            if name not in cfg["providers"]:
                continue
            for k, v in updates.items():
                if k == "has_api_key":
                    continue
                if k == "pricing" and isinstance(v, dict):
                    cfg["providers"][name].setdefault("pricing", {})
                    cfg["providers"][name]["pricing"].update(v)
                elif k == "api_key":
                    # API keys are write-only from the browser. Blank values mean
                    # "leave unchanged" so a sanitized config load does not erase
                    # a previously saved key.
                    if v:
                        cfg["providers"][name][k] = v
                elif k == "base_url":
                    cfg["providers"][name][k] = _validate_provider_url(name, v)
                else:
                    cfg["providers"][name][k] = v
    if body.wiki:
        cfg.setdefault("wiki", {})
        for k, v in body.wiki.items():
            cfg["wiki"][k] = v
    if body.rag:
        cfg.setdefault("rag", {})
        if "enabled" in body.rag:
            cfg["rag"]["enabled"] = bool(body.rag["enabled"])
        if "max_retrieval_rounds" in body.rag:
            try:
                rounds = int(body.rag["max_retrieval_rounds"])
            except (TypeError, ValueError):
                raise HTTPException(400, "max_retrieval_rounds must be an integer")
            cfg["rag"]["max_retrieval_rounds"] = max(1, min(5, rounds))
    cfgmod.save_config(request.app.state.config_path, cfg)
    return _public_config(cfg)


# ---------- Sources ----------

@router.get("/sources")
def get_sources(request: Request, topic_id: int = 0):
    tid = topic_id if topic_id and topic_id > 0 else None
    return sources.list_sources(request.app.state.resources_dir, topic_id=tid)


@router.delete("/sources/{slug}")
def delete_source(slug: str, request: Request, type: str | None = None):
    """Delete a source.

    Query param `type`:
    - omitted / "all" — full delete (files + chunks + topic/pdf links)
    - "embedding" — drop chunks only, keep on-disk skill files
    - "skill" — drop on-disk skill files only, keep chunks
    """
    if type not in (None, "all", "embedding", "skill"):
        raise HTTPException(400, "type must be one of: all, embedding, skill")
    try:
        sources.delete_source(request.app.state.resources_dir, slug, kind=type)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@router.get("/sources/{slug}/content")
def get_source_content(slug: str, request: Request):
    try:
        return sources.get_source_content(request.app.state.resources_dir, slug)
    except ValueError as e:
        raise HTTPException(400, str(e))


class RenameSource(BaseModel):
    name: str


@router.patch("/sources/{slug}")
def rename_source(slug: str, body: RenameSource, request: Request):
    new_name = body.name.strip()
    if not new_name:
        raise HTTPException(400, "Name cannot be empty")
    try:
        sources.rename_source(request.app.state.resources_dir, slug, new_name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "slug": slug, "name": new_name}


class SaveAsSourceBody(BaseModel):
    content: str
    title: str
    topic_id: Optional[int] = None


@router.post("/sources/from-response")
def save_from_response(body: SaveAsSourceBody, request: Request):
    raw = re.sub(r"[^\w\s\-]", "", body.title.lower())
    raw = re.sub(r"[\s_]+", "-", raw).strip("-")
    raw = re.sub(r"-+", "-", raw)[:40] or "note"
    slug = sources.unique_source_slug(
        request.app.state.resources_dir, f"note-{raw}-{int(time.time()) % 1_000_000}"
    )

    skill_dir = sources.source_path(request.app.state.resources_dir, slug)
    skill_dir.mkdir(parents=True, exist_ok=True)

    skill_md = f"""---
name: {body.title}
description: 由 AI 回答儲存的筆記。Use this skill when users ask about topics covered in this note.
type: note
---

# {body.title}

{body.content}
"""
    (skill_dir / "SKILL.md").write_text(skill_md, encoding="utf-8")
    tid = body.topic_id or topicmod.default_topic_id()
    topicmod.add_source_to_topic(slug, tid)
    return {"ok": True, "slug": slug, "name": body.title}


# ---------- Topics ----------

@router.get("/topics")
def get_topics():
    return topicmod.list_topics()


class TopicCreate(BaseModel):
    name: str


@router.post("/topics")
def create_topic(body: TopicCreate):
    try:
        return topicmod.create_topic(body.name)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.patch("/topics/{topic_id}")
def patch_topic(topic_id: int, body: TopicCreate):
    try:
        topicmod.rename_topic(topic_id, body.name)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.delete("/topics/{topic_id}")
def remove_topic(topic_id: int):
    try:
        topicmod.delete_topic(topic_id)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(400, str(e))


# Per-source topic membership
@router.get("/sources/{slug}/topics")
def get_source_topics(slug: str):
    return {"slug": slug, "topic_ids": topicmod.get_source_topics(slug)}


class SetSourceTopics(BaseModel):
    topic_ids: list[int]


@router.put("/sources/{slug}/topics")
def put_source_topics(slug: str, body: SetSourceTopics):
    topicmod.set_source_topics(slug, body.topic_ids)
    return {"ok": True}


# Per-topic source membership (batch assign sources to a topic)
class SetTopicSources(BaseModel):
    slugs: list[str]


@router.put("/topics/{topic_id}/sources")
def put_topic_sources(topic_id: int, body: SetTopicSources):
    topicmod.set_topic_sources(topic_id, body.slugs)
    return {"ok": True}


# ---------- PDFs ----------

@router.get("/pdfs")
def get_pdfs(request: Request):
    return sources.list_pdfs(
        request.app.state.books_dir,
        request.app.state.resources_dir,
    )


@router.post("/pdfs/upload")
async def upload_pdf(request: Request, file: UploadFile = File(...)):
    pdf_name = _safe_pdf_filename(file.filename)
    dest = request.app.state.books_dir / pdf_name
    if dest.exists():
        raise HTTPException(409, "PDF already exists")
    written = 0
    first_chunk = True
    with open(dest, "wb") as out:
        while True:
            chunk = await file.read(8192)
            if not chunk:
                break
            if first_chunk:
                first_chunk = False
                if not chunk.startswith(b"%PDF-"):
                    out.close()
                    dest.unlink(missing_ok=True)
                    raise HTTPException(400, "Uploaded file is not a PDF")
            written += len(chunk)
            if written > MAX_UPLOAD_BYTES:
                out.close()
                dest.unlink(missing_ok=True)
                raise HTTPException(413, "PDF exceeds the 200 MB upload limit")
            out.write(chunk)
    return {"ok": True, "name": file.filename}


# ---------- Jobs ----------

class StartJob(BaseModel):
    pdf_filename: str
    topic_id: Optional[int] = None


@router.get("/jobs")
def list_jobs():
    with db.conn() as c:
        rows = c.execute("SELECT * FROM jobs ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


@router.post("/jobs")
async def create_job(body: StartJob, request: Request):
    pdf_name = _safe_pdf_filename(body.pdf_filename)
    pdf_path = request.app.state.books_dir / pdf_name
    if not pdf_path.exists():
        raise HTTPException(404, "PDF not found in raw_data/")
    cfg = cfgmod.load_config(request.app.state.config_path)
    provider = cfg["active_provider"]
    pcfg = cfg["providers"][provider]
    model = pcfg.get("model", "")
    tid = body.topic_id or topicmod.default_topic_id()
    with db.conn() as c:
        cur = c.execute(
            "INSERT INTO jobs (pdf_path, status, job_type, provider, model, topic_id, created_at, updated_at) "
            "VALUES (?, 'pending', 'skill', ?, ?, ?, ?, ?)",
            (str(pdf_path), provider, model, tid, db.now(), db.now()),
        )
        job_id = cur.lastrowid
        c.commit()
    paths = {
        "resources_dir": str(request.app.state.resources_dir),
        "books_dir": str(request.app.state.books_dir),
    }
    await conversion.start_job(job_id, paths, cfg)
    return {"job_id": job_id}


@router.post("/pdfs/embed")
async def create_embed_job(body: StartJob, request: Request):
    pdf_name = _safe_pdf_filename(body.pdf_filename)
    pdf_path = request.app.state.books_dir / pdf_name
    if not pdf_path.exists():
        raise HTTPException(404, "PDF not found in raw_data/")
    cfg = cfgmod.load_config(request.app.state.config_path)
    ollama_cfg = cfg["providers"]["ollama"]

    slug = sources.unique_source_slug(
        request.app.state.resources_dir, embmod.slugify_pdf(pdf_path.stem)
    )
    skill_dir = request.app.state.resources_dir / slug
    skill_dir.mkdir(parents=True, exist_ok=True)

    # Write META.json so the source appears in the list even without SKILL.md
    if not (skill_dir / "SKILL.md").exists():
        meta = {"name": pdf_path.stem.replace("_", " ").replace("-", " "), "slug": slug}
        (skill_dir / "META.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8"
        )

    model = ollama_cfg.get("embed_model", "nomic-embed-text")
    tid = body.topic_id or topicmod.default_topic_id()
    with db.conn() as c:
        cur = c.execute(
            "INSERT INTO jobs (pdf_path, book_title, skill_slug, skill_dir, status, "
            "job_type, provider, model, topic_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'pending', 'embedding', 'ollama', ?, ?, ?, ?)",
            (str(pdf_path), pdf_path.stem, slug, str(skill_dir), model, tid, db.now(), db.now()),
        )
        job_id = cur.lastrowid
        c.commit()
    # Slug is known up-front for embedding jobs — assign immediately.
    topicmod.add_source_to_topic(slug, tid)
    sources.link_source_pdf(slug, pdf_path.name)

    await embmod.start_embed_job(job_id, str(pdf_path), slug, ollama_cfg)
    return {"job_id": job_id}


@router.post("/jobs/{job_id}/pause")
def pause_job(job_id: int):
    with db.conn() as c:
        c.execute(
            "UPDATE jobs SET status='paused', updated_at=? "
            "WHERE id=? AND status='running'",
            (db.now(), job_id),
        )
        c.commit()
    return {"ok": True}


@router.post("/jobs/{job_id}/resume")
async def resume_job(job_id: int, request: Request):
    cfg = cfgmod.load_config(request.app.state.config_path)
    with db.conn() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        raise HTTPException(404)
    if row["status"] not in ("paused", "failed", "pending"):
        raise HTTPException(400, f"Cannot resume a job in status '{row['status']}'")

    job_type = row["job_type"] if "job_type" in row.keys() else "skill"

    if job_type == "embedding":
        ollama_cfg = cfg["providers"]["ollama"]
        model = ollama_cfg.get("embed_model", "nomic-embed-text")
        with db.conn() as c:
            c.execute(
                "UPDATE jobs SET model=?, error=NULL, updated_at=? WHERE id=?",
                (model, db.now(), job_id),
            )
            c.commit()
        await embmod.start_embed_job(job_id, row["pdf_path"], row["skill_slug"], ollama_cfg)
    else:
        provider = cfg["active_provider"]
        model = cfg["providers"][provider].get("model", "")
        with db.conn() as c:
            c.execute(
                "UPDATE jobs SET provider=?, model=?, error=NULL, updated_at=? WHERE id=?",
                (provider, model, db.now(), job_id),
            )
            c.commit()
        paths = {
            "resources_dir": str(request.app.state.resources_dir),
            "books_dir": str(request.app.state.books_dir),
        }
        await conversion.start_job(job_id, paths, cfg)

    return {"ok": True}


@router.delete("/jobs/done")
def delete_done_jobs():
    """Bulk-delete all completed (status='done') job log rows.

    Always keeps the produced files/chunks — this is a log cleanup, not a
    source delete. Returns the number of rows removed.
    """
    with db.conn() as c:
        cur = c.execute("DELETE FROM jobs WHERE status='done'")
        c.commit()
        return {"ok": True, "deleted": cur.rowcount}


@router.delete("/jobs/{job_id}")
def delete_job(job_id: int, request: Request, keep_files: bool = False):
    with db.conn() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(404)
        c.execute("UPDATE jobs SET status='deleting' WHERE id=?", (job_id,))
        c.commit()

    job_type = row["job_type"] if "job_type" in row.keys() else "skill"

    # Cancel running task
    if job_type == "embedding":
        task = embmod._running_tasks.get(job_id)
    else:
        task = conversion._running_tasks.get(job_id)
    if task:
        task.cancel()

    with db.conn() as c:
        c.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        c.commit()

    if not keep_files:
        if job_type == "embedding":
            slug = row["skill_slug"]
            if slug:
                with db.conn() as c:
                    c.execute("DELETE FROM chunks WHERE source_slug=?", (slug,))
                    c.commit()
                # Remove directory only if it has no SKILL.md (embedding-only)
                try:
                    sd = sources.source_path(request.app.state.resources_dir, slug)
                except ValueError:
                    sd = None
                if sd and sd.exists() and not (sd / "SKILL.md").exists():
                    shutil.rmtree(sd, ignore_errors=True)
        else:
            slug = row["skill_slug"]
            if slug:
                try:
                    sd = sources.source_path(request.app.state.resources_dir, slug)
                except ValueError:
                    sd = None
                if sd and sd.exists():
                    shutil.rmtree(sd, ignore_errors=True)

    return {"ok": True}


# ---------- Conversations ----------

@router.get("/conversations")
def list_convs(topic_id: int = 0):
    if topic_id and topic_id > 0:
        with db.conn() as c:
            rows = c.execute(
                "SELECT * FROM conversations WHERE topic_id=? ORDER BY updated_at DESC",
                (topic_id,),
            ).fetchall()
    else:
        with db.conn() as c:
            rows = c.execute(
                "SELECT * FROM conversations ORDER BY updated_at DESC"
            ).fetchall()
    return [dict(r) for r in rows]


class CreateConv(BaseModel):
    topic_id: Optional[int] = None


@router.post("/conversations")
def create_conv(body: CreateConv | None = None):
    tid = (body.topic_id if body else None) or topicmod.default_topic_id()
    with db.conn() as c:
        cur = c.execute(
            "INSERT INTO conversations (title, topic_id, created_at, updated_at) VALUES (?, ?, ?, ?)",
            ("新對話", tid, db.now(), db.now()),
        )
        cid = cur.lastrowid
        c.commit()
    return {"id": cid, "title": "新對話", "topic_id": tid}


@router.get("/conversations/{cid}/messages")
def get_messages(cid: int):
    with db.conn() as c:
        rows = c.execute(
            "SELECT * FROM messages WHERE conversation_id=? ORDER BY id ASC",
            (cid,),
        ).fetchall()
    return [dict(r) for r in rows]


@router.delete("/conversations/{cid}")
def delete_conv(cid: int):
    with db.conn() as c:
        c.execute("DELETE FROM conversations WHERE id=?", (cid,))
        c.commit()
    return {"ok": True}


@router.post("/conversations/{cid}/clear")
def clear_conv(cid: int):
    with db.conn() as c:
        c.execute("DELETE FROM messages WHERE conversation_id=?", (cid,))
        c.commit()
    return {"ok": True}


# ---------- Wiki ----------

@router.get("/wiki/info")
def wiki_info(request: Request):
    return wikimod.get_info(request.app.state.wiki_dir)


@router.get("/wiki/pages")
def wiki_pages(request: Request):
    wiki_dir = request.app.state.wiki_dir
    if not wikimod.is_initialized(wiki_dir):
        return {"pages": []}
    return {"pages": wikimod.list_pages(wiki_dir)}


@router.get("/wiki/page")
def wiki_get_page(request: Request, path: str):
    wiki_dir = request.app.state.wiki_dir
    try:
        content = wikimod.read_page(wiki_dir, path)
    except ValueError:
        raise HTTPException(400, f"Invalid wiki path: {path}")
    except FileNotFoundError:
        # Don't leak the full filesystem path in the message.
        raise HTTPException(404, f"Wiki page not found: {path}")
    return {"path": path, "content": content}


@router.get("/wiki/index")
def wiki_index(request: Request):
    wiki_dir = request.app.state.wiki_dir
    if not wikimod.is_initialized(wiki_dir):
        return {"content": ""}
    return {"content": (wiki_dir / "index.md").read_text(encoding="utf-8")}


@router.get("/wiki/log")
def wiki_log(request: Request):
    wiki_dir = request.app.state.wiki_dir
    log = wiki_dir / "log.md"
    if not log.exists():
        return {"content": ""}
    return {"content": log.read_text(encoding="utf-8")}


@router.post("/wiki/init")
def wiki_init(request: Request):
    wikimod.initialize(request.app.state.wiki_dir)
    return {"ok": True}


class WikiIngestQA(BaseModel):
    question: str
    answer: str


@router.post("/wiki/ingest/qa")
async def wiki_ingest_qa(body: WikiIngestQA, request: Request):
    cfg = cfgmod.load_config(request.app.state.config_path)
    auto_apply = bool((cfg.get("wiki") or {}).get("auto_apply_ingest", False))
    try:
        return await wiki_hitl.start_wiki_hitl(
            request.app.state.checkpoints_path,
            kind="ingest_qa",
            wiki_dir=request.app.state.wiki_dir,
            cfg=cfg,
            question=body.question,
            answer=body.answer,
            auto_apply=auto_apply,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")


class WikiIngestSource(BaseModel):
    slug: str


@router.get("/wiki/ingest/source/preview")
def wiki_ingest_source_preview(slug: str, request: Request):
    """Cheap pre-flight count of how many ingest chunks a source would
    produce. Used by the frontend confirm dialog. No LLM cost.
    """
    src = sources.get_source_content(request.app.state.resources_dir, slug)
    if not src.get("types"):
        raise HTTPException(404, f"source not found: {slug}")
    n = wikimod.count_source_chunks(src, slug)
    return {"slug": slug, "name": src.get("name") or slug,
            "types": src.get("types") or [], "chunk_count": n}


@router.post("/wiki/ingest/source")
async def wiki_ingest_source(body: WikiIngestSource, request: Request):
    """Chunked ingest of an existing source's full content into the wiki.
    Each chunk = 1 Plan + N Apply LLM calls; cost scales linearly. Frontend
    is expected to confirm with the user (chunk count from preview endpoint).
    """
    cfg = cfgmod.load_config(request.app.state.config_path)
    src = sources.get_source_content(request.app.state.resources_dir, body.slug)
    if not src.get("types"):
        raise HTTPException(404, f"source not found: {body.slug}")
    try:
        return await wikimod.ingest_source(
            request.app.state.wiki_dir, body.slug, src, cfg,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")


@router.post("/wiki/lint")
def wiki_lint(request: Request):
    """Cheap structural lint. No LLM cost — runs synchronously."""
    wiki_dir = request.app.state.wiki_dir
    if not wikimod.is_initialized(wiki_dir):
        raise HTTPException(404, "Wiki not initialized")
    return wikimod.deterministic_lint(wiki_dir)


@router.post("/wiki/lint/llm")
async def wiki_lint_llm(request: Request):
    """Map-Reduce Smart LLM lint (LangGraph `Send` API). Costs tokens."""
    wiki_dir = request.app.state.wiki_dir
    if not wikimod.is_initialized(wiki_dir):
        raise HTTPException(404, "Wiki not initialized")
    cfg = cfgmod.load_config(request.app.state.config_path)
    try:
        return await smart_lint.run_smart_lint(wiki_dir, cfg)
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")


class WikiMaintainStart(BaseModel):
    include_llm_lint: bool = True


@router.post("/wiki/maintain/start")
async def wiki_maintain_start(request: Request, body: WikiMaintainStart | None = None):
    """Run Wiki Maintenance Supervisor Agent:
    diagnostics (deterministic + Map-Reduce smart lint) → parallel router workers
    → aggregated Maintenance Action Queue paused at LangGraph `interrupt()`.
    """
    wiki_dir = request.app.state.wiki_dir
    if not wikimod.is_initialized(wiki_dir):
        raise HTTPException(404, "Wiki not initialized")
    cfg = cfgmod.load_config(request.app.state.config_path)
    include_llm = True if body is None else bool(body.include_llm_lint)
    try:
        return await wiki_maintainer.start_wiki_maintenance(
            request.app.state.checkpoints_path,
            wiki_dir=wiki_dir,
            cfg=cfg,
            include_llm_lint=include_llm,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")


class WikiMaintainResume(BaseModel):
    thread_id: str
    decision: Literal["apply", "cancel"]
    selected_ids: list[str] = []


@router.post("/wiki/maintain/resume")
async def wiki_maintain_resume(body: WikiMaintainResume, request: Request):
    """Resume an interrupted Wiki Maintenance Agent with human-selected proposals."""
    wiki_dir = request.app.state.wiki_dir
    if not wikimod.is_initialized(wiki_dir):
        raise HTTPException(404, "Wiki not initialized")
    cfg = cfgmod.load_config(request.app.state.config_path)
    try:
        return await wiki_maintainer.resume_wiki_maintenance(
            request.app.state.checkpoints_path,
            thread_id=body.thread_id,
            decision=body.decision,
            selected_ids=body.selected_ids,
            cfg=cfg,
            expected_wiki_dir=wiki_dir,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")


class FixBrokenLink(BaseModel):
    # Field names use _path suffix because `from` is a Python keyword.
    # JSON callers send `from_path` and `to_path`.
    from_path: str
    to_path: str


class WikiRepairOrphan(BaseModel):
    page: str


@router.post("/wiki/repair/orphan")
async def wiki_repair_orphan(body: WikiRepairOrphan, request: Request):
    """LLM-driven repair: find 1-2 partner pages and add bidirectional
    cross-references. Costs tokens — frontend should confirm before calling.
    """
    wiki_dir = request.app.state.wiki_dir
    if not wikimod.is_initialized(wiki_dir):
        raise HTTPException(404, "Wiki not initialized")
    cfg = cfgmod.load_config(request.app.state.config_path)
    try:
        return await wikimod.repair_orphan(wiki_dir, body.page, cfg)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except FileNotFoundError:
        raise HTTPException(404, f"Wiki page not found: {body.page}")
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")


class WikiRepairDiscuss(BaseModel):
    issue: dict


@router.post("/wiki/repair/discuss")
def wiki_repair_discuss(body: WikiRepairDiscuss, request: Request):
    """Create a new conversation seeded for discussing a lint issue
    (typically `contradiction`). The actual two-page wiki content is
    delivered by the regular wiki two-pass retrieval when the user sends
    the first message — we just create the conv + return seed text.
    """
    wiki_dir = request.app.state.wiki_dir
    if not wikimod.is_initialized(wiki_dir):
        raise HTTPException(404, "Wiki not initialized")
    try:
        seed = wikimod.build_contradiction_seed(wiki_dir, body.issue)
    except ValueError as e:
        raise HTTPException(400, str(e))

    tid = topicmod.default_topic_id()
    with db.conn() as c:
        cur = c.execute(
            "INSERT INTO conversations (title, topic_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (seed["title"], tid, db.now(), db.now()),
        )
        cid = cur.lastrowid
        c.commit()
    return {
        "conversation_id": cid,
        "topic_id": tid,
        "title": seed["title"],
        "seed_message": seed["seed_message"],
        "pages": seed["pages"],
    }


class WikiRepairPlan(BaseModel):
    issue: dict


@router.post("/wiki/repair/plan")
async def wiki_repair_plan(body: WikiRepairPlan, request: Request):
    """HITL plan-only repair for `duplicate` lint issues via LangGraph interrupt().
    Persisted in `data/checkpoints.db` so plans survive restarts and support
    feedback-driven replanning via POST /wiki/hitl/resume.
    """
    wiki_dir = request.app.state.wiki_dir
    if not wikimod.is_initialized(wiki_dir):
        raise HTTPException(404, "Wiki not initialized")
    cfg = cfgmod.load_config(request.app.state.config_path)
    issue = body.issue or {}
    category = (issue.get("category") or "").strip()
    if category != "duplicate":
        raise HTTPException(
            400,
            f"plan endpoint only supports category='duplicate' (got {category!r})",
        )
    try:
        return await wiki_hitl.start_wiki_hitl(
            request.app.state.checkpoints_path,
            kind="duplicate_merge",
            wiki_dir=wiki_dir,
            cfg=cfg,
            issue=issue,
            auto_apply=False,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except FileNotFoundError as e:
        raise HTTPException(404, f"Wiki page not found: {e}")
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")


class WikiRepairApply(BaseModel):
    plan_id: str


@router.post("/wiki/repair/apply")
async def wiki_repair_apply(body: WikiRepairApply, request: Request):
    """Apply a previously planned repair (delegates to LangGraph HITL resume)."""
    wiki_dir = request.app.state.wiki_dir
    if not wikimod.is_initialized(wiki_dir):
        raise HTTPException(404, "Wiki not initialized")
    cfg = cfgmod.load_config(request.app.state.config_path)
    try:
        return await wiki_hitl.resume_wiki_hitl(
            request.app.state.checkpoints_path,
            thread_id=body.plan_id,
            decision="approve",
            cfg=cfg,
            expected_wiki_dir=wiki_dir,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")


class WikiHitlResume(BaseModel):
    thread_id: str
    decision: Literal["approve", "replan", "cancel"]
    feedback: str = ""


@router.post("/wiki/hitl/resume")
async def wiki_hitl_resume(body: WikiHitlResume, request: Request):
    """Resume an interrupted HITL Wiki workflow (approve / replan / cancel)."""
    cfg = cfgmod.load_config(request.app.state.config_path)
    try:
        return await wiki_hitl.resume_wiki_hitl(
            request.app.state.checkpoints_path,
            thread_id=body.thread_id,
            decision=body.decision,
            feedback=body.feedback,
            cfg=cfg,
            expected_wiki_dir=request.app.state.wiki_dir,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except FileNotFoundError as e:
        raise HTTPException(404, f"Wiki page not found: {e}")
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")


@router.post("/wiki/migrate/sources-plaintext")
def wiki_migrate_sources_plaintext(request: Request):
    """One-shot migration: convert every page's `## Sources` markdown-link
    entries into plain-text references. Idempotent.
    """
    wiki_dir = request.app.state.wiki_dir
    if not wikimod.is_initialized(wiki_dir):
        raise HTTPException(404, "Wiki not initialized")
    return wikimod.migrate_sources_to_plaintext(wiki_dir)


@router.post("/wiki/fix-broken-link")
def wiki_fix_broken_link(body: FixBrokenLink, request: Request):
    """Strip a broken markdown link from a page, keeping the visible text.

    Idempotent: re-running with the same target after the fix returns
    `removed=0` rather than failing.
    """
    wiki_dir = request.app.state.wiki_dir
    if not wikimod.is_initialized(wiki_dir):
        raise HTTPException(404, "Wiki not initialized")
    try:
        return wikimod.unlink_broken(wiki_dir, body.from_path, body.to_path)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except FileNotFoundError:
        raise HTTPException(404, f"Wiki page not found: {body.from_path}")


# ---------- Chat ----------

class ChatRequest(BaseModel):
    conversation_id: int
    message: str
    sources: list[str] = []
    use_history: bool = True


@router.post("/chat")
async def send_chat(body: ChatRequest, request: Request):
    cfg = cfgmod.load_config(request.app.state.config_path)
    try:
        return await chatmod.run_chat(
            body.conversation_id, body.message, body.sources,
            request.app.state.resources_dir, cfg,
            wiki_dir=request.app.state.wiki_dir,
            use_history=body.use_history,
        )
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")
