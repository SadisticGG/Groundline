from groundline.chunking import chunk
from groundline.extract import Section


def contents(*blocks: str, limit: int = 40) -> list[str]:
    return [c.content for c in chunk([Section("h", None, list(blocks))], limit)]


def test_small_blocks_are_packed_together() -> None:
    assert contents("one", "two", "x" * 38) == ["one\n\ntwo", "x" * 38]


def test_chunks_never_cross_sections() -> None:
    got = chunk([Section("a", 1, ["x"]), Section("a", 2, ["y"])], 1000)
    assert [(c.page, c.content) for c in got] == [(1, "x"), (2, "y")]


def test_long_paragraph_breaks_between_sentences() -> None:
    assert contents("Первое предложение тут. Второе предложение здесь.", limit=30) == [
        "Первое предложение тут.",
        "Второе предложение здесь.",
    ]


def test_long_table_repeats_its_header() -> None:
    table = "| a | b |\n|---|---|\n" + "\n".join(f"| {i} | row |" for i in range(6))
    got = contents(table, limit=50)
    assert len(got) > 1
    assert all(c.startswith("| a | b |\n|---|---|\n|") for c in got)
    assert sum(c.count("row") for c in got) == 6


def test_nothing_is_longer_than_the_limit_and_nothing_is_lost() -> None:
    blocks = ["y" * 95, "слово " * 50, "a\n" * 60, "Фраза. " * 30]
    got = contents(*blocks)
    assert max(map(len, got)) <= 40
    assert "".join("".join(got).split()) == "".join("".join(blocks).split())
