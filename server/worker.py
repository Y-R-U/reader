"""TTS worker subprocess.

Drains the jobs queue, encodes one MP3 per book, exits when nothing is queued.
The server respawns this process when a new job arrives — so a cold queue ==
no Kokoro weights in RAM.
"""
from __future__ import annotations
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

from parser import parse as parse_book
from voices import CUSTOM_VOICE_MAP

ROOT = Path(__file__).resolve().parent
DATA_ROOT = Path(os.environ.get("TTS_DATA_DIR", str(ROOT))).expanduser()
JOBS_DIR = DATA_ROOT / "jobs"
PRONUNCIATIONS_PATH = ROOT / "pronunciations.json"
TEXT_CLEANUP_PATH = ROOT / "text_cleanup.json"
SAMPLE_RATE = 24_000
MP3_BITRATE = "96k"


def _find_ffmpeg() -> str:
    for candidate in (
        shutil.which("ffmpeg"),
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/usr/bin/ffmpeg",
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    raise FileNotFoundError("ffmpeg binary not found (install via `brew install ffmpeg`)")


FFMPEG = _find_ffmpeg()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [worker %(process)d] %(message)s",
)
log = logging.getLogger("worker")

_stop = False
def _on_term(signum, _frame):  # noqa: ARG001
    global _stop
    _stop = True
    log.info("signal %d received, stopping after current job", signum)
signal.signal(signal.SIGTERM, _on_term)
signal.signal(signal.SIGINT, _on_term)


def _load_meta(job_dir: Path) -> dict:
    with (job_dir / "meta.json").open() as f:
        return json.load(f)


def _save_meta(job_dir: Path, meta: dict) -> None:
    meta["updated_at"] = time.time()
    tmp = job_dir / "meta.json.tmp"
    with tmp.open("w") as f:
        json.dump(meta, f, indent=2)
    tmp.replace(job_dir / "meta.json")


def _next_queued() -> Path | None:
    dirs = []
    for d in JOBS_DIR.iterdir():
        if not d.is_dir():
            continue
        meta_path = d / "meta.json"
        if not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text())
        except Exception:
            continue
        if meta.get("state") == "queued":
            dirs.append((meta.get("created_at", 0), d))
    dirs.sort()
    return dirs[0][1] if dirs else None


def _lang_for_voice(voice: str) -> str:
    # Kokoro lang codes: 'a' American, 'b' British.
    if voice in CUSTOM_VOICE_MAP:
        return CUSTOM_VOICE_MAP[voice]["lang"]
    return "b" if voice.startswith("b") else "a"


def _resolve_voice(voice_id: str, pipe):
    """Return whatever to pass as KPipeline's `voice` arg — either the id
    string (for built-in voices) or a blended tensor (for custom voices)."""
    cv = CUSTOM_VOICE_MAP.get(voice_id)
    if cv is None:
        return voice_id
    import torch  # local import keeps top-of-file lean
    blend = None
    for name, weight in cv["blend"]:
        pack = pipe.load_single_voice(name)
        contrib = pack * float(weight)
        blend = contrib if blend is None else blend + contrib
    return blend


_pronun_cache = None
def _load_pronunciations():
    global _pronun_cache
    if _pronun_cache is not None:
        return _pronun_cache
    if not PRONUNCIATIONS_PATH.exists():
        _pronun_cache = {}
        return _pronun_cache
    try:
        import json
        raw = json.loads(PRONUNCIATIONS_PATH.read_text())
        if "global" in raw or "voices" in raw:
            global_entries = raw.get("global", {})
            voice_entries = raw.get("voices", {})
        else:
            global_entries = raw
            voice_entries = {}
        _pronun_cache = {
            "global": _normalize_pronunciation_entries(global_entries),
            "voices": {
                voice_id: _normalize_pronunciation_entries(entries)
                for voice_id, entries in voice_entries.items()
                if isinstance(entries, dict)
            },
        }
    except Exception as e:
        log.warning("pronunciations.json parse failed: %s", e)
        _pronun_cache = {"global": {}, "voices": {}}
    return _pronun_cache


def _normalize_pronunciation_entries(entries: dict) -> dict:
    # Each entry is either a plain string (case-insensitive match) or an
    # object {"to": "...", "case": "sensitive"|"insensitive"}. We split into
    # two buckets so the matcher can apply two passes.
    insensitive: dict = {}
    sensitive: dict = {}
    if not isinstance(entries, dict):
        return {"insensitive": insensitive, "sensitive": sensitive}
    for k, v in entries.items():
        if not k or not v:
            continue
        if isinstance(v, str):
            insensitive[k.lower()] = v
        elif isinstance(v, dict):
            target = v.get("to")
            if not target:
                continue
            if v.get("case") == "sensitive":
                sensitive[k] = target
            else:
                insensitive[k.lower()] = target
    return {"insensitive": insensitive, "sensitive": sensitive}


def _apply_pronunciations(text: str, voice: str | None = None) -> str:
    import re
    config = _load_pronunciations()
    g = config.get("global", {"insensitive": {}, "sensitive": {}})
    insensitive = dict(g.get("insensitive", {}))
    sensitive = dict(g.get("sensitive", {}))
    if voice:
        v = config.get("voices", {}).get(voice, {"insensitive": {}, "sensitive": {}})
        insensitive.update(v.get("insensitive", {}))
        sensitive.update(v.get("sensitive", {}))

    # Case-sensitive pass runs first so e.g. "LED" gets rewritten before
    # any insensitive rule could match "led" as a word.
    if sensitive:
        pattern = re.compile(
            r"\b(" + "|".join(re.escape(k) for k in sensitive.keys()) + r")\b"
        )
        text = pattern.sub(lambda m: sensitive[m.group(0)], text)

    if insensitive:
        pattern = re.compile(
            r"\b(" + "|".join(re.escape(k) for k in insensitive.keys()) + r")\b",
            re.IGNORECASE,
        )
        text = pattern.sub(lambda m: insensitive[m.group(0).lower()], text)

    return text


_cleanup_cache = None
def _load_text_cleanup():
    global _cleanup_cache
    if _cleanup_cache is not None:
        return _cleanup_cache
    if not TEXT_CLEANUP_PATH.exists():
        _cleanup_cache = {"remove_phrases": []}
        return _cleanup_cache
    try:
        import json
        raw = json.loads(TEXT_CLEANUP_PATH.read_text())
        remove_phrases = raw.get("remove_phrases", [])
        _cleanup_cache = {
            "remove_phrases": [
                str(phrase).strip()
                for phrase in remove_phrases
                if str(phrase).strip()
            ],
        }
    except Exception as e:
        log.warning("text_cleanup.json parse failed: %s", e)
        _cleanup_cache = {"remove_phrases": []}
    return _cleanup_cache


def _apply_text_cleanup(text: str) -> str:
    import re
    config = _load_text_cleanup()
    for phrase in config.get("remove_phrases", []):
        # Remove standalone watermark lines first, then inline occurrences.
        line_pattern = re.compile(r"(?im)^[^\S\r\n]*" + re.escape(phrase) + r"[^\S\r\n]*$")
        text = line_pattern.sub("", text)
        text = re.sub(re.escape(phrase), "", text, flags=re.IGNORECASE)
    text = re.sub(r"(?<=\S)[ \t]*(?:\r?\n)+[ \t]*(['\"’”])(?=\s|$|[.,!?;:])", r"\1", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _ffmpeg_encode_process(output_mp3: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [
            FFMPEG, "-y", "-hide_banner", "-loglevel", "warning",
            "-f", "f32le", "-ar", str(SAMPLE_RATE), "-ac", "1",
            "-i", "-",
            "-codec:a", "libmp3lame", "-b:a", MP3_BITRATE,
            str(output_mp3),
        ],
        stdin=subprocess.PIPE,
    )


def _process(job_dir: Path, pipelines: dict) -> None:
    from kokoro import KPipeline  # heavy import, lazy

    meta = _load_meta(job_dir)
    meta["state"] = "processing"
    meta["progress"] = 0.0
    meta["started_at"] = time.time()
    _save_meta(job_dir, meta)
    log.info("job %s: %s (%s)", meta["id"], meta.get("title") or meta["input_filename"], meta["voice"])

    input_path = job_dir / meta["input_filename"]
    try:
        if meta.get("has_text") and input_path.name == "text.txt":
            # Text item: read the textarea content directly. No parser, no
            # title/author extraction — those come from the meta the user set.
            from parser import ParsedBook
            raw = input_path.read_text(encoding="utf-8")
            book = ParsedBook(title=meta.get("title", ""), author=meta.get("author", ""), text=raw)
        else:
            book = parse_book(input_path)
    except Exception as e:
        meta["state"] = "error"
        meta["error"] = f"parse failed: {e}"
        _save_meta(job_dir, meta)
        log.exception("parse failed for %s", meta["id"])
        return

    if book.title and not meta.get("title"):
        meta["title"] = book.title
    if book.author and not meta.get("author"):
        meta["author"] = book.author
    voice = meta["voice"]
    speed = float(meta.get("speed", 1.0))
    lang = _lang_for_voice(voice)
    pipe = pipelines.get(lang)
    if pipe is None:
        pipe = KPipeline(lang_code=lang, repo_id="hexgrad/Kokoro-82M")
        pipelines[lang] = pipe

    text = _apply_text_cleanup(book.text)
    text = _apply_pronunciations(text, voice)
    voice_arg = _resolve_voice(voice, pipe)

    total_chars = max(1, len(text))
    meta["total_chars"] = total_chars
    _save_meta(job_dir, meta)

    output_mp3 = job_dir / "output.mp3"
    segments_path = job_dir / "segments.json"
    processed = 0
    last_save = time.time()
    ffmpeg = None
    # Cumulative sample count = duration * SAMPLE_RATE; each segment lives in
    # [t_prev, t_now]. We capture this so the player can highlight the active
    # phrase as the audio plays.
    segments_log: list[dict] = []
    cum_samples = 0
    try:
        ffmpeg = _ffmpeg_encode_process(output_mp3)
        for segment in pipe(text, voice=voice_arg, speed=speed):
            if _stop:
                raise RuntimeError("worker interrupted")
            audio = getattr(segment, "audio", None)
            if audio is None:
                continue
            arr = np.asarray(audio, dtype=np.float32)
            if arr.size == 0:
                continue
            ffmpeg.stdin.write(arr.tobytes())
            seg_text = (getattr(segment, "graphemes", "") or "").strip()
            t_start = cum_samples / SAMPLE_RATE
            cum_samples += int(arr.size)
            t_end = cum_samples / SAMPLE_RATE
            if seg_text:
                segments_log.append({
                    "start": round(t_start, 3),
                    "end": round(t_end, 3),
                    "text": seg_text,
                })
            processed += len(getattr(segment, "graphemes", "") or "")
            now = time.time()
            if now - last_save > 0.5:
                meta["progress"] = min(0.99, processed / total_chars)
                _save_meta(job_dir, meta)
                last_save = now
        ffmpeg.stdin.close()
        rc = ffmpeg.wait(timeout=300)
        if rc != 0:
            raise RuntimeError(f"ffmpeg exit {rc}")
        # Persist segments before flipping state to done — the client looks
        # for the file as soon as it sees state == "done".
        try:
            segments_path.write_text(json.dumps(segments_log))
        except Exception:
            log.exception("failed to write segments.json for %s", meta["id"])
        meta["state"] = "done"
        meta["progress"] = 1.0
        meta["completed_at"] = time.time()
        meta["mp3_size"] = output_mp3.stat().st_size
        meta["has_segments"] = bool(segments_log)
        _save_meta(job_dir, meta)
        log.info("job %s: done (%.1f MB, %d segments)", meta["id"], meta["mp3_size"] / 1024 / 1024, len(segments_log))
    except Exception as e:
        if ffmpeg is not None:
            try: ffmpeg.kill()
            except Exception: pass
        meta["state"] = "error"
        meta["error"] = str(e)
        _save_meta(job_dir, meta)
        log.exception("job %s failed", meta["id"])


def main() -> int:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    pipelines: dict = {}
    drained = 0
    while not _stop:
        job_dir = _next_queued()
        if job_dir is None:
            break
        _process(job_dir, pipelines)
        drained += 1
    log.info("queue drained (%d job(s) processed), exiting to free memory", drained)
    return 0


if __name__ == "__main__":
    sys.exit(main())
