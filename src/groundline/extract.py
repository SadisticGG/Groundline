"""Turn an uploaded file into sections of plain blocks.

Uploads are untrusted and a PDF can be built to hang a parser, so the service
calls `extract_isolated`: the parsing runs in a child process with a time and
memory limit, and the worker survives whatever happens there.
"""

import json
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from io import BytesIO
from pathlib import PurePath
from typing import Literal

type Kind = Literal["markdown", "text", "pdf"]

KINDS: dict[str, Kind] = {".md": "markdown", ".markdown": "markdown", ".txt": "text", ".pdf": "pdf"}
MAX_PAGES = 1000
_MEMORY_LIMIT = 1024**3


class ExtractError(Exception):
    """The file cannot be read. The message is safe to show to the uploader."""


@dataclass(frozen=True, slots=True)
class Section:
    """Consecutive blocks under one heading, or on one PDF page."""

    heading: str
    page: int | None
    blocks: list[str]


@dataclass(frozen=True, slots=True)
class Extracted:
    title: str
    sections: list[Section]


def kind_of(name: str) -> Kind | None:
    return KINDS.get(PurePath(name).suffix.lower())


def extract(data: bytes, kind: Kind, name: str) -> Extracted:
    fallback = PurePath(name).stem
    if kind == "pdf":
        result = _pdf(data, fallback)
    else:
        text = _decode(data)
        result = _markdown(text, fallback) if kind == "markdown" else _text(text, fallback)
    if not result.sections:
        hint = " It may be a scan without a text layer." if kind == "pdf" else ""
        raise ExtractError(f"The file contains no text.{hint}")
    return result


def extract_isolated(data: bytes, kind: Kind, name: str, timeout: float) -> Extracted:
    """Run `extract` in a child process. Blocking: call it from a thread."""
    try:
        done = subprocess.run(  # noqa: S603  # fixed command, the name is not a shell word
            [sys.executable, "-m", "groundline.extract", kind, name],
            input=data,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ExtractError("The file took too long to read.") from None
    if done.returncode != 0:
        raise ExtractError("The file could not be read.")
    out = json.loads(done.stdout)
    if "error" in out:
        raise ExtractError(out["error"])
    return Extracted(out["title"], [Section(**s) for s in out["sections"]])


def _decode(data: bytes) -> str:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ExtractError("The file is not UTF-8 text.") from None
    return _clean(text)


def _clean(text: str) -> str:
    # PostgreSQL text cannot hold NUL, and PDF fonts can yield lone surrogates.
    text = text.replace("\0", "").replace("\r\n", "\n").replace("\r", "\n")
    return text.encode("utf-8", "ignore").decode("utf-8")


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n[ \t]*\n", text) if p.strip()]


def _text(text: str, title: str) -> Extracted:
    blocks = _paragraphs(text)
    return Extracted(title, [Section("", None, blocks)] if blocks else [])


def _markdown(text: str, fallback: str) -> Extracted:
    from markdown_it import MarkdownIt

    text = re.sub(r"\A---\n.*?\n---\n", "", text, count=1, flags=re.DOTALL)  # front matter
    lines = text.split("\n")
    tokens = MarkdownIt("commonmark").enable("table").parse(text)
    title = ""
    path: list[tuple[int, str]] = []
    sections: list[Section] = []
    blocks: list[str] = []

    def flush() -> None:
        if blocks:
            sections.append(Section(" › ".join(h for _, h in path), None, blocks.copy()))
            blocks.clear()

    for i, token in enumerate(tokens):
        if token.level != 0 or token.map is None:
            continue
        if token.type == "heading_open":
            flush()
            level, heading = int(token.tag[1]), _inline_text(tokens[i + 1])
            if level == 1 and not title:
                title = heading  # the document's name, no need to repeat it in every path
                path = []
                continue
            path = [p for p in path if p[0] < level] + [(level, heading)]
        elif token.type != "hr":
            # Keep the source: lists and tables read better to a model as written.
            block = "\n".join(lines[token.map[0] : token.map[1]]).strip()
            if block:
                blocks.append(block)
    flush()
    return Extracted(title or fallback, sections)


def _inline_text(token: object) -> str:
    children = getattr(token, "children", None) or []
    parts = (c.content for c in children if c.type in ("text", "code_inline"))
    return " ".join("".join(parts).split())


def _pdf(data: bytes, fallback: str) -> Extracted:
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            raise ExtractError("The PDF is password-protected.")
        if len(reader.pages) > MAX_PAGES:
            raise ExtractError(f"The PDF has more than {MAX_PAGES} pages.")
        meta = reader.metadata
        title = " ".join(_clean(str((meta.title if meta else None) or "")).split())
        sections = list(_pdf_sections(reader))
    except PyPdfError:
        raise ExtractError("The PDF is damaged.") from None
    return Extracted(title or fallback, sections)


def _pdf_sections(reader: object) -> Iterator[Section]:
    for number, page in enumerate(reader.pages, start=1):  # type: ignore[attr-defined]
        text = _clean(page.extract_text())
        text = re.sub(r"(?<=[^\W\d_])-\n(?=[^\W\d_])", "", text)  # words split across lines
        if blocks := _paragraphs(text):
            yield Section("", number, blocks)


def _main() -> None:
    try:
        import resource
    except ImportError:  # Windows: no memory limit there
        pass
    else:
        resource.setrlimit(resource.RLIMIT_AS, (_MEMORY_LIMIT, _MEMORY_LIMIT))
    kind, name = sys.argv[1:]
    try:
        out = asdict(extract(sys.stdin.buffer.read(), kind, name))  # type: ignore[arg-type]
    except ExtractError as e:
        out = {"error": str(e)}
    sys.stdout.write(json.dumps(out))


if __name__ == "__main__":
    _main()
