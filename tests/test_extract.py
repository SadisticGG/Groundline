import pytest
from fpdf import FPDF

from groundline import extract as ex
from groundline.extract import ExtractError, Section, extract, extract_isolated, kind_of


def pdf(*pages: str, title: str = "", password: str = "") -> bytes:
    doc = FPDF()
    doc.set_font("helvetica", size=12)
    if title:
        doc.set_title(title)
    for text in pages:
        doc.add_page()
        if text:
            doc.multi_cell(0, 6, text)
    if password:
        doc.set_encryption(owner_password="owner", user_password=password)
    return bytes(doc.output())


def test_markdown_sections_carry_the_heading_path() -> None:
    source = """---
draft: true
---
# Returns

Intro.

## Refunds
### Cards & `cash`

Paid back in 5 days.

- one
- two

## Exchanges

| a | b |
|---|---|
| 1 | 2 |
"""
    got = extract(source.encode(), "markdown", "returns.md")
    assert got.title == "Returns"
    assert got.sections == [
        Section("", None, ["Intro."]),
        Section("Refunds › Cards & cash", None, ["Paid back in 5 days.", "- one\n- two"]),
        Section("Exchanges", None, ["| a | b |\n|---|---|\n| 1 | 2 |"]),
    ]


def test_hash_inside_code_is_not_a_heading() -> None:
    got = extract(b"```\n# not a heading\n```", "markdown", "x.md")
    assert got.title == "x"
    assert got.sections == [Section("", None, ["```\n# not a heading\n```"])]


def test_text_drops_bom_nul_and_crlf() -> None:
    got = extract("\ufeffПервый\0\r\n\r\nВторой".encode(), "text", "note.txt")
    assert got.sections == [Section("", None, ["Первый", "Второй"])]


def test_pdf_keeps_page_numbers_and_skips_empty_pages() -> None:
    got = extract(pdf("First page", "", "Third page", title="Manual"), "pdf", "m.pdf")
    assert got.title == "Manual"
    assert [(s.page, s.blocks) for s in got.sections] == [(1, ["First page"]), (3, ["Third page"])]


@pytest.mark.parametrize(
    ("data", "kind", "message"),
    [
        (b"\xff\xfe\x00", "text", "UTF-8"),
        (b"  \n", "markdown", "no text"),
        (b"not a pdf", "pdf", "damaged"),
        (pdf(""), "pdf", "scan"),
        (pdf("x", password="p"), "pdf", "password"),
    ],
)
def test_unreadable_files(data: bytes, kind: ex.Kind, message: str) -> None:
    with pytest.raises(ExtractError, match=message):
        extract_isolated(data, kind, "f", timeout=30)


def test_isolated_gives_the_same_result() -> None:
    data = "# Заголовок\n\nТекст".encode()
    isolated = extract_isolated(data, "markdown", "a.md", timeout=30)
    assert isolated == extract(data, "markdown", "a.md")


def test_isolated_stops_at_the_time_limit() -> None:
    with pytest.raises(ExtractError, match="too long"):
        extract_isolated(b"x", "text", "a.txt", timeout=0.001)


def test_kind_of() -> None:
    assert kind_of("A.PDF") == "pdf"
    assert kind_of("run.exe") is None
