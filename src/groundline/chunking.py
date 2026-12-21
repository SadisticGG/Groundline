"""Cut sections into chunks small enough to embed and to cite precisely."""

import re
from dataclasses import dataclass

from groundline.extract import Section

_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


@dataclass(frozen=True, slots=True)
class Chunk:
    heading: str
    page: int | None
    content: str


def chunk(sections: list[Section], max_chars: int) -> list[Chunk]:
    """Pack whole blocks into chunks of at most `max_chars`.

    A chunk never crosses a section or a page, so its citation can name both.
    """
    return [
        Chunk(s.heading, s.page, content)
        for s in sections
        for content in _pack(
            [part for block in s.blocks for part in _split(block, max_chars)], max_chars, "\n\n"
        )
    ]


def _pack(parts: list[str], limit: int, joiner: str) -> list[str]:
    packed: list[str] = []
    for part in parts:
        if packed and len(packed[-1]) + len(joiner) + len(part) <= limit:
            packed[-1] += joiner + part
        else:
            packed.append(part)
    return packed


def _split(block: str, limit: int) -> list[str]:
    if len(block) <= limit:
        return [block]
    lines = block.split("\n")
    if len(lines) > 2 and lines[0].lstrip().startswith("|"):
        # Every piece of a table keeps the header: a row alone means nothing.
        header = "\n".join(lines[:2])
        room = limit - len(header) - 1
        if room > limit // 4:
            return [f"{header}\n{rows}" for rows in _pieces(lines[2:], room, "\n")]
    if len(lines) > 1:
        return _pieces(lines, limit, "\n")
    return _pieces(_SENTENCE_END.split(block), limit, " ")


def _pieces(parts: list[str], limit: int, joiner: str) -> list[str]:
    """Pack parts, first breaking the ones that are too long on their own."""
    short: list[str] = []
    for part in parts:
        if len(part) <= limit:
            short.append(part)
        elif len(sentences := _SENTENCE_END.split(part)) > 1:
            short.extend(_pieces(sentences, limit, " "))
        else:
            words = [w[i : i + limit] for w in part.split() for i in range(0, len(w), limit)]
            short.extend(_pack(words, limit, " "))
    return [p for p in _pack(short, limit, joiner) if p.strip()]
