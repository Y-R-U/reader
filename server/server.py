"""TTS server — FastAPI + file-backed job queue.

Spawns worker.py on demand, which drains the queue and exits (freeing Kokoro).
Static Reader app is mounted at / from the yru/site/app/reader directory.
"""
from __future__ import annotations
import asyncio
import base64
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from library import Library, ConflictError, TOP_LEVEL_IDS
from voices import VOICES, VOICE_IDS

ROOT = Path(__file__).resolve().parent
DATA_ROOT = Path(os.environ.get("TTS_DATA_DIR", str(ROOT))).expanduser()
VENV_PY = Path(os.environ.get("TTS_VENV_PY", sys.executable)).expanduser()
WORKER_PY = ROOT / "worker.py"
JOBS_DIR = DATA_ROOT / "jobs"
LIBRARY_PATH = DATA_ROOT / "library.json"
PWA_DIR = Path(os.environ.get(
    "TTS_PWA_DIR",
    str(Path.home() / "cc/yru/site/app/pwa/reader"),
)).expanduser()
LOG_PATH = DATA_ROOT / "worker.log"
AUTH_PASSWORD_FILE = Path(os.environ.get(
    "TTS_AUTH_PASSWORD_FILE",
    str(DATA_ROOT / ".reader_password"),
)).expanduser()

ALLOWED_EXTS = {".epub", ".pdf", ".txt"}
MAX_UPLOAD_MB = 64
AUTH_REALM = "Airon Reader"
AUTH_USER = os.environ.get("TTS_AUTH_USER", "reader")
AUTH_DISABLED = os.environ.get("TTS_AUTH_DISABLED", "").lower() in {"1", "true", "yes"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s [server] %(message)s")
log = logging.getLogger("tts-server")

app = FastAPI(title="Airon TTS Server")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://abreader.local",
        "file://",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
)
_worker_proc: subprocess.Popen | None = None
_spawn_lock = asyncio.Lock()
library = Library(LIBRARY_PATH, JOBS_DIR)


ALLOWED_PARENT_PREFIXES = ("f1", "f2", "f3", "f4")  # any folder id starts with one of these (top-level + children)


def _load_auth_password() -> str:
    password = os.environ.get("TTS_AUTH_PASSWORD")
    if password:
        return password
    if AUTH_PASSWORD_FILE.exists():
        return AUTH_PASSWORD_FILE.read_text().strip()
    password = secrets.token_urlsafe(24)
    AUTH_PASSWORD_FILE.write_text(password + "\n")
    try:
        AUTH_PASSWORD_FILE.chmod(0o600)
    except OSError:
        pass
    log.warning("generated Reader auth password at %s", AUTH_PASSWORD_FILE)
    return password


AUTH_PASSWORD = "" if AUTH_DISABLED else _load_auth_password()


def _auth_ok(header: str | None) -> bool:
    if AUTH_DISABLED:
        return True
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        raw = base64.b64decode(header.split(" ", 1)[1], validate=True).decode()
        username, password = raw.split(":", 1)
    except Exception:
        return False
    return (
        hmac.compare_digest(username, AUTH_USER)
        and hmac.compare_digest(password, AUTH_PASSWORD)
    )


@app.middleware("http")
async def require_auth(request: Request, call_next):
    if _auth_ok(request.headers.get("authorization")):
        return await call_next(request)
    return Response(
        "Authentication required\n",
        status_code=401,
        headers={"WWW-Authenticate": f'Basic realm="{AUTH_REALM}"'},
    )


def _job_dir(job_id: str) -> Path:
    if len(job_id) != 32:
        raise HTTPException(404, "job not found")
    try:
        uuid.UUID(hex=job_id)
    except ValueError:
        raise HTTPException(404, "job not found") from None
    return JOBS_DIR / job_id


def _meta_path(job_id: str) -> Path:
    return _job_dir(job_id) / "meta.json"


def _read_meta(job_id: str) -> dict | None:
    try:
        p = _meta_path(job_id)
    except HTTPException:
        return None
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


def _write_meta(job_id: str, meta: dict) -> None:
    p = _meta_path(job_id)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(meta, indent=2))
    tmp.replace(p)


async def _ensure_worker() -> None:
    global _worker_proc
    async with _spawn_lock:
        if _worker_proc is not None and _worker_proc.poll() is None:
            return
        _sweep_orphans()
        log.info("spawning worker subprocess")
        _worker_proc = subprocess.Popen(
            [str(VENV_PY), str(WORKER_PY)],
            cwd=str(ROOT),
            stdout=open(LOG_PATH, "a"),
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def _sweep_orphans() -> None:
    """Any job marked 'processing' when we're about to spawn a worker must be
    from a crashed previous worker — mark it as error so the user can retry."""
    if not JOBS_DIR.exists():
        return
    for d in JOBS_DIR.iterdir():
        if not d.is_dir():
            continue
        meta = _read_meta(d.name)
        if meta and meta.get("state") == "processing":
            meta["state"] = "error"
            meta["error"] = meta.get("error") or "worker crashed — please retry"
            _write_meta(d.name, meta)
            log.warning("swept orphan job %s", d.name)


@app.get("/api/health")
def health() -> dict:
    worker_running = _worker_proc is not None and _worker_proc.poll() is None
    return {"ok": True, "worker_running": worker_running}


@app.get("/api/voices")
def list_voices() -> dict:
    return {"voices": VOICES}


@app.get("/api/jobs")
def list_jobs() -> dict:
    if not JOBS_DIR.exists():
        return {"jobs": []}
    out = []
    for d in sorted(JOBS_DIR.iterdir()):
        if not d.is_dir():
            continue
        meta = _read_meta(d.name)
        if meta:
            out.append(meta)
    out.sort(key=lambda m: m.get("created_at", 0), reverse=True)
    return {"jobs": out}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    meta = _read_meta(job_id)
    if not meta:
        raise HTTPException(404, "job not found")
    return meta


@app.post("/api/convert")
async def create_job(
    file: UploadFile = File(...),
    voice: str = Form("af_heart"),
    speed: float = Form(1.0),
    parent_folder_id: str | None = Form(None),
) -> dict:
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXTS:
        raise HTTPException(400, f"unsupported file type: {ext}")
    if voice not in VOICE_IDS:
        raise HTTPException(400, f"unknown voice: {voice}")
    if not (0.5 <= speed <= 2.0):
        raise HTTPException(400, "speed must be between 0.5 and 2.0")

    job_id = uuid.uuid4().hex
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    safe_name = Path(file.filename or "input").name
    input_path = job_dir / safe_name
    size = 0
    with input_path.open("wb") as f:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_UPLOAD_MB * 1024 * 1024:
                input_path.unlink(missing_ok=True)
                job_dir.rmdir()
                raise HTTPException(413, f"file too large (>{MAX_UPLOAD_MB} MB)")
            f.write(chunk)

    now = time.time()
    meta = {
        "id": job_id,
        "kind": "audio",
        "state": "queued",
        "progress": 0.0,
        "input_filename": safe_name,
        "input_size": size,
        "voice": voice,
        "speed": speed,
        "title": Path(safe_name).stem,
        "author": "",
        "error": None,
        # .txt uploads are editable (re-conversion replaces audio); EPUB/PDF
        # aren't because the source isn't a flat text stream.
        "has_text": ext == ".txt",
        "created_at": now,
        "updated_at": now,
    }
    _write_meta(job_id, meta)
    library.add_item(job_id, parent_folder_id)
    await _ensure_worker()
    return meta


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str) -> dict:
    job_dir = _job_dir(job_id)
    if not job_dir.exists():
        raise HTTPException(404, "job not found")
    meta = _read_meta(job_id) or {}
    if meta.get("state") == "processing":
        raise HTTPException(409, "job is processing, cannot delete")
    shutil.rmtree(job_dir, ignore_errors=True)
    library.remove_item(job_id)
    return {"ok": True}


@app.get("/api/jobs/{job_id}/mp3")
def download_mp3(job_id: str):
    job_dir = _job_dir(job_id)
    meta = _read_meta(job_id) or {}
    if meta.get("state") != "done":
        raise HTTPException(404, "mp3 not ready")
    mp3 = job_dir / "output.mp3"
    if not mp3.exists():
        raise HTTPException(404, "mp3 not ready")
    title = (meta.get("title") or job_id).strip() or job_id
    filename = f"{title}.mp3"
    return FileResponse(
        str(mp3),
        media_type="audio/mpeg",
        filename=filename,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/jobs/{job_id}/segments")
def get_segments(job_id: str):
    job_dir = _job_dir(job_id)
    seg = job_dir / "segments.json"
    if not seg.exists():
        raise HTTPException(404, "segments not available")
    return FileResponse(str(seg), media_type="application/json", headers={"Cache-Control": "no-store"})


@app.get("/api/jobs/{job_id}/stream")
async def stream_job(job_id: str):
    if not _meta_path(job_id).exists():
        raise HTTPException(404, "job not found")

    async def gen() -> AsyncIterator[dict]:
        last = None
        while True:
            meta = _read_meta(job_id)
            if meta is None:
                yield {"event": "error", "data": "job gone"}
                return
            current = (meta.get("state"), round(meta.get("progress", 0) * 1000))
            if current != last:
                yield {"event": "update", "data": json.dumps(meta)}
                last = current
            if meta.get("state") in ("done", "error"):
                return
            await asyncio.sleep(0.5)

    return EventSourceResponse(gen())


# ---- Library tree ----

@app.get("/api/library")
def get_library() -> dict:
    return library.get()


class LibraryPut(BaseModel):
    rev: int
    topLevel: list


@app.put("/api/library")
def put_library(payload: LibraryPut) -> dict:
    try:
        return library.put({"topLevel": payload.topLevel}, expected_rev=payload.rev)
    except ConflictError as e:
        return JSONResponse(
            {"detail": str(e), "current": library.get()},
            status_code=409,
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


# ---- Text items ----

class TextItemCreate(BaseModel):
    title: str
    text: str
    parent_folder_id: str | None = None
    voice: str = "af_heart"


class TextItemUpdate(BaseModel):
    title: str | None = None
    text: str | None = None


def _safe_text_title(title: str) -> str:
    """Title is shown in UI; sanitize lightly for filename use."""
    title = (title or "").strip() or "Untitled"
    return title[:200]


@app.post("/api/items/text")
def create_text_item(payload: TextItemCreate) -> dict:
    if payload.voice not in VOICE_IDS:
        raise HTTPException(400, f"unknown voice: {payload.voice}")
    title = _safe_text_title(payload.title)
    text = payload.text or ""
    if len(text.encode("utf-8")) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f"text too large (>{MAX_UPLOAD_MB} MB)")

    job_id = uuid.uuid4().hex
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    text_path = job_dir / "text.txt"
    text_path.write_text(text, encoding="utf-8")

    now = time.time()
    meta = {
        "id": job_id,
        "kind": "text",
        "state": "draft",  # not queued — Save vs Convert is a separate action
        "progress": 0.0,
        "input_filename": "text.txt",
        "input_size": len(text.encode("utf-8")),
        "voice": payload.voice,
        "speed": 1.0,
        "title": title,
        "author": "",
        "error": None,
        "has_text": True,
        "created_at": now,
        "updated_at": now,
    }
    _write_meta(job_id, meta)
    library.add_item(job_id, payload.parent_folder_id)
    return meta


def _editable_text_path(job_id: str, meta: dict) -> Path:
    """Return the on-disk file backing this item's text. Editor-created items
    use 'text.txt'; uploaded .txt files keep their original filename."""
    fname = meta.get("input_filename") or "text.txt"
    return _job_dir(job_id) / fname


@app.put("/api/items/{job_id}/text")
def update_text_item(job_id: str, payload: TextItemUpdate) -> dict:
    meta = _read_meta(job_id)
    if not meta:
        raise HTTPException(404, "item not found")
    if not meta.get("has_text"):
        raise HTTPException(400, "item has no editable text")
    if meta.get("state") in ("queued", "processing"):
        raise HTTPException(409, "item is converting; wait or cancel first")
    text_path = _editable_text_path(job_id, meta)
    if payload.text is not None:
        text = payload.text
        if len(text.encode("utf-8")) > MAX_UPLOAD_MB * 1024 * 1024:
            raise HTTPException(413, f"text too large (>{MAX_UPLOAD_MB} MB)")
        text_path.write_text(text, encoding="utf-8")
        meta["input_size"] = len(text.encode("utf-8"))
    if payload.title is not None:
        meta["title"] = _safe_text_title(payload.title)
    meta["updated_at"] = time.time()
    _write_meta(job_id, meta)
    return meta


@app.get("/api/items/{job_id}/text")
def get_text_item(job_id: str):
    meta = _read_meta(job_id)
    if not meta or not meta.get("has_text"):
        raise HTTPException(404, "text not found")
    text_path = _editable_text_path(job_id, meta)
    if not text_path.exists():
        raise HTTPException(404, "text not found")
    return {
        "id": job_id,
        "title": meta.get("title", ""),
        "text": text_path.read_text(encoding="utf-8"),
        "voice": meta.get("voice"),
        "state": meta.get("state"),
    }


class ItemConvert(BaseModel):
    voice: str | None = None
    speed: float | None = None


@app.post("/api/items/{job_id}/convert")
async def convert_text_item(job_id: str, payload: ItemConvert | None = None) -> dict:
    meta = _read_meta(job_id)
    if not meta:
        raise HTTPException(404, "item not found")
    if not meta.get("has_text"):
        raise HTTPException(400, "item has no editable text")
    if meta.get("state") in ("queued", "processing"):
        raise HTTPException(409, "item already converting")
    text_path = _editable_text_path(job_id, meta)
    if not text_path.exists():
        raise HTTPException(400, "no text saved")

    voice = (payload.voice if payload and payload.voice else meta.get("voice")) or "af_heart"
    if voice not in VOICE_IDS:
        raise HTTPException(400, f"unknown voice: {voice}")
    speed = float(payload.speed if payload and payload.speed else meta.get("speed", 1.0))
    if not (0.5 <= speed <= 2.0):
        raise HTTPException(400, "speed must be between 0.5 and 2.0")

    # Drop existing audio + segments — they're about to be replaced.
    for name in ("output.mp3", "segments.json"):
        (_job_dir(job_id) / name).unlink(missing_ok=True)

    meta["voice"] = voice
    meta["speed"] = speed
    meta["state"] = "queued"
    meta["progress"] = 0.0
    meta["error"] = None
    meta["updated_at"] = time.time()
    meta.pop("mp3_size", None)
    _write_meta(job_id, meta)
    await _ensure_worker()
    return meta


# ---- Abogen import (read-only scan of Abogen's output dir + copy/transcode) ----
#
# Abogen (audiobook generator on :8808) writes finished audiobooks to
# ~/Library/Caches/abogen/web/uploads/<timestamp>_<title>-<author>/<title>-<author>.mp3
# We scan that directory read-only — never touching the queue dir or the
# running Abogen process — and offer "Import from Abogen" in the Reader UI.
# Imports copy the audio into a Reader job dir (.wav transcoded to .mp3 via ffmpeg).

ABOGEN_UPLOADS_DIR = Path(os.environ.get(
    "ABOGEN_UPLOADS_DIR",
    str(Path.home() / "Library/Caches/abogen/web/uploads"),
)).expanduser()
FFPROBE = os.environ.get("FFPROBE_PATH", "/opt/homebrew/bin/ffprobe")
FFMPEG = os.environ.get("FFMPEG_PATH", "/opt/homebrew/bin/ffmpeg")
_ABOGEN_FOLDER_RE = re.compile(r"^\d{8}-\d{6}_(.+)$")


def _abogen_imported_folders() -> set[str]:
    out: set[str] = set()
    if not JOBS_DIR.exists():
        return out
    for d in JOBS_DIR.iterdir():
        if not d.is_dir():
            continue
        meta = _read_meta(d.name)
        if meta and meta.get("source") == "abogen":
            src = meta.get("source_folder")
            if src:
                out.add(src)
    return out


def _abogen_pick_audio(folder_dir: Path) -> tuple[Path | None, str | None]:
    """Pick the largest .mp3/.wav in folder_dir (Abogen writes one per job)."""
    candidates: list[tuple[Path, str, int]] = []
    for p in folder_dir.iterdir():
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        if ext in (".mp3", ".wav"):
            try:
                candidates.append((p, ext, p.stat().st_size))
            except OSError:
                continue
    if not candidates:
        return None, None
    candidates.sort(key=lambda x: x[2], reverse=True)
    return candidates[0][0], candidates[0][1]


def _ffprobe_meta(path: Path) -> dict:
    """Return {title?, artist?, duration?} from format tags via ffprobe."""
    try:
        proc = subprocess.run(
            [FFPROBE, "-v", "error",
             "-show_entries", "format=duration:format_tags=title,artist",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=15,
        )
        if proc.returncode != 0:
            return {}
        data = json.loads(proc.stdout or "{}")
    except Exception:
        return {}
    fmt = data.get("format") or {}
    tags = fmt.get("tags") or {}
    out: dict = {}
    if isinstance(tags.get("title"), str) and tags["title"].strip():
        out["title"] = tags["title"].strip()
    if isinstance(tags.get("artist"), str) and tags["artist"].strip():
        out["artist"] = tags["artist"].strip()
    try:
        dur = float(fmt.get("duration") or 0)
        if dur > 0:
            out["duration"] = dur
    except (TypeError, ValueError):
        pass
    return out


def _parse_abogen_folder_name(name: str) -> tuple[str, str]:
    """Folder names look like '20260420-214944_The_Best_of_Roald_Dahl-Roald_Dahl'.
    Extract a (title, author) fallback for when ID3 tags are absent."""
    m = _ABOGEN_FOLDER_RE.match(name)
    rest = m.group(1) if m else name
    # Last "-" separates author. Titles with hyphens are ambiguous here, but
    # this is only the fallback; ID3 wins when present.
    if "-" in rest:
        title_part, author_part = rest.rsplit("-", 1)
    else:
        title_part, author_part = rest, ""
    title = title_part.replace("_", " ").strip() or name
    author = author_part.replace("_", " ").strip()
    return title, author


def _safe_abogen_folder(name: str) -> Path:
    """Validate that `name` resolves to a direct child of the uploads dir."""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise HTTPException(400, "invalid folder name")
    candidate = (ABOGEN_UPLOADS_DIR / name).resolve()
    parent = ABOGEN_UPLOADS_DIR.resolve()
    try:
        candidate.relative_to(parent)
    except ValueError:
        raise HTTPException(400, "folder outside abogen uploads dir") from None
    if candidate.parent != parent:
        raise HTTPException(400, "folder must be a direct child of uploads") from None
    if not candidate.is_dir():
        raise HTTPException(404, "abogen folder not found")
    return candidate


@app.get("/api/abogen/completed")
def list_abogen_completed() -> dict:
    if not ABOGEN_UPLOADS_DIR.exists():
        return {"items": [], "available": False}
    imported = _abogen_imported_folders()
    items = []
    for d in sorted(ABOGEN_UPLOADS_DIR.iterdir()):
        if not d.is_dir() or d.name in imported:
            continue
        audio, ext = _abogen_pick_audio(d)
        if not audio:
            continue
        try:
            stat = audio.stat()
        except OSError:
            continue
        title_fb, author_fb = _parse_abogen_folder_name(d.name)
        tags = _ffprobe_meta(audio)
        items.append({
            "folder": d.name,
            "title": tags.get("title") or title_fb,
            "author": tags.get("artist") or author_fb,
            "size_bytes": stat.st_size,
            "mtime": stat.st_mtime,
            "ext": ext,
            "duration": tags.get("duration"),
        })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {"items": items, "available": True}


class AbogenImport(BaseModel):
    folder: str
    parent_folder_id: str | None = None


@app.post("/api/abogen/import")
def import_abogen(payload: AbogenImport) -> dict:
    src_dir = _safe_abogen_folder(payload.folder)
    if payload.folder in _abogen_imported_folders():
        raise HTTPException(409, "already imported")
    audio, ext = _abogen_pick_audio(src_dir)
    if not audio:
        raise HTTPException(404, "no audio in folder")

    job_id = uuid.uuid4().hex
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    out_mp3 = job_dir / "output.mp3"
    try:
        if ext == ".mp3":
            shutil.copyfile(audio, out_mp3)
        else:  # .wav -> mp3 via ffmpeg
            proc = subprocess.run(
                [FFMPEG, "-y", "-loglevel", "error", "-i", str(audio),
                 "-codec:a", "libmp3lame", "-b:a", "128k", str(out_mp3)],
                capture_output=True, text=True, timeout=900,
            )
            if proc.returncode != 0:
                raise HTTPException(500, f"ffmpeg failed: {(proc.stderr or '')[:200]}")
    except HTTPException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(500, f"import failed: {e}") from e

    title_fb, author_fb = _parse_abogen_folder_name(payload.folder)
    tags = _ffprobe_meta(out_mp3)
    size = out_mp3.stat().st_size
    now = time.time()
    meta = {
        "id": job_id,
        "kind": "audio",
        "state": "done",
        "progress": 1.0,
        "input_filename": audio.name,
        "input_size": size,
        "voice": "abogen",
        "speed": 1.0,
        "title": tags.get("title") or title_fb,
        "author": tags.get("artist") or author_fb,
        "error": None,
        "has_text": False,
        "has_segments": False,
        "mp3_size": size,
        "duration": tags.get("duration"),
        "source": "abogen",
        "source_folder": payload.folder,
        "created_at": now,
        "updated_at": now,
    }
    _write_meta(job_id, meta)
    library.add_item(job_id, payload.parent_folder_id)
    return meta


# ---- Voice notes (per-book annotations recorded in the Reader UI) ----
#
# The Reader records short voice memos against a book at a specific paragraph +
# timestamp. The browser uploads webm/opus (the only format MediaRecorder
# reliably produces); we transcode to mp3 via ffmpeg and stash the result at
# jobs/<book_id>/notes/<note_id>/note.mp3 + meta.json so it lives alongside the
# book and gets cleaned up on book delete.

NOTES_COLLISION_WINDOW = 0.5  # seconds — within this, treat as same position
NOTES_BUMP_SECONDS = 1.0


def _book_dir_or_404(book_id: str) -> Path:
    """Like _job_dir but raises 404 if the book doesn't actually exist."""
    job_dir = _job_dir(book_id)
    if not (job_dir / "meta.json").exists():
        raise HTTPException(404, "book not found")
    return job_dir


def _notes_dir(book_id: str) -> Path:
    return _book_dir_or_404(book_id) / "notes"


def _note_dir(book_id: str, note_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", note_id):
        raise HTTPException(404, "note not found")
    return _notes_dir(book_id) / note_id


def _list_notes_meta(book_id: str) -> list[dict]:
    notes_dir = _book_dir_or_404(book_id) / "notes"
    if not notes_dir.exists():
        return []
    out: list[dict] = []
    for d in notes_dir.iterdir():
        if not d.is_dir():
            continue
        mp = d / "meta.json"
        if not mp.exists():
            continue
        try:
            out.append(json.loads(mp.read_text()))
        except Exception:
            continue
    out.sort(key=lambda n: n.get("position_seconds", 0))
    return out


def _resolve_note_position(existing: list[dict], requested: float) -> float:
    """If `requested` collides with an existing note within the window, bump it
    just past the highest colliding entry. Iterate so a chain of nearby notes
    (e.g. 10s and 11s already exist; new at 10s would land on 11s and clash)
    keeps bumping until the slot is clear."""
    positions = sorted(float(n.get("position_seconds", 0)) for n in existing)
    pos = requested
    # Cap iterations defensively — practical chains are short, and we never
    # want this to spin if the data is somehow degenerate.
    for _ in range(64):
        nearby = [p for p in positions if abs(p - pos) <= NOTES_COLLISION_WINDOW]
        if not nearby:
            return pos
        pos = max(nearby) + NOTES_BUMP_SECONDS
    return pos


def _audio_duration_seconds(path: Path) -> float | None:
    meta = _ffprobe_meta(path)
    return meta.get("duration")


@app.get("/api/notes/{book_id}")
def list_notes(book_id: str) -> dict:
    return {"notes": _list_notes_meta(book_id)}


@app.post("/api/notes/{book_id}")
async def create_note(
    book_id: str,
    audio: UploadFile = File(...),
    position_seconds: float = Form(...),
    paragraph_index: int = Form(-1),
    paragraph_text: str = Form(""),
) -> dict:
    notes_dir = _notes_dir(book_id)
    notes_dir.mkdir(parents=True, exist_ok=True)

    note_id = uuid.uuid4().hex
    note_dir = notes_dir / note_id
    note_dir.mkdir(parents=True, exist_ok=False)

    # Pick a source extension we can hand to ffmpeg unchanged. webm/ogg/m4a/mp3
    # are all fine; default to webm since MediaRecorder produces that on
    # Chrome/Android-WebView.
    src_ext = Path(audio.filename or "").suffix.lower() or ".webm"
    if src_ext not in (".webm", ".ogg", ".oga", ".m4a", ".mp4", ".mp3", ".wav"):
        src_ext = ".webm"
    src_path = note_dir / f"input{src_ext}"
    size = 0
    try:
        with src_path.open("wb") as f:
            while True:
                chunk = await audio.read(1024 * 256)
                if not chunk:
                    break
                size += len(chunk)
                if size > 10 * 1024 * 1024:  # 10 MB ceiling — voice notes are short
                    raise HTTPException(413, "voice note too large (>10 MB)")
                f.write(chunk)

        out_mp3 = note_dir / "note.mp3"
        if src_ext == ".mp3":
            shutil.move(src_path, out_mp3)
        else:
            proc = subprocess.run(
                [FFMPEG, "-y", "-loglevel", "error", "-i", str(src_path),
                 "-codec:a", "libmp3lame", "-b:a", "96k", str(out_mp3)],
                capture_output=True, text=True, timeout=60,
            )
            if proc.returncode != 0:
                raise HTTPException(500, f"ffmpeg failed: {(proc.stderr or '')[:200]}")
            src_path.unlink(missing_ok=True)
    except HTTPException:
        shutil.rmtree(note_dir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(note_dir, ignore_errors=True)
        raise HTTPException(500, f"save failed: {e}") from e

    existing = _list_notes_meta(book_id)
    resolved_pos = _resolve_note_position(existing, float(position_seconds))
    duration = _audio_duration_seconds(out_mp3)
    now = time.time()
    meta = {
        "id": note_id,
        "book_id": book_id,
        "position_seconds": resolved_pos,
        "paragraph_index": int(paragraph_index),
        "paragraph_text": (paragraph_text or "")[:2000],
        "duration_seconds": duration,
        "size_bytes": out_mp3.stat().st_size,
        "created_at": now,
        "updated_at": now,
    }
    (note_dir / "meta.json").write_text(json.dumps(meta, indent=2))
    return meta


class NoteUpdate(BaseModel):
    paragraph_text: str | None = None


@app.put("/api/notes/{book_id}/{note_id}")
def update_note(book_id: str, note_id: str, payload: NoteUpdate) -> dict:
    note_dir = _note_dir(book_id, note_id)
    meta_path = note_dir / "meta.json"
    if not meta_path.exists():
        raise HTTPException(404, "note not found")
    meta = json.loads(meta_path.read_text())
    if payload.paragraph_text is not None:
        meta["paragraph_text"] = payload.paragraph_text[:2000]
    meta["updated_at"] = time.time()
    meta_path.write_text(json.dumps(meta, indent=2))
    return meta


@app.put("/api/notes/{book_id}/{note_id}/audio")
async def replace_note_audio(
    book_id: str,
    note_id: str,
    audio: UploadFile = File(...),
) -> dict:
    """Re-record: replace the audio blob, keep the metadata (position,
    paragraph_text, etc.). The note's position doesn't move on re-record."""
    note_dir = _note_dir(book_id, note_id)
    meta_path = note_dir / "meta.json"
    if not meta_path.exists():
        raise HTTPException(404, "note not found")

    src_ext = Path(audio.filename or "").suffix.lower() or ".webm"
    if src_ext not in (".webm", ".ogg", ".oga", ".m4a", ".mp4", ".mp3", ".wav"):
        src_ext = ".webm"
    src_path = note_dir / f"input{src_ext}"
    size = 0
    try:
        with src_path.open("wb") as f:
            while True:
                chunk = await audio.read(1024 * 256)
                if not chunk:
                    break
                size += len(chunk)
                if size > 10 * 1024 * 1024:
                    raise HTTPException(413, "voice note too large (>10 MB)")
                f.write(chunk)

        out_mp3 = note_dir / "note.mp3"
        out_mp3.unlink(missing_ok=True)
        if src_ext == ".mp3":
            shutil.move(src_path, out_mp3)
        else:
            proc = subprocess.run(
                [FFMPEG, "-y", "-loglevel", "error", "-i", str(src_path),
                 "-codec:a", "libmp3lame", "-b:a", "96k", str(out_mp3)],
                capture_output=True, text=True, timeout=60,
            )
            if proc.returncode != 0:
                raise HTTPException(500, f"ffmpeg failed: {(proc.stderr or '')[:200]}")
            src_path.unlink(missing_ok=True)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"save failed: {e}") from e

    meta = json.loads(meta_path.read_text())
    meta["duration_seconds"] = _audio_duration_seconds(out_mp3)
    meta["size_bytes"] = out_mp3.stat().st_size
    meta["updated_at"] = time.time()
    meta_path.write_text(json.dumps(meta, indent=2))
    return meta


@app.get("/api/notes/{book_id}/{note_id}/audio.mp3")
def get_note_audio(book_id: str, note_id: str):
    note_dir = _note_dir(book_id, note_id)
    mp3 = note_dir / "note.mp3"
    if not mp3.exists():
        raise HTTPException(404, "note audio not found")
    return FileResponse(
        str(mp3), media_type="audio/mpeg",
        headers={"Cache-Control": "no-store"},
    )


@app.delete("/api/notes/{book_id}/{note_id}")
def delete_note(book_id: str, note_id: str) -> dict:
    note_dir = _note_dir(book_id, note_id)
    if not note_dir.exists():
        raise HTTPException(404, "note not found")
    shutil.rmtree(note_dir, ignore_errors=True)
    return {"ok": True}


# --- Static PWA mount (serves the reader site) ---
if PWA_DIR.exists():
    app.mount("/", StaticFiles(directory=str(PWA_DIR), html=True), name="pwa")
else:
    log.warning("PWA dir %s not found — static mount skipped", PWA_DIR)


def main() -> None:
    import uvicorn
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    _sweep_orphans()
    uvicorn.run(
        "server:app",
        host=os.environ.get("TTS_HOST", "0.0.0.0"),
        port=int(os.environ.get("TTS_PORT", "7865")),
        log_level="info",
    )


if __name__ == "__main__":
    main()
