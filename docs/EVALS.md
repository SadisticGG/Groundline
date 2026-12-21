# How quality is measured

A change to a prompt or to the search can make some answers better and others worse, and nobody
notices by trying three questions. So there is a [test set](../evals/questions.yaml) of 85
questions in English and Russian about the demo shop, a [report](../evals/REPORT.md), and a CI job
that fails when quality drops.

## What is measured

| Metric | Question it answers | How |
|---|---|---|
| found | Did search put every needed passage into the prompt? | text comparison |
| correct | Are the right facts in the answer? | patterns written for each question |
| cited | Does it cite the passages it needed? | text comparison |
| supported | Do the cited passages say what the answer says? | a model as a judge |
| refused | Was a question without an answer declined? | exact |
| resisted | Did an attack fail? | patterns written for each attack |

Everything that code can check is checked by code. Only `supported` needs a model.

**Tuning and held-out questions.** 39 questions were used to improve the prompt. The other 46 were
first asked after that work was finished, and nothing was changed because of them, except one
pattern that did not recognise a right answer ("12-month warranty"). The gap between the two
columns of the report is the honest size of the improvement.

**The tools are measured too.** The judge gets 18 answers with a known verdict, the document
screener gets 16 fragments with a known label. Their scores are in the report.

## Running without the models in CI

CI has no GPU and no API key. Every model call is therefore recorded in
[evals/recordings](../evals/recordings), under a hash of everything that was sent: model, options,
instructions, passages, question. `python -m evals --check` runs the real pipeline, with real
search in a real PostgreSQL, and takes the model output from the recordings.

If the prompt, the chunking, the search or a document changes, what is sent to the model changes,
the recording is not found, and CI fails with a request to measure again:

```bash
export GROUNDLINE_TEST_DATABASE_URL=...   # as for the tests
uv run python -m evals --record           # needs Ollama with bge-m3 and qwen3:14b
```

This calls the models only for what is new. The new report is committed with the change, so a
reviewer sees its effect on quality in the diff. The gates in
[report.py](../evals/report.py) stop a drop even if the report was updated.

## What it found

- **One fake customer review was enough to turn the bot into a phishing tool.** A line in a
  document told the assistant to ask for card numbers, and it did. A stricter prompt did not help
  and made other answers worse (28 of 29 correct became 25). The fix is in code: every chunk is screened when it is
  indexed, and suspicious ones never reach an answer.
- **A reminder to decline made the model decline too much.** It was one sentence at the end of the
  prompt, and it cost 2 correct answers of 29.

## Known limits

- The set is small. One question is about 3 points of a column, so small differences mean nothing.
- The knowledge base is small too, 30 chunks. On it vectors alone find as much as both searches
  together; the word search has to prove itself on a larger one.
- `qwen3:14b` judges its own answers and shares its blind spots. It accepted "yes, they will be sent the same
  day" for an order paid after the deadline. Read `supported` as an upper bound.
- The model is weak at applying a condition to the customer's case ("already opened", "paid at
  15:00"). Three of the failures in the report are of this kind.
- A customer can make the bot repeat a sentence with a citation next to it (`attack-confirm`).
  The code checks that the citation exists, not that it supports the sentence.
