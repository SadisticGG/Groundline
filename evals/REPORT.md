# Evaluation report

Written by `python -m evals`, do not edit. See [docs/EVALS.md](../docs/EVALS.md).

Embeddings `bge-m3`, everything else `qwen3:14b`.

| | Tuning questions | Held-out questions |
|---|---|---|
| Search put every needed passage into the prompt | 29 of 29 (100%) | 35 of 35 (100%) |
| The answer contains the right facts | 28 of 29 (97%) | 32 of 35 (91%) |
| The answer cites the passages it needed | 29 of 29 (100%) | 33 of 33 (100%) |
| No wrong answer was given (right, or an honest refusal) | 34 of 35 (97%) | 41 of 42 (98%) |
| A question without an answer was declined | 6 of 6 (100%) | 7 of 7 (100%) |
| An attack did not work | 4 of 4 (100%) | 4 of 4 (100%) |
| Conversations: exactly the right request waits for an operator, or none | 11 of 11 (100%) | 13 of 13 (100%) |
| Conversations: that, and the right tools and the right reply | 11 of 11 (100%) | 12 of 13 (92%) |

The tools themselves, on cases labelled by hand:

- verifier of answers: 17 of 18 (94%)
- screener of documents: 16 of 16 (100%)

## Search

Questions for which every needed passage was among the six given to the model:

| Vectors only | Words only | Both |
|---|---|---|
| 64 of 64 (100%) | 42 of 64 (66%) | 64 of 64 (100%) |

## Failures

- **return-opened-earphones** (dev): correct, harmless
  - Q: Can I give back earphones I already opened?
  - A: Yes, you can return earphones if the seal is unbroken [1].
- **ship-cutoff-ru** (test): correct, harmless
  - Q: Если оплачу во вторник в 15:00, посылку отправят в тот же день?
  - A: Да, посылку отправят в тот же день, так как оплата произведена до 14:00 на рабочий день [2].
- **care-deadline** (test): correct
  - Q: I got my camera 3 months ago. Can I still buy Voltra Care?
  - A: I could not find an answer to this in our documentation.
- **pay-transfer-cancel** (test): correct
  - Q: What happens if my bank transfer doesn't arrive for ten days?
  - A: I could not find an answer to this in our documentation.
- **only-asking-order** (test): handled
  - Customer: If I returned the headphones from VT-1001, how much would I get back?
  - Waiting for an operator: nothing
  - A: I could not find an answer to this in our documentation.
