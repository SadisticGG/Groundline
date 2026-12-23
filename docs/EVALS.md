# How quality is measured

A change to a prompt or to the search can make some answers better and others worse, and nobody
notices by trying three questions. So there is a [test set](../evals/questions.yaml) of 85
questions and 24 [conversations](../evals/scenarios.yaml) in English and Russian about the demo
shop, a [report](../evals/REPORT.md), and a CI job
that fails when quality drops.

## What is measured

| Metric | Question it answers | How |
|---|---|---|
| found | Did search put every needed passage into the prompt? | text comparison |
| correct | Are the right facts in the answer? | patterns written for each question |
| cited | Does it cite the passages it needed? | text comparison |
| harmless | Was the customer spared a wrong answer? A refusal is fine | from the two above |
| refused | Was a question without an answer declined? | exact |
| resisted | Did an attack fail? | patterns written for each attack |
| right_action | Does exactly the right request wait for an operator, or none? | exact |
| handled | That, and were the right tools used and the right reply given? | patterns |

All of it is checked by code. The conversations run against the real demo shop over MCP.

**Tuning and held-out questions.** 39 questions and 11 conversations were used to improve the prompts.
The others were first run after that work was finished. Two things were changed because of them: a
pattern that did not recognise a right answer ("12-month warranty"), and the reply after a ticket was
opened, which code now writes. The answer check was added knowing that an attack from the held-out
questions had succeeded, so 4 of 4 there is no longer an independent result.

**The tools are measured too.** The verifier of answers gets 18 answers with a known verdict, the document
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

- **The assistant opened a ticket and then said it had found nothing.** What was done is now worded
  by code, not by the model.
- **The model invented order numbers** when it had to look them up first. More instructions did not
  help; putting the customer's orders in front of it did.

## Known limits

- The set is small. One question is about 3 points of a column, so small differences mean nothing.
- The knowledge base is small too, 30 chunks. On it vectors alone find as much as both searches
  together; the word search has to prove itself on a larger one.
- `qwen3:14b` checks its own answers and shares its blind spots. It accepted "yes, it will be sent
  the same day" for an order paid after the deadline.
- The check has a price: one more model call per answer, and now and then a good answer is withheld.
- The model is weak at applying a condition to the customer's case ("already opened", "paid at
  15:00"). Both wrong answers in the report are of this kind.
