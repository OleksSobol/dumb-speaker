"""Extract text, chapters, and TTS-ready chunks from PDF and ebook formats."""

from __future__ import annotations

import io
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional

from pypdf import PdfReader

from app.tts import detect_language

SUPPORTED_EXTENSIONS = {
    ".pdf",
    ".epub",
    ".fb2",
    ".docx",
    ".txt",
    ".md",
    ".html",
    ".htm",
}

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+")
_MULTISPACE_RE = re.compile(r"[ \t\r\f\v]+")
_HYPHEN_BREAK_RE = re.compile(r"(\w)-\n(\w)")
_MD_HEADING_RE = re.compile(r"^#{1,3}\s+(.+)$")


@dataclass
class ParsedChunk:
    index: int
    chapter_title: str
    text: str


@dataclass
class ParsedBook:
    title: str
    author: str
    file_format: str
    language: str
    chapters: list[dict]
    chunks: list[ParsedChunk]
    total_chars: int
    estimated_seconds: int


class _HTMLTextExtractor(HTMLParser):
    """Minimal HTML/XHTML to paragraph + heading extractor."""

    _SKIP_TAGS = {"script", "style", "head", "nav", "noscript", "svg"}
    _BLOCK_TAGS = {
        "p", "div", "li", "blockquote", "pre", "tr", "br",
        "h1", "h2", "h3", "h4", "h5", "h6", "section", "article",
    }
    _HEADING_TAGS = {"h1", "h2", "h3"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_heading = False
        self._buf: list[str] = []
        self._heading_buf: list[str] = []
        self.paragraphs: list[str] = []
        self.first_heading: str = ""

    def _flush(self) -> None:
        text = _clean_text("".join(self._buf))
        self._buf.clear()
        if text:
            self.paragraphs.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t in self._BLOCK_TAGS:
            self._flush()
        if t in self._HEADING_TAGS and not self.first_heading:
            self._in_heading = True
            self._heading_buf.clear()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if t in self._HEADING_TAGS and self._in_heading:
            heading = _clean_text("".join(self._heading_buf))
            if heading and not self.first_heading:
                self.first_heading = heading[:120]
            self._in_heading = False
        if t in self._BLOCK_TAGS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        self._buf.append(data)
        if self._in_heading:
            self._heading_buf.append(data)

    def finish(self) -> tuple[str, list[str]]:
        self._flush()
        return self.first_heading, self.paragraphs


def _clean_text(text: str) -> str:
    text = text.replace("\u00a0", " ").replace("\u00ad", "")
    text = _MULTISPACE_RE.sub(" ", text)
    return text.strip()


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1251", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _split_long_paragraph(para: str, max_chars: int = 520) -> list[str]:
    """Split a long paragraph along sentence boundaries."""
    if len(para) <= max_chars:
        return [para]

    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(para) if s.strip()]
    if not sentences:
        return [para]

    out: list[str] = []
    current = ""
    for sent in sentences:
        if len(sent) > max_chars:
            if current:
                out.append(current)
                current = ""
            # Hard-wrap very long sentence on spaces
            words = sent.split()
            buf = ""
            for w in words:
                candidate = f"{buf} {w}".strip() if buf else w
                if len(candidate) > max_chars and buf:
                    out.append(buf)
                    buf = w
                else:
                    buf = candidate
            if buf:
                out.append(buf)
            continue

        candidate = f"{current} {sent}".strip() if current else sent
        if len(candidate) > max_chars and current:
            out.append(current)
            current = sent
        else:
            current = candidate

    if current:
        out.append(current)
    return out


def _chunk_sections(
    sections: list[tuple[str, list[str]]],
    target_chars: int = 440,
    max_chars: int = 600,
) -> tuple[list[dict], list[ParsedChunk]]:
    """Group paragraphs into natural TTS-sized chunks while tracking chapters."""
    chapters: list[dict] = []
    chunks: list[ParsedChunk] = []

    for section_title, paragraphs in sections:
        cleaned_paras: list[str] = []
        for p in paragraphs:
            c = _clean_text(p)
            if c:
                cleaned_paras.append(c)
        if not cleaned_paras:
            continue

        start_idx = len(chunks)
        chapters.append({"title": section_title, "start_chunk": start_idx})

        buf = ""
        for para in cleaned_paras:
            pieces = _split_long_paragraph(para, max_chars=max_chars)
            for piece in pieces:
                if not buf:
                    buf = piece
                elif len(buf) + 1 + len(piece) <= target_chars:
                    buf = f"{buf}\n{piece}"
                else:
                    chunks.append(
                        ParsedChunk(
                            index=len(chunks),
                            chapter_title=section_title,
                            text=buf,
                        )
                    )
                    buf = piece
        if buf:
            chunks.append(
                ParsedChunk(
                    index=len(chunks),
                    chapter_title=section_title,
                    text=buf,
                )
            )

    return chapters, chunks


def _parse_pdf(raw: bytes, fallback_title: str) -> tuple[str, str, list[tuple[str, list[str]]]]:
    reader = PdfReader(io.BytesIO(raw))
    meta = reader.metadata
    title = _clean_text(getattr(meta, "title", None) or "") or fallback_title
    author = _clean_text(getattr(meta, "author", None) or "")

    sections: list[tuple[str, list[str]]] = []
    for idx, page in enumerate(reader.pages, start=1):
        try:
            page_text = page.extract_text() or ""
        except Exception:
            page_text = ""
        page_text = _HYPHEN_BREAK_RE.sub(r"\1\2", page_text)
        # Preserve paragraph breaks while collapsing single line wraps
        raw_paras = re.split(r"\n\s*\n+", page_text)
        paras: list[str] = []
        for rp in raw_paras:
            joined = " ".join(line.strip() for line in rp.splitlines() if line.strip())
            if joined:
                paras.append(joined)
        if paras:
            sections.append((f"Page {idx}", paras))

    return title, author, sections


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _parse_epub(raw: bytes, fallback_title: str) -> tuple[str, str, list[tuple[str, list[str]]]]:
    title = fallback_title
    author = ""
    sections: list[tuple[str, list[str]]] = []

    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        opf_path = ""
        if "META-INF/container.xml" in zf.namelist():
            container = ET.fromstring(zf.read("META-INF/container.xml"))
            for elem in container.iter():
                if _local_name(elem.tag) == "rootfile" and elem.attrib.get("full-path"):
                    opf_path = elem.attrib["full-path"]
                    break

        if not opf_path:
            for name in zf.namelist():
                if name.lower().endswith(".opf"):
                    opf_path = name
                    break

        spine_files: list[str] = []
        if opf_path and opf_path in zf.namelist():
            opf_root = ET.fromstring(zf.read(opf_path))
            opf_dir = posixpath.dirname(opf_path)
            manifest: dict[str, str] = {}

            for elem in opf_root.iter():
                lname = _local_name(elem.tag)
                if lname == "title" and elem.text and title == fallback_title:
                    t = _clean_text(elem.text)
                    if t:
                        title = t
                elif lname == "creator" and elem.text and not author:
                    author = _clean_text(elem.text)
                elif lname == "item":
                    item_id = elem.attrib.get("id")
                    href = elem.attrib.get("href")
                    if item_id and href:
                        resolved = posixpath.normpath(posixpath.join(opf_dir, href))
                        manifest[item_id] = resolved

            for elem in opf_root.iter():
                if _local_name(elem.tag) == "itemref":
                    idref = elem.attrib.get("idref")
                    if idref and idref in manifest:
                        spine_files.append(manifest[idref])

        if not spine_files:
            spine_files = sorted(
                n for n in zf.namelist()
                if n.lower().endswith((".xhtml", ".html", ".htm"))
            )

        chapter_num = 0
        for member in spine_files:
            if member not in zf.namelist():
                continue
            html_str = _decode_bytes(zf.read(member))
            parser = _HTMLTextExtractor()
            parser.feed(html_str)
            heading, paras = parser.finish()
            if not paras:
                continue
            chapter_num += 1
            sec_title = heading or f"Chapter {chapter_num}"
            sections.append((sec_title, paras))

    return title, author, sections


def _parse_fb2(raw: bytes, fallback_title: str) -> tuple[str, str, list[tuple[str, list[str]]]]:
    root = ET.fromstring(raw)
    title = fallback_title
    author_parts: list[str] = []

    for elem in root.iter():
        lname = _local_name(elem.tag)
        if lname == "book-title" and elem.text and title == fallback_title:
            t = _clean_text(elem.text)
            if t:
                title = t
        elif lname == "author" and not author_parts:
            for child in elem:
                cl = _local_name(child.tag)
                if cl in ("first-name", "middle-name", "last-name") and child.text:
                    author_parts.append(child.text.strip())

    author = " ".join(author_parts).strip()
    sections: list[tuple[str, list[str]]] = []
    sec_num = 0

    def _walk_section(sec_elem: ET.Element) -> None:
        nonlocal sec_num
        heading_parts: list[str] = []
        paras: list[str] = []
        sub_sections: list[ET.Element] = []

        for child in sec_elem:
            cl = _local_name(child.tag)
            if cl == "title":
                heading_parts.append(_clean_text("".join(child.itertext())))
            elif cl in ("p", "subtitle", "cite", "poem"):
                txt = _clean_text("".join(child.itertext()))
                if txt:
                    paras.append(txt)
            elif cl == "section":
                sub_sections.append(child)

        if paras:
            sec_num += 1
            sec_title = " — ".join(h for h in heading_parts if h)[:120] or f"Section {sec_num}"
            sections.append((sec_title, paras))

        for sub in sub_sections:
            _walk_section(sub)

    for elem in root:
        if _local_name(elem.tag) == "body":
            for child in elem:
                if _local_name(child.tag) == "section":
                    _walk_section(child)

    if not sections:
        all_p = [
            _clean_text("".join(e.itertext()))
            for e in root.iter()
            if _local_name(e.tag) == "p"
        ]
        all_p = [p for p in all_p if p]
        if all_p:
            sections.append((title, all_p))

    return title, author, sections


def _parse_docx(raw: bytes, fallback_title: str) -> tuple[str, str, list[tuple[str, list[str]]]]:
    title = fallback_title
    author = ""
    sections: list[tuple[str, list[str]]] = []
    current_title = "Section 1"
    current_paras: list[str] = []

    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("Invalid DOCX file: missing word/document.xml")
        root = ET.fromstring(zf.read("word/document.xml"))
        for elem in root.iter():
            if _local_name(elem.tag) != "p":
                continue
            is_heading = False
            for pstyle in elem.iter():
                if _local_name(pstyle.tag) == "pstyle":
                    val = next(iter(pstyle.attrib.values()), "")
                    if "heading" in val.lower():
                        is_heading = True
                        break
            text = _clean_text("".join(elem.itertext()))
            if not text:
                continue
            if is_heading and len(text) <= 140:
                if current_paras:
                    sections.append((current_title, current_paras))
                    current_paras = []
                current_title = text
            else:
                current_paras.append(text)

    if current_paras:
        sections.append((current_title, current_paras))

    return title, author, sections


def _parse_plain_text(raw: bytes, fallback_title: str) -> tuple[str, str, list[tuple[str, list[str]]]]:
    text = _decode_bytes(raw)
    sections: list[tuple[str, list[str]]] = []
    current_title = "Part 1"
    current_paras: list[str] = []
    buf_lines: list[str] = []

    def _flush_buf() -> None:
        if buf_lines:
            joined = _clean_text(" ".join(buf_lines))
            buf_lines.clear()
            if joined:
                current_paras.append(joined)

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            _flush_buf()
            continue
        m = _MD_HEADING_RE.match(line)
        if m:
            _flush_buf()
            if current_paras:
                sections.append((current_title, current_paras))
                current_paras = []
            current_title = _clean_text(m.group(1))[:120] or current_title
            continue
        buf_lines.append(line)

    _flush_buf()
    if current_paras:
        sections.append((current_title, current_paras))

    return fallback_title, "", sections


def _parse_html(raw: bytes, fallback_title: str) -> tuple[str, str, list[tuple[str, list[str]]]]:
    parser = _HTMLTextExtractor()
    parser.feed(_decode_bytes(raw))
    heading, paras = parser.finish()
    title = heading or fallback_title
    sections = [(title, paras)] if paras else []
    return title, "", sections


def parse_ebook(filename: str, raw: bytes) -> ParsedBook:
    """Parse an uploaded PDF or ebook file into structured chapters and TTS chunks."""
    if not raw:
        raise ValueError("Uploaded file is empty.")

    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        raise ValueError(f"Unsupported ebook format {ext!r}. Supported: {supported}")

    fallback_title = Path(filename).stem.replace("_", " ").replace("-", " ").strip() or "Untitled Book"

    if ext == ".pdf":
        title, author, sections = _parse_pdf(raw, fallback_title)
    elif ext == ".epub":
        title, author, sections = _parse_epub(raw, fallback_title)
    elif ext == ".fb2":
        title, author, sections = _parse_fb2(raw, fallback_title)
    elif ext == ".docx":
        title, author, sections = _parse_docx(raw, fallback_title)
    elif ext in (".html", ".htm"):
        title, author, sections = _parse_html(raw, fallback_title)
    else:
        title, author, sections = _parse_plain_text(raw, fallback_title)

    chapters, chunks = _chunk_sections(sections)
    if not chunks:
        raise ValueError(
            "Could not extract any readable text from this file. "
            "If this is a scanned image-only PDF, OCR is required first."
        )

    total_chars = sum(len(c.text) for c in chunks)
    sample_text = " ".join(c.text for c in chunks[:5])
    language = detect_language(sample_text)
    # Approximate natural speech rate: ~15 characters per second
    estimated_seconds = max(1, int(round(total_chars / 15.0)))

    return ParsedBook(
        title=title,
        author=author,
        file_format=ext.lstrip("."),
        language=language,
        chapters=chapters,
        chunks=chunks,
        total_chars=total_chars,
        estimated_seconds=estimated_seconds,
    )
