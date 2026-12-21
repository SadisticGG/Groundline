"""The demo documents work end to end with the offline models."""

from pathlib import Path

from groundline.answers import Answerer
from groundline.db import Pool
from groundline.documents import Documents
from groundline.embeddings import OfflineEmbedder
from groundline.load import load
from groundline.models import OfflineModel
from groundline.search import Search
from groundline.worker import Worker

KNOWLEDGE = Path(__file__).parents[1] / "demo" / "knowledge"


async def test_demo(pool: Pool, documents: Documents, worker: Worker) -> None:
    assert await load(documents, KNOWLEDGE) == 8
    assert await load(documents, KNOWLEDGE) == 0
    while await worker.run_once():
        pass
    assert {d.status for d in await documents.browse(50, 0)} == {"ready"}

    search = Search(pool, OfflineEmbedder(), candidates=20, min_similarity=0.25)
    answerer = Answerer(search, OfflineModel(), None, passages=6)
    for question, document, page, fact in [
        ("What does the code E-4417 mean?", "shipping.md", None, "address"),
        ("How do I reset the headphones?", "voltra-x200-manual.pdf", 2, "10 seconds"),
        ("Когда сгорают бонусы?", "bonusy.md", None, "12 месяцев"),
    ]:
        got = await answerer.answer(question)
        cited = [(c.document, c.page) for c in got.citations]
        assert (document, page) in cited and fact in " ".join(got.text.split()), got

    unknown = await answerer.answer("Do you sell bicycles in Canada?")
    assert not unknown.answered
