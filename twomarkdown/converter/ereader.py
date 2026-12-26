"""Convert native e-reader formats (.epub, .fb2, .mobi, .azw, .azw3) to markdown."""

from __future__ import annotations

import logging
import posixpath
import re
import shutil
import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

logger = logging.getLogger(__name__)

EREADER_SUFFIXES = frozenset({".epub", ".mobi", ".azw", ".azw3", ".fb2"})

FB2_NS = "{http://www.gribuser.ru/xml/fictionbook/2.0}"


class EReaderConversionError(Exception):
    """Raised when e-reader conversion yields no usable content."""


def is_ereader(path: Path) -> bool:
    return path.suffix.lower() in EREADER_SUFFIXES and path.is_file()


def convert_ereader(path: Path) -> str:
    """Dispatch by suffix. Raise EReaderConversionError on empty/unsupported."""
    path = path.resolve()
    suffix = path.suffix.lower()
    if suffix == ".epub":
        return _convert_epub(path)
    if suffix == ".fb2":
        return _convert_fb2(path)
    if suffix in {".mobi", ".azw", ".azw3"}:
        return _convert_mobi(path)
    raise EReaderConversionError(f"unsupported e-reader format: {suffix}")


def _html_to_markdown(html: str) -> str:
    from markdownify import markdownify

    # Without this the XML declaration and <title> leak into the text.
    body = re.search(r"<body[^>]*>(.*)</body\s*>", html, re.IGNORECASE | re.DOTALL)
    return markdownify(body.group(1) if body else html, heading_style="ATX").strip()


def _extract_html_title(html: str) -> str:
    match = re.search(
        r"<h[12][^>]*>(.*?)</h[12]>",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return ""
    title = re.sub(r"<[^>]+>", "", match.group(1))
    return title.strip()


_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")
# Headings can only go before one of these; the outermost match wins, so an
# anchor inside a list item or table cell never splits the list or the table.
_BLOCK_TAGS = frozenset(
    {*_HEADING_TAGS, "p", "ul", "ol", "dl", "table", "blockquote", "figure", "pre"}
)


@dataclass(frozen=True)
class _TocEntry:
    title: str
    fragment: str
    depth: int  # 1 = top level


def _iter_toc(nodes: object, depth: int = 1) -> Iterator[tuple[str, str, int]]:
    """Yield (title, href, depth) from ebooklib's nested TOC, in reading order."""
    for node in nodes or ():
        entry, children = node if isinstance(node, tuple) else (node, ())
        title = " ".join((getattr(entry, "title", "") or "").split())
        href = getattr(entry, "href", "") or ""
        if title and href:
            yield title, href, depth
        yield from _iter_toc(children, depth + 1)


def _toc_by_document(toc: object) -> dict[str, list[_TocEntry]]:
    """Group TOC entries by the spine document they point into."""
    grouped: dict[str, list[_TocEntry]] = {}
    for title, href, depth in _iter_toc(toc):
        name, _, fragment = href.partition("#")
        key = posixpath.normpath(unquote(name))
        grouped.setdefault(key, []).append(_TocEntry(title, unquote(fragment), depth))
    return grouped


def _title_key(text: str) -> str:
    # Spaces are ignored: small caps split words ("P<span>RÓLOGO</span>").
    return "".join(text.split()).casefold()


def _insert_toc_heading(soup, root, entry: _TocEntry):
    """Insert the entry's heading at its anchor, or at the document start."""
    heading = soup.new_tag(f"h{min(6, entry.depth + 1)}")
    heading.string = entry.title
    anchor = None
    if entry.fragment:
        anchor = root.find(id=entry.fragment) or root.find(
            "a", attrs={"name": entry.fragment}
        )
    if anchor is None or anchor is root:
        return heading, None
    target = anchor
    for parent in anchor.parents:
        if parent is root:
            break
        if parent.name in _BLOCK_TAGS:
            target = parent
    target.insert_before(heading)
    return heading, target


def _epub_document_to_markdown(
    html: str, entries: list[_TocEntry], depth: int
) -> tuple[str, int]:
    """Convert one spine document, titling it from the TOC.

    ``depth`` is the TOC depth still open from earlier documents. The document's
    own headings are nested below the TOC entry they fall under, so ``##`` always
    means a top-level TOC chapter. Returns the markdown and the depth left open.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    root = soup.body or soup
    toc_headings: dict[int, _TocEntry] = {}
    at_start = []
    for entry in entries:
        heading, target = _insert_toc_heading(soup, root, entry)
        toc_headings[id(heading)] = entry
        if target is None:
            at_start.append(heading)
    for heading in reversed(at_start):
        root.insert(0, heading)

    pending_title = ""
    for heading in root.find_all(_HEADING_TAGS):
        entry = toc_headings.get(id(heading))
        if entry is not None:
            depth = entry.depth
            pending_title = _title_key(entry.title)
            continue
        if pending_title and _title_key(heading.get_text()) == pending_title:
            # The book prints the title the TOC just gave us; keep only its images.
            for image in heading.find_all("img"):
                heading.insert_before(image.extract())
            heading.decompose()
            pending_title = ""
            continue
        pending_title = ""
        heading.name = f"h{min(6, depth + 1 + int(heading.name[1]))}"
    return _html_to_markdown(str(root)), depth


def _convert_epub(path: Path) -> str:
    import ebooklib
    from ebooklib import epub

    from twomarkdown.converter.filetype import materialize_local_copy

    book = None
    local: Path | None = None
    last_exc: Exception | None = None
    try:
        for attempt in range(4):
            if local is not None:
                local.unlink(missing_ok=True)
                local = None
            try:
                local = materialize_local_copy(path, suffix=".epub")
                data = local.read_bytes()
                if len(data) < 22 or not data.startswith(b"PK"):
                    raise EReaderConversionError(
                        f"epub is not a complete zip ({len(data)} bytes); "
                        "if this is iCloud Drive, open the file in Finder to finish "
                        "downloading, then retry"
                    )
                book = epub.read_epub(str(local))
                break
            except EReaderConversionError:
                raise
            except (OSError, zipfile.BadZipFile) as exc:
                last_exc = exc
                logger.warning("EPUB read retry %s for %s: %s", attempt + 1, path, exc)
                time.sleep(0.1 * (2**attempt))
            except Exception as exc:
                if "Bad Zip file" not in str(exc):
                    raise EReaderConversionError(f"epub read failed: {exc}") from exc
                last_exc = exc
                logger.warning("EPUB read retry %s for %s: %s", attempt + 1, path, exc)
                time.sleep(0.1 * (2**attempt))
        if book is None:
            raise EReaderConversionError(
                f"epub read failed: {last_exc}. If this path is iCloud Drive, "
                "open the books in Finder so they finish downloading, then retry"
            )

        parts: list[str] = []
        titles = book.get_metadata("DC", "title")
        if titles:
            parts.append(f"# {titles[0][0]}")
        creators = book.get_metadata("DC", "creator")
        if creators:
            parts.append(f"**{creators[0][0]}**")

        toc = _toc_by_document(book.toc)
        toc_depth = 0
        chapter_num = 0
        for item_id, _linear in book.spine:
            item = book.get_item_with_id(item_id)
            if item is None or item.get_type() != ebooklib.ITEM_DOCUMENT:
                continue
            chapter_num += 1
            html = item.get_content().decode("utf-8", errors="replace")
            if toc:
                # A document the TOC does not list continues the open chapter.
                entries = toc.get(posixpath.normpath(item.file_name), [])
                md, toc_depth = _epub_document_to_markdown(html, entries, toc_depth)
                if md:
                    parts.append(md)
                continue
            md = _html_to_markdown(html)
            if not md:
                continue
            title = _extract_html_title(html) or f"Chapter {chapter_num}"
            parts.append(f"## {title}")
            parts.append(md)

        text = "\n\n".join(parts).strip()
        if not text:
            raise EReaderConversionError("epub: no content extracted")
        return text
    finally:
        if local is not None:
            local.unlink(missing_ok=True)


def _fb2_element_text(element: ET.Element) -> str:
    return "".join(element.itertext()).strip()


def _process_fb2_section(section: ET.Element, parts: list[str]) -> None:
    title_el = section.find(f"{FB2_NS}title")
    if title_el is not None:
        title_text = _fb2_element_text(title_el)
        if title_text:
            parts.append(f"## {title_text}")

    for child in section:
        if child.tag == f"{FB2_NS}p":
            para = _fb2_element_text(child)
            if para:
                parts.append(para)
        elif child.tag == f"{FB2_NS}section":
            _process_fb2_section(child, parts)


def _convert_fb2(path: Path) -> str:
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise EReaderConversionError(f"fb2 parse failed: {exc}") from exc

    parts: list[str] = []
    book_title = root.find(
        f".//{FB2_NS}description/{FB2_NS}title-info/{FB2_NS}book-title"
    )
    if book_title is not None and book_title.text:
        parts.append(f"# {book_title.text.strip()}")

    for author in root.findall(
        f".//{FB2_NS}description/{FB2_NS}title-info/{FB2_NS}author"
    ):
        name_parts: list[str] = []
        for tag in ("first-name", "last-name", "middle-name"):
            el = author.find(f"{FB2_NS}{tag}")
            if el is not None and el.text:
                name_parts.append(el.text.strip())
        if name_parts:
            parts.append(f"**{' '.join(name_parts)}**")

    body = root.find(f"{FB2_NS}body")
    if body is not None:
        for child in body:
            if child.tag == f"{FB2_NS}section":
                _process_fb2_section(child, parts)
            elif child.tag == f"{FB2_NS}p":
                para = _fb2_element_text(child)
                if para:
                    parts.append(para)

    text = "\n\n".join(parts).strip()
    if not text:
        raise EReaderConversionError("fb2: no content extracted")
    return text


def _convert_mobi(path: Path) -> str:
    try:
        import mobi
    except ImportError as exc:
        raise EReaderConversionError(
            "mobi conversion requires: pip install 'mobi>=0.3.3'"
        ) from exc

    tempdir: str | None = None
    try:
        try:
            tempdir, _extracted = mobi.extract(str(path))
        except Exception as exc:
            raise EReaderConversionError(f"mobi unpack failed: {exc}") from exc

        html_files = sorted(
            p
            for p in Path(tempdir).rglob("*")
            if p.is_file() and p.suffix.lower() in {".html", ".xhtml"}
        )
        parts: list[str] = []
        for i, html_path in enumerate(html_files, 1):
            content = html_path.read_text(encoding="utf-8", errors="replace")
            md = _html_to_markdown(content)
            if not md:
                continue
            parts.append(f"## Chapter {i}")
            parts.append(md)

        text = "\n\n".join(parts).strip()
        if not text:
            raise EReaderConversionError("mobi: no content extracted")
        return text
    finally:
        if tempdir is not None:
            shutil.rmtree(tempdir, ignore_errors=True)
