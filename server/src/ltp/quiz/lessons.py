"""Short interactive lessons for groups of questions the child is stuck on.

A group is an original question plus every variant of it (`QuizBank.root`). Progress is
derived from attempt history, no extra state. Misses since the last clean answer make a
group stuck; the child then gets a lesson, and follow-up questions with new numbers right
after it, one day later and three days after that. Three clean ones mean learned. A missed one
repeats the lesson; the second miss rests the group for REST_DAYS.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path

from ltp.quiz.bank import (LESSON_KIND, SUBJECTS, BankError, Instance, content_hash,
                           validate_options, verified_value)
from ltp.quiz.mistakes import is_clean
from ltp.store import Attempt

STUCK_MISSES = 3          # misses in a row, at least one of them a real try
STUCK_SKIPS = 4           # misses in a row when the child never tried
CHECK_GAPS = (0, 1, 3)    # days before each follow-up question
MAX_FAILED = 2            # missed follow-ups before the parents are told
REST_DAYS = 14
ID_PREFIX = "lesson-"  # keeps lesson ids apart from question ids
MIN_SECONDS = 20
MIN_STEP_OPTIONS = 3
_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")


class Phase(Enum):
    IDLE = "idle"
    TEACH = "teach"
    CHECK = "check"
    REST = "rest"


@dataclass(frozen=True)
class Lesson:
    id: str
    title: str                # shown to the parents
    covers: tuple[str, ...]   # original question ids of the groups it teaches
    subject: str
    text: str
    steps: tuple[dict, ...]
    content_hash: str

    def instance(self, intro: str) -> Instance:
        parts = [{"id": f"s{n}", "prompt": s["prompt"],
                  "options": [(o["id"], o["text"]) for o in s["options"]],
                  "answer": s["answer"], "explanation": s["explanation"]}
                 for n, s in enumerate(self.steps, 1)]
        return Instance(
            template_id=self.id, instance_id=self.id, subject=self.subject, kind=LESSON_KIND,
            tier="regular", prompt="", figure=None, hints=(), explanation="",
            answer_type="passage", answer="", options=(), content_hash=self.content_hash,
            passage={"text": f"{intro}\n\n{self.text}", "parts": parts, "vocab": []},
            min_seconds=MIN_SECONDS)


# -- loading ------------------------------------------------------------------------
def _leading_number(text: str) -> Decimal | None:
    m = _NUMBER.match(text.strip())
    return Decimal(m.group()) if m else None


def _step_problems(n: int, s: object) -> list[str]:
    if not isinstance(s, dict):
        return [f"step {n} must be an object"]
    out = [f"step {n}: {key} must be a non-empty string" for key in ("prompt", "explanation")
           if not isinstance(s.get(key), str) or not s[key].strip()]
    options = validate_options(s.get("options"), MIN_STEP_OPTIONS, f"step {n}", out.append)
    if not options:
        return out
    numbers = [x for _, text in options if (x := _leading_number(text)) is not None]
    if len(set(numbers)) != len(numbers):
        out.append(f"step {n}: two options have the same number")
    answer = s.get("answer")
    keyed = dict(options).get(answer) if isinstance(answer, str) else None
    if keyed is None:
        return [*out, f"step {n}: answer {answer!r} is not an option id"]
    number, verify = _leading_number(keyed), s.get("verify")
    if number is None:
        return out
    if not isinstance(verify, str) or not verify.strip():
        return [*out, f"step {n}: a numeric answer needs verify"]
    try:
        value = verified_value(verify, {})
    except ValueError as exc:
        return [*out, f"step {n}: verify failed ({exc})"]
    if value != number:
        out.append(f"step {n}: verify gives {value}, keyed answer is {keyed!r}")
    return out


def _problems(t: dict) -> list[str]:
    out = [f"{key} must be a non-empty string" for key in ("title", "text")
           if not isinstance(t.get(key), str) or not t[key].strip()]
    covers = t.get("covers")
    if (not isinstance(covers, list) or not covers
            or not all(isinstance(c, str) and c for c in covers)):
        out.append("covers must be a non-empty list of question ids")
    if not isinstance(t.get("subject"), str) or t["subject"] not in SUBJECTS:
        out.append(f"subject must be one of {sorted(SUBJECTS)}")
    steps = t.get("steps")
    if not isinstance(steps, list) or not steps:
        return [*out, "steps must be a non-empty list"]
    for n, s in enumerate(steps, 1):
        out += _step_problems(n, s)
    return out


def parse(t: object) -> Lesson:
    lid = t.get("id") if isinstance(t, dict) else None
    if not isinstance(lid, str) or not lid:
        raise BankError([f"<unknown lesson>: missing id in {str(t)[:60]}"])
    if not lid.startswith(ID_PREFIX):
        raise BankError([f"{lid}: id must start with {ID_PREFIX}"])
    if problems := _problems(t):
        raise BankError([f"{lid}: {p}" for p in problems])
    return Lesson(lid, t["title"], tuple(t["covers"]), t["subject"], t["text"],
                  tuple(t["steps"]), content_hash(t))


def load(directory: Path) -> tuple[Lesson, ...]:
    """Every lesson in `directory` (one JSON object per file); BankError lists all problems."""
    out: list[Lesson] = []
    problems: list[str] = []
    ids: set[str] = set()
    covered: dict[str, str] = {}
    for path in sorted(Path(directory).glob("*.json")):
        try:
            item = parse(json.loads(path.read_text(encoding="utf-8")))
        except BankError as exc:
            problems += exc.problems
            continue
        except (OSError, ValueError) as exc:
            problems.append(f"{path.name}: cannot read lesson ({exc})")
            continue
        if item.id in ids:
            problems.append(f"{item.id}: duplicate lesson id")
        ids.add(item.id)
        for group in item.covers:
            if group in covered:
                problems.append(f"{item.id}: {group} is already covered by {covered[group]}")
            covered[group] = item.id
        out.append(item)
    if problems:
        raise BankError(problems)
    return tuple(out)


# -- progress -----------------------------------------------------------------------
@dataclass(frozen=True)
class Progress:
    missed: int = 0             # misses since the last clean answer
    tried: bool = False         # at least one of them was a real try
    taught: bool = False        # lesson finished, follow-up questions running
    clean: int = 0              # clean follow-ups since the lesson
    failed: int = 0             # missed follow-ups
    skips: int = 0              # times in a row the lesson itself was skipped
    due: date | None = None     # next follow-up, or the end of the rest
    learned: date | None = None
    last_id: str = ""           # attempt that led to this state

    @property
    def stuck(self) -> bool:
        return self.missed >= STUCK_SKIPS or (self.missed >= STUCK_MISSES and self.tried)

    def phase(self, today: date) -> Phase:
        if self.taught:
            return Phase.CHECK
        if self.failed >= MAX_FAILED and self.due is not None and today < self.due:
            return Phase.REST
        return Phase.TEACH if self.failed or self.stuck else Phase.IDLE


def _after_lesson(p: Progress, a: Attempt) -> Progress:
    if a.state == "skipped":
        return replace(p, skips=p.skips + 1)
    return replace(p, taught=True, clean=0, skips=0, failed=0 if p.failed >= MAX_FAILED else p.failed,
                   due=a.day, last_id=a.id)


def _after_question(p: Progress, a: Attempt) -> Progress:
    missed = a.state in ("exhausted", "skipped") or a.outcome == "lost"
    clean = not missed and is_clean(a) and a.outcome != "too_fast"
    if not p.taught:
        if p.failed:  # only the lesson moves things on
            return p
        if missed:
            tried = a.state != "skipped" or a.wrong_count > 0
            return replace(p, missed=p.missed + 1, tried=p.tried or tried, last_id=a.id)
        return Progress(learned=p.learned, last_id=p.last_id) if clean else p
    if p.due is not None and a.day < p.due:  # not the follow-up, just asked early
        return p
    if missed:
        return replace(p, taught=False, clean=0, failed=p.failed + 1, last_id=a.id,
                       due=a.day + timedelta(days=REST_DAYS))
    if not clean:  # right in the end or too fast: ask again tomorrow
        return replace(p, due=a.day + timedelta(days=1), last_id=a.id)
    if p.clean + 1 >= len(CHECK_GAPS):
        return Progress(learned=a.day, last_id=a.id)
    return replace(p, clean=p.clean + 1, last_id=a.id,
                   due=a.day + timedelta(days=CHECK_GAPS[p.clean + 1]))


def progress(attempts: Iterable[Attempt], lesson_id: str | None) -> Progress:
    """Where the child stands with one group, from the attempts of its questions and of its
    lesson (any order). Expired attempts say nothing either way."""
    done = [a for a in attempts if a.finished_utc is not None
            and a.state not in ("issued", "expired")]
    p = Progress()
    for a in sorted(done, key=lambda x: (x.finished_utc, x.issued_utc, x.id)):
        p = _after_lesson(p, a) if a.template_id == lesson_id else _after_question(p, a)
    return p
