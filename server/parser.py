"""Extract plain text + metadata from EPUB, PDF, or TXT files."""
from __future__ import annotations
import re
from dataclasses import dataclass
from pathlib import Path

import ebooklib
from ebooklib import epub
from bs4 import BeautifulSoup
from pypdf import PdfReader


@dataclass
class ParsedBook:
    title: str
    author: str
    text: str


def parse(path: Path) -> ParsedBook:
    ext = path.suffix.lower()
    if ext == ".epub":
        return _parse_epub(path)
    if ext == ".pdf":
        return _parse_pdf(path)
    if ext == ".txt":
        return _parse_txt(path)
    raise ValueError(f"Unsupported file type: {ext}")


def _parse_epub(path: Path) -> ParsedBook:
    book = epub.read_epub(str(path))
    title = _first_meta(book, "title") or path.stem
    author = _first_meta(book, "creator") or ""
    parts: list[str] = []
    for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
        soup = BeautifulSoup(item.get_content(), "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        text = soup.get_text(separator="\n")
        text = _clean(text)
        if text.strip():
            parts.append(text)
    return ParsedBook(title=title.strip(), author=author.strip(), text="\n\n".join(parts))


def _first_meta(book: epub.EpubBook, name: str) -> str:
    meta = book.get_metadata("DC", name)
    if not meta:
        return ""
    return meta[0][0] if meta[0] else ""


def _parse_pdf(path: Path) -> ParsedBook:
    reader = PdfReader(str(path))
    meta = reader.metadata or {}
    title = (meta.get("/Title") or path.stem).strip()
    author = (meta.get("/Author") or "").strip()
    pages = []
    for p in reader.pages:
        try:
            pages.append(p.extract_text() or "")
        except Exception:
            pages.append("")
    return ParsedBook(title=title, author=author, text=_clean("\n\n".join(pages)))


def _parse_txt(path: Path) -> ParsedBook:
    raw = path.read_text(encoding="utf-8", errors="replace")
    return ParsedBook(title=path.stem, author="", text=_clean(raw))


_WS_RE = re.compile(r"[ \t]+")
_NL_RE = re.compile(r"\n{3,}")


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _WS_RE.sub(" ", text)
    text = _NL_RE.sub("\n\n", text)
    return text.strip()


_SENT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")


def split_sentences(text: str) -> list[str]:
    out: list[str] = []
    for block in text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        for s in _SENT_RE.split(block):
            s = s.strip()
            if s:
                out.append(s)
    return out
