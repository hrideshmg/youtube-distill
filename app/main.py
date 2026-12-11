import asyncio
import html
import json
import os
import re
import sqlite3
from pathlib import Path

import markdown
import sentry_sdk
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from yt_dlp.extractor.youtube import YoutubeIE

from app import pipeline

# No-op when SENTRY_DSN is unset, so local runs send nothing.
sentry_sdk.init(dsn=os.environ.get("SENTRY_DSN"))

JOBS_DIR = Path("data/jobs")
JOBS_DIR.mkdir(parents=True, exist_ok=True)

# NOTE: one shared connection, only touched from the event loop thread
# (pipeline step callbacks run there too). Writes are tiny, so blocking
# the loop briefly is fine for a local tool.
db = sqlite3.connect("data/distill.db", check_same_thread=False, isolation_level=None)
db.row_factory = sqlite3.Row
db.execute("""
    CREATE TABLE IF NOT EXISTS jobs (
        video_id   TEXT PRIMARY KEY,
        status     TEXT NOT NULL,  -- running | done | error
        step       TEXT,
        error      TEXT,
        markdown   TEXT,
        title      TEXT,  -- original YouTube title
        thumbnail  TEXT,  -- thumbnail URL
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
""")
# Databases created before title/thumbnail existed. Their rows get backfilled lazily in get_job.
_cols = {r["name"] for r in db.execute("PRAGMA table_info(jobs)")}
for _col in ("title", "thumbnail"):
    if _col not in _cols:
        db.execute(f"ALTER TABLE jobs ADD COLUMN {_col} TEXT")
# Anything still "running" was killed by a restart; mark it so it can be retried.
db.execute("UPDATE jobs SET status = 'error', error = 'Interrupted by server restart' WHERE status = 'running'")

app = FastAPI()
_tasks: set[asyncio.Task] = set()  # keep references so tasks aren't GC'd mid-run


class JobRequest(BaseModel):
    url: str
    regenerate: bool = False


def video_id_from_url(url: str) -> str | None:
    # NOTE: _match_valid_url is a semi-private yt-dlp API. It matches watch,
    # youtu.be, shorts, and watch?v=..&list=.. URLs offline (no network call).
    m = YoutubeIE._match_valid_url(url)
    return m and m.group("id")


def render_markdown(md: str) -> str:
    # arithmatex shields \( \) / \[ \] / \begin{} maths from Markdown (which would
    # otherwise eat backslashes and underscores) and leaves the LaTeX for KaTeX in
    # the browser. $ delimiters are off so prices like "$5" stay plain text.
    return markdown.markdown(
        md,
        extensions=["fenced_code", "tables", "pymdownx.arithmatex"],
        extension_configs={
            "pymdownx.arithmatex": {"generic": True, "inline_syntax": ["round"], "block_syntax": ["square", "begin"]}
        },
    )


def update_job(video_id: str, **fields):
    cols = ", ".join(f"{k} = ?" for k in fields)
    db.execute(
        f"UPDATE jobs SET {cols}, updated_at = CURRENT_TIMESTAMP WHERE video_id = ?",
        (*fields.values(), video_id),
    )


@app.post("/api/jobs")
async def create_job(req: JobRequest):
    video_id = video_id_from_url(req.url)
    if not video_id:
        raise HTTPException(400, "Not a YouTube video URL")

    # No await between this check and the insert, so concurrent requests
    # for the same video can't both start a run.
    row = db.execute("SELECT status FROM jobs WHERE video_id = ?", (video_id,)).fetchone()
    if row and (row["status"] == "running" or (row["status"] == "done" and not req.regenerate)):
        return {"id": video_id}

    # Upsert rather than replace, so the previous article survives until the
    # new run succeeds (a failed regenerate keeps the old markdown).
    db.execute(
        """INSERT INTO jobs (video_id, status, step) VALUES (?, 'running', 'Starting')
           ON CONFLICT (video_id) DO UPDATE SET status = 'running', step = 'Starting', error = NULL""",
        (video_id,),
    )
    task = asyncio.create_task(_run(video_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"id": video_id}


@app.get("/api/jobs")
async def list_jobs():
    rows = db.execute("SELECT video_id, status, title, markdown, updated_at FROM jobs ORDER BY updated_at DESC").fetchall()
    return [
        {
            "id": r["video_id"],
            "status": r["status"],
            # Original YouTube title; rows not yet backfilled fall back to the generated heading.
            "title": r["title"] or (m.group(1) if (m := re.match(r"#\s+(.+)", r["markdown"] or "")) else None),
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


@app.get("/api/jobs/{video_id}")
async def get_job(video_id: str):
    row = db.execute("SELECT * FROM jobs WHERE video_id = ?", (video_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Unknown job")
    md = row["markdown"]
    title, thumbnail = row["title"], row["thumbnail"]
    if row["status"] == "done" and not title:
        # Article generated before we stored video metadata: fetch it once.
        # Best-effort, so a network failure doesn't block reading the article.
        try:
            info = await asyncio.to_thread(pipeline.fetch_info, f"https://www.youtube.com/watch?v={video_id}")
            title, thumbnail = info.get("title"), info.get("thumbnail")
            db.execute(
                "UPDATE jobs SET title = ?, thumbnail = ? WHERE video_id = ?", (title, thumbnail, video_id)
            )
        except Exception:
            pass
    return {
        "status": row["status"],
        "step": row["step"],
        "error": row["error"],
        "title": title,
        "thumbnail": thumbnail,
        # NOTE: rendered HTML is inserted as-is by the page. It's our own LLM
        # output, but raw HTML in it isn't sanitised — fine for local use.
        "article_html": render_markdown(md) if md else None,
    }


async def _run(video_id: str):
    # Canonical URL so yt-dlp never treats a &list= URL as a playlist.
    url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        md, info = await pipeline.run(
            url, JOBS_DIR / video_id, f"/files/{video_id}", lambda s: update_job(video_id, step=s)
        )
        update_job(
            video_id, status="done", markdown=md, title=info.get("title"), thumbnail=info.get("thumbnail")
        )
    except Exception as e:
        # Handled here, so Sentry's FastAPI integration never sees it.
        row = db.execute("SELECT step FROM jobs WHERE video_id = ?", (video_id,)).fetchone()
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("video_id", video_id)
            scope.set_tag("step", row["step"] if row else None)
            sentry_sdk.capture_exception(e)
        update_job(video_id, status="error", error=str(e) or type(e).__name__)


SITE = "https://ytdistill.hrideshmg.com"


def _description(article_html: str) -> str:
    # First real paragraph as plain text (skips figure-only paragraphs), cut at a word near 155 chars.
    for p in re.findall(r"<p>(.*?)</p>", article_html, re.S):
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", "", p)).split())
        if len(text) > 40:
            return text if len(text) <= 155 else text[:155].rsplit(" ", 1)[0] + "…"
    return ""


@app.get("/", response_class=HTMLResponse)
async def index(v: str | None = None):
    # Same page as before, but an article link (/?v=ID) arrives with its own title,
    # description, canonical and article text, so crawlers don't need to run JS.
    # The page script still polls and re-renders it (maths, TOC) as it always did.
    page = Path("static/index.html").read_text()
    if not v:
        return page
    row = db.execute("SELECT markdown, title, thumbnail FROM jobs WHERE video_id = ?", (v,)).fetchone()
    if not row or not row["markdown"]:
        # Unknown or not finished yet: the script shows progress or the error; keep it out of the index.
        noindex = page.replace("<head>", '<head>\n  <meta name="robots" content="noindex">', 1)
        return HTMLResponse(noindex, status_code=200 if row else 404)

    md = row["markdown"]
    article_html = render_markdown(md)
    heading = m.group(1).strip() if (m := re.match(r"#\s+(.+)", md)) else (row["title"] or v)
    title = html.escape(f"{heading} | youtube-distill")
    desc = html.escape(_description(article_html))
    url = f"{SITE}/?v={html.escape(v)}"
    ld = {
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": heading,
        "description": _description(article_html),
        "url": url,
        "isBasedOn": f"https://www.youtube.com/watch?v={v}",
    }
    if row["thumbnail"]:
        ld["image"] = row["thumbnail"]
    # </ inside JSON would end the script tag early.
    ld_json = json.dumps(ld).replace("</", "<\\/")

    for old, new in [
        (re.search(r"<title>.*?</title>", page).group(0), f"<title>{title}</title>"),
        (re.search(r'<meta name="description" content="[^"]*">', page).group(0),
         f'<meta name="description" content="{desc}">'),
        (re.search(r'<meta property="og:title" content="[^"]*">', page).group(0),
         f'<meta property="og:title" content="{html.escape(heading)}">'),
        (re.search(r'<meta property="og:description" content="[^"]*">', page).group(0),
         f'<meta property="og:description" content="{desc}">'),
        ('<meta property="og:type" content="website">', '<meta property="og:type" content="article">'),
        (f'<meta property="og:url" content="{SITE}/">', f'<meta property="og:url" content="{url}">'),
        (f'<link rel="canonical" href="{SITE}/">',
         f'<link rel="canonical" href="{url}">\n  <script type="application/ld+json">{ld_json}</script>'),
        ('<section id="about">', '<section id="about" hidden>'),
        ('<article id="article" hidden></article>', f'<article id="article">{article_html}</article>'),
    ]:
        page = page.replace(old, new, 1)
    return page


@app.get("/sitemap.xml")
async def sitemap():
    # Every finished article, including ones whose last regenerate failed (they still show the old one).
    rows = db.execute("SELECT video_id, updated_at FROM jobs WHERE markdown IS NOT NULL ORDER BY updated_at DESC")
    urls = [f"<url><loc>{SITE}/</loc></url>"] + [
        f"<url><loc>{SITE}/?v={html.escape(r['video_id'])}</loc><lastmod>{r['updated_at'][:10]}</lastmod></url>"
        for r in rows
    ]
    body = '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    return Response(body + "\n".join(urls) + "\n</urlset>\n", media_type="application/xml")


app.mount("/files", StaticFiles(directory=JOBS_DIR), name="files")
app.mount("/", StaticFiles(directory="static", html=True), name="static")
