# Question bank

The bank lives in `server/quiz/bank/` as JSON files for maths, logic (including chess) and English (reading sets and vocabulary), with a regular and a challenge tier. The loader reads every `*.json` file in the folder. It's written for children aged about 9–12 (Year 4–7); each template's `grade` is its target school year, and the reviewer judges reading level against it. The server validates the whole bank on start-up. If validation fails, only the quiz is turned off: monitoring keeps running, and the parents get one Telegram alert with the first problems found.

## Templates and instances

Each entry is a **template**. Its stable `id` is the unit for "already asked" and "retired". A template has a `subject` (`math`, `logic` or `english`), a `kind`, a `tier` (`regular` or `challenge`), a `grade`, `est_minutes` and an `answer_type`. Look at any template in the bank files for the full shape. The loader in `server/src/ltp/quiz/bank.py` is the reference for every rule below.

- **Numeric (`integer`, `decimal`).** A `prompt` with `{param}` placeholders, 1–3 `hints`, an `explanation` and a list of `instances`, each with its own `id`, `params` and `answer`. Two more fields are required:
  - `verify`: an arithmetic expression over the params. The loader evaluates it and refuses any instance whose stored answer doesn't match.
  - `plausible`: a `min`/`max`/`step` range. It must allow at least 20 reasonable answers, so guessing doesn't pay.
- **Multiple choice (`choice`).** A prompt, at least 5 options with fixed ids, and the id of the correct option.
- **Reading set (`passage`).** Used for English. It has a `text`, a list of comprehension `parts` (each with a prompt, at least 4 options and an answer), optional hints, and one or two `vocab` cards. Each card has a word, its meaning, the `sentence` from the passage that uses it (which must appear word for word in the text), a check prompt, at least 3 options and an answer.
- **Word set (`passage` with kind `vocab_word`).** Learning one word in two steps, regular tier only: a short example `text` (12–60 words), exactly 2 parts (step 1 the meaning in context, step 2 how to use the word) and no vocab cards. Only both steps right earns the vocabulary reward.
- **Figures (optional).** A question can carry a figure drawn on the TV: `{"type": "bar", "data": [{"label", "value"}…]}`, `{"type": "table", "headers": […], "rows": [[…]…]}` or `{"type": "chess", "fen": "…"}`. A chess board is drawn from the point of view of the side to move.
- **Chess.** Kinds `chess_mate1` (regular) and `chess_mate2` (challenge) are multiple choice with moves in algebraic notation, without `+` or `#`. `tests/test_production_bank.py` uses python-chess to check that the keyed move is the only option that mates.
- **Minimum time (optional).** `min_seconds` (5–600) overrides the tier's too-fast threshold for one template. Word sets use 10 seconds.

## Lessons

Lessons live in `server/quiz/lessons/`, one JSON object per file. Each has an `id` that starts with `lesson-`, a `title` (shown to the parents), the ids of the original questions it `covers` (never a variant's id; their variants are included, and all covered questions count as one group), a `subject`, a `text` with the worked example, and `steps`. A step has a prompt, at least 3 options, the answer and an explanation. If the right option starts with a number, the step also needs a `verify` expression: the loader evaluates it and refuses the lesson when it doesn't match or when two options show the same number. A bad lesson turns off lessons only, and the parents are told; the quiz keeps running.

Cover groups with several number versions, so that the follow-up questions are new to the child. When lessons are used is described in [how-it-works.md](how-it-works.md#lessons).

## Review records

Answers for maths and numeric logic questions are checked by `verify`. English and multiple-choice templates need a stored review instead, kept in `server/quiz/reviews/`:

- One file per template, `<template-id>.json`. Challenge templates also need a second, adversarial review in `<template-id>.pass2.json`.
- Each record names its reviewer and model, and holds a verdict, a set of checks and the template's content hash. The checks are: the keyed answer is the only correct one, the distractors are unambiguous, the reading level fits, the content suits a child, the facts are accurate, and vocab sentences appear in the passage.
- The loader refuses any template whose review is missing, failed or **stale**. Editing a template changes its content hash, so every edit needs a fresh review.

`server/scripts/review_bank.py` writes these records. It sends templates in batches to an LLM reviewer, parses a strict one-line JSON verdict and writes one file per template. It never edits templates.

- By default it uses the Codex CLI in read-only mode.
- With `--cmd`, it uses any command that reads the prompt on stdin and prints the reply on stdout, such as another LLM's CLI. Name the reviewer with `--reviewer`.
- `--pass 2` runs the adversarial pass, `--only <id>…` reviews specific templates and `--stale` re-reviews only templates that changed.
- A human reviewer can write a record by hand in the same format, using their own name as the reviewer.

The records shipped in this repository were produced by an LLM reviewer. Treat them as a first filter, not a guarantee.

## Generated questions

Parents can ask for new questions from Telegram with `/quiz generate`. Nothing runs on a schedule: the daily summary only suggests a run when open mistakes have no practice variants yet or a subject is running low on questions that were never asked.

- `server/src/ltp/quiz/generate.py` plans the run, asks the LLM (`server/src/ltp/llm.py`, DeepSeek by default, key in `DEEPSEEK_API_KEY`) and checks every candidate like the shipped bank: loader validation, the `verify` expression, python-chess for chess, no duplicate prompts. Every candidate, numeric ones included, also gets an LLM review.
- Nothing goes live by itself. The same model writes the question, its formula and the review, so each batch waits in `pending/` until a parent checks it with `/quiz pending` and runs `/quiz publish <batch>`.
- Generated files live under `quiz.extra_bank_dir` (default `server/data/bank_extra/`, outside git): `bank/` for published batches, `reviews/`, `pending/` and `archive/`. The daemon reloads the bank when these files change. If a published batch stops loading, the quiz falls back to the shipped bank.

## Changing the bank

1. Edit or add templates in `server/quiz/bank/`. `uv run python scripts/check_bank_draft.py` checks their structure before any review exists.
2. Run `uv run python scripts/review_bank.py` (plus `--pass 2` for challenge templates) in `server/`, and fix anything it fails.
3. Run `uv run pytest tests/test_production_bank.py` to confirm that the bank loads and still meets its size and mix targets.
4. Restart the service.

Parents can use `/quiz check` in Telegram to spot-check a random live question with its answer, and `/quiz bad <id>` to pull one immediately.

Automated tests use their own small bank in `server/tests/sample_bank/`, so changes to the real bank never break them.
