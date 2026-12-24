"""Mistake book: which templates the child got wrong, and when to ask them again.

Derived from attempt history, no extra state. A template enters the book on a mistake
(wrong answer, hint, skip, exhaustion). Clean answers afterwards move it along a spaced
schedule; after MASTERY clean answers in a row it leaves the book. Any new mistake
restarts the schedule.

`tally` sums up every template the child was asked. A template retires once it is known for
good: MASTERY clean answers in a row after a mistake, or RETIRE_CLEAN clean answers at least
RETIRE_GAP apart if it was never missed (one could be a lucky guess, two close together
could be short-term memory).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from ltp.quiz.bank import LESSON_KIND
from ltp.store import Attempt

INTERVALS = (timedelta(days=1), timedelta(days=3), timedelta(days=7))
MASTERY = len(INTERVALS)
RETIRE_CLEAN = 2
RETIRE_GAP = timedelta(days=30)
HARD_MISTAKES = 3  # this many mistakes on one template deserve a parent's attention
_MISTAKE_OUTCOMES = {"lost", "parts_wrong", "half", "hint"}


def is_mistake(a: Attempt) -> bool:
    return (a.state in ("exhausted", "skipped") or a.wrong_count > 0 or a.hints_used > 0
            or a.outcome in _MISTAKE_OUTCOMES)


def _finished(attempts: list[Attempt]) -> list[Attempt]:
    """Finished questions in order; lessons are teaching, not questions."""
    done = [a for a in attempts if a.state != "issued" and a.finished_utc is not None
            and a.snapshot.get("kind") != LESSON_KIND]
    return sorted(done, key=lambda x: (x.finished_utc, x.id))


def is_clean(a: Attempt) -> bool:
    return a.state == "correct" and not is_mistake(a)


@dataclass(frozen=True)
class Entry:
    template_id: str
    kind: str
    streak: int              # clean answers since the last mistake
    last_utc: datetime       # last mistake or clean answer
    last_instance: str

    @property
    def mastered(self) -> bool:
        return self.streak >= MASTERY

    @property
    def due_utc(self) -> datetime | None:
        return None if self.mastered else self.last_utc + INTERVALS[self.streak]


def book(attempts: list[Attempt]) -> dict[str, Entry]:
    """Mistake-book entries per template from one device's terminal attempts (any order)."""
    out: dict[str, Entry] = {}
    for a in _finished(attempts):
        prev = out.get(a.template_id)
        if is_mistake(a):
            out[a.template_id] = Entry(a.template_id, a.snapshot.get("kind", ""), 0,
                                       a.finished_utc, a.instance_id)
        elif prev is not None and is_clean(a):
            out[a.template_id] = Entry(a.template_id, prev.kind, prev.streak + 1,
                                       a.finished_utc, a.instance_id)
    return out


def due(entries: dict[str, Entry], now: datetime) -> list[Entry]:
    """Entries due for review, longest overdue first."""
    ready = [e for e in entries.values() if e.due_utc is not None and e.due_utc <= now]
    return sorted(ready, key=lambda e: (e.due_utc, e.template_id))


@dataclass(frozen=True)
class Tally:
    last_utc: datetime                  # last finished attempt of any outcome
    asked: int = 0
    clean: int = 0
    mistakes: int = 0
    streak: int = 0                     # clean answers since the last mistake
    streak_start: datetime | None = None
    streak_end: datetime | None = None  # latest clean answer of the streak

    @property
    def retired(self) -> bool:
        if self.mistakes:
            return self.streak >= MASTERY
        return (self.streak >= RETIRE_CLEAN and self.streak_start is not None
                and self.streak_end is not None
                and self.streak_end - self.streak_start >= RETIRE_GAP)

    @property
    def hard(self) -> bool:
        return self.mistakes >= HARD_MISTAKES and not self.retired


def tally(attempts: list[Attempt]) -> dict[str, Tally]:
    """Totals per template from one device's attempts (any order); open ones are ignored."""
    out: dict[str, Tally] = {}
    for a in _finished(attempts):
        t = out.get(a.template_id) or Tally(a.finished_utc)
        t = replace(t, last_utc=a.finished_utc, asked=t.asked + 1)
        if is_mistake(a):
            t = replace(t, mistakes=t.mistakes + 1, streak=0,
                        streak_start=None, streak_end=None)
        elif is_clean(a):
            t = replace(t, clean=t.clean + 1, streak=t.streak + 1,
                        streak_start=t.streak_start or a.finished_utc,
                        streak_end=a.finished_utc)
        out[a.template_id] = t
    return out
