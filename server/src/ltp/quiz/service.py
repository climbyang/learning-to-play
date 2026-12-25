"""Quiz service: server-authoritative attempts, grading, rewards and limits.

Every operation runs inside `Monitor.quiz_txn` (one lock, one transaction). Attempts
carry a snapshot of everything needed to render and finish them, so bank updates
never affect a running attempt. All times come from the server clock.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import logging
import random
import secrets
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, TypeVar

from ltp.config import QuizSettings
from ltp.monitor import Monitor, QuizContext
from ltp.quiz import lessons as ls
from ltp.quiz import mistakes as mk
from ltp.quiz import passage as ps
from ltp.quiz.bank import LESSON_KIND, WORD_SET_KIND, Instance, QuizBank, check_answer
from ltp.store import ALL_TIME, Attempt, Store

log = logging.getLogger(__name__)

T = TypeVar("T")
TIERS = ("regular", "challenge")
SEED_KEY = "quiz:challenge_seed"
DISABLED_PREFIX = "quiz:disabled:"
REVIEW_EVERY = 3  # every 3rd regular question of the day is a due mistake, if any
MISTAKE_HORIZON = timedelta(days=60)  # history the mistake book looks at
SKIP_LIMIT_EVENT = "quiz_skip_limit"


class QuizUnavailable(Exception):
    """The quiz cannot be used right now: locked | curfew | paused | disabled."""

    def __init__(self, reason: str, retry_after_s: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after_s = retry_after_s


class QuizRejected(Exception):
    """A request was refused: not_found | cooldown | skip_limit | skip_wait | no_skip_challenge
    | bad_input | review_required."""

    def __init__(self, code: str, retry_after_s: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.retry_after_s = retry_after_s


@dataclass(frozen=True)
class AttemptView:
    id: str
    rev: int
    tier: str
    state: str
    prompt: str
    figure: str | None
    answer_type: str
    options: list[dict]
    hints: list[str]
    hints_total: int
    tries_left: int | None
    skips_left: int
    skip_wait_s: int
    outcome: str
    credited_minutes: float
    nominal_minutes: float
    explanation: str | None
    correct_answer: str | None
    # passage sets only; empty defaults for single questions (see ltp.quiz.passage)
    passage: str | None = None
    stage: str | None = None  # parts | vocab | done
    step: int | None = None
    parts: list[dict] = field(default_factory=list)
    vocab: list[dict] = field(default_factory=list)
    parts_right: int = 0
    parts_total: int = 0


@dataclass(frozen=True)
class StatusView:
    remaining_s: float
    quiz_today: int
    earned_minutes: float
    challenge_state: str  # "none" or the state of today's challenge attempt
    available: bool
    reason: str | None
    retry_after_s: int | None = None  # seconds left in a wrong-answer pause, else None


def pick_challenge_index(seed: bytes, day: date, count: int) -> int:
    """Secret-seeded daily choice; unpredictable without the seed."""
    digest = hmac.new(seed, day.isoformat().encode(), hashlib.sha256).digest()
    return int.from_bytes(digest, "big") % count


def kv_seed_provider(store: Store) -> Callable[[], bytes]:
    """Default seed provider: kv `quiz:challenge_seed` (hex), created on first use.

    Called inside the service's transaction, so creation commits with the attempt.
    """
    def provide() -> bytes:
        raw = store.get_kv(SEED_KEY)
        if raw is None:
            seed = secrets.token_bytes(32)
            store.set_kv(SEED_KEY, seed.hex())
            return seed
        return bytes.fromhex(raw)
    return provide


def _fmt(minutes: float) -> str:
    return f"{minutes:g}"


TIER_LABEL = {"regular": "普通", "challenge": "挑战"}
STATE_LABEL = {"correct": "答对", "exhausted": "答错", "skipped": "跳过",
               "expired": "过期", "issued": "进行中"}


TELEGRAM_LIMIT = 4096


HELD = "held"


def _is_lesson(a: Attempt) -> bool:
    return a.snapshot.get("kind") == LESSON_KIND


def _snippet(a: Attempt, limit: int = 40) -> str:
    text = " ".join((a.snapshot.get("prompt") or a.snapshot.get("text") or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _passage_check_text(inst: Instance, budget: int = TELEGRAM_LIMIT) -> str:
    """Parent spot-check of a passage set: text, each part with its answer, vocab meanings.
    Only the passage text is truncated (with an ellipsis) to fit one Telegram message."""
    p = inst.passage or {}
    lines: list[str] = []
    for n, part in enumerate(p["parts"], 1):
        correct = next((t for oid, t in part["options"] if oid == part["answer"]), part["answer"])
        lines.append(f"第{n}题：{part['prompt']}\n答案：{correct}")
    for card in p["vocab"]:
        lines.append(f"单词：{card['word']} — {card['meaning']}")
    tail = "\n\n" + "\n".join(lines)
    text = p["text"]
    room = budget - len(tail)
    if len(text) > room:
        text = text[:max(0, room - 1)].rstrip() + "…"
    out = text + tail
    if len(out) > budget:  # parts+vocab alone overflow: hard-cap the whole message
        out = out[:max(0, budget - 1)].rstrip() + "…"
    return out


class QuizService:
    def __init__(self, bank: QuizBank, monitor: Monitor, store: Store, cfg: QuizSettings,
                 rng: random.Random, seed_provider: Callable[[], bytes] | None = None,
                 lessons: tuple[ls.Lesson, ...] = ()) -> None:
        self.bank = bank
        self.monitor = monitor
        self.store = store
        self.cfg = cfg
        self.rng = rng
        self.lessons = lessons
        self.seed_provider = seed_provider or kv_seed_provider(store)
        # Reloads the bank when generated files change (set by the runtime wiring).
        self.bank_loader: Callable[[], QuizBank] | None = None
        self._bank_sig: tuple | None = None

    def _extra_signature(self) -> tuple:
        root = Path(self.cfg.extra_bank_dir)
        return tuple(sorted((str(p.relative_to(root)), p.stat().st_mtime_ns, p.stat().st_size)
                            for sub in ("bank", "reviews") if (root / sub).is_dir()
                            for p in (root / sub).glob("*.json")))

    def generation_job(self, now: datetime) -> tuple[str, list | None]:
        """One /quiz generate run (blocking; called in a worker thread with its own DB
        connection). Returns the parent message and its publish/drop buttons."""
        from ltp import llm
        from ltp.quiz import generate as gen
        store = Store(self.monitor.s.db_path)
        result = gen.run(self.cfg, store, sorted(self.cfg.tokens), now,
                         lambda prompt, model: llm.chat(prompt, model=model))
        buttons = gen.batch_buttons(result.batch, len(result.pending)) if result.pending else None
        return gen.summary(result), buttons

    def maybe_reload(self) -> bool:
        """Pick up newly generated or published questions; keep the old bank on failure."""
        if self.bank_loader is None:
            return False
        sig = self._extra_signature()
        if sig == self._bank_sig:  # None at start: the first check always loads once
            return False
        self._bank_sig = sig
        try:
            self.bank = self.bank_loader()
        except Exception as exc:  # a bad generated file must never take the quiz down
            log.warning("generated questions not loaded, keeping the current bank: %s", exc)
            return False
        log.info("quiz bank reloaded: %d templates", len(self.bank.templates()))
        return True

    # -- transaction plumbing ------------------------------------------------
    async def _txn(self, fn: Callable[[QuizContext], T], *, write: bool, device: str) -> T:
        def run(ctx: QuizContext) -> T:
            self.store.expire_before(ctx.day, ctx.now)
            if write:
                self._guard(ctx, device)
            return fn(ctx)
        return await self.monitor.quiz_txn(run)

    async def _write(self, device: str, attempt_id: str, rev: int,
                     fn: Callable[[QuizContext, Attempt], AttemptView]) -> AttemptView:
        """A write on an existing attempt. Ownership and the rev check run before the
        availability guard: a stale-rev retry (e.g. of the submit that triggered the pause)
        must get the current view, not 503, because its write already landed."""
        def run(ctx: QuizContext) -> AttemptView:
            self.store.expire_before(ctx.day, ctx.now)
            a = self._owned(device, attempt_id)
            if rev != a.rev:
                return self._view(a)
            self._guard(ctx, device)
            return fn(ctx, a)
        return await self.monitor.quiz_txn(run)

    def _unavailable(self, ctx: QuizContext, device: str) -> QuizUnavailable | None:
        if not self.cfg.enabled:
            return QuizUnavailable("disabled")
        if ctx.blocked is not None:
            return QuizUnavailable(ctx.blocked)
        if self.store.wrong_total(device, ctx.day) >= self.cfg.wrong_pause_threshold:
            wrongs = [a.last_wrong_utc for a in self._today(device, ctx.day)
                      if a.last_wrong_utc is not None]
            if wrongs:
                until = max(wrongs) + timedelta(minutes=self.cfg.wrong_pause_minutes)
                if ctx.now < until:
                    return QuizUnavailable(
                        "paused", math.ceil((until - ctx.now).total_seconds()))
        return None

    def _guard(self, ctx: QuizContext, device: str) -> None:
        exc = self._unavailable(ctx, device)
        if exc is not None:
            raise exc

    def _today(self, device: str, day: date) -> list[Attempt]:
        return [a for a in self.store.attempts_on(day) if a.device == device]

    def _correct_today(self, device: str, day: date) -> int:
        return sum(1 for a in self._today(device, day)
                   if a.state == "correct" and not _is_lesson(a))

    def _owned(self, device: str, attempt_id: str) -> Attempt:
        a = self.store.get_attempt(attempt_id)
        if a is None or a.device != device:
            raise QuizRejected("not_found")
        return a

    def _skip_wait(self, a: Attempt, now: datetime) -> int:
        """Seconds until an open regular attempt may be skipped."""
        if a.state != "issued" or a.tier == "challenge":
            return 0
        ready = a.issued_utc + timedelta(seconds=self.cfg.skip_wait_s)
        return max(0, math.ceil((ready - now).total_seconds()))

    def _skips_used(self, device: str, day: date) -> int:
        # A skipped passage always uses a skip, even after a wrong part.
        return sum(1 for a in self._today(device, day)
                   if a.tier == "regular" and a.state == "skipped"
                   and (not a.reward_lost or ps.is_passage(a)))

    # -- views ---------------------------------------------------------------
    def _view(self, a: Attempt) -> AttemptView:
        snap = a.snapshot
        passage = ps.is_passage(a)
        by_id = {o["id"]: o for o in snap["options"]}
        options = [] if passage else [dict(by_id[oid]) for oid in (a.option_order or [])]
        terminal = a.state != "issued"
        choice = snap["answer_type"] == "choice"
        skips_left = (0 if a.tier == "challenge"
                      else max(0, self.cfg.skips_per_day - self._skips_used(a.device, a.day)))
        extra = ps.view_fields(a) if passage else {}
        return AttemptView(
            id=a.id, rev=a.rev, tier=a.tier, state=a.state, prompt=snap["prompt"], figure=snap["figure"],
            answer_type=snap["answer_type"], options=options,
            hints=list(snap["hints"][:a.hints_used]), hints_total=len(snap["hints"]),
            tries_left=(None if choice or passage
                        else max(0, self.cfg.numeric_tries - a.wrong_count)),
            skips_left=skips_left, skip_wait_s=self._skip_wait(a, self.monitor._now()),
            outcome=a.outcome,
            credited_minutes=a.credited_minutes, nominal_minutes=a.nominal_minutes,
            explanation=snap["explanation"] if terminal and not passage else None,
            correct_answer=a.answer if terminal and not passage else None,
            **extra,
        )

    # -- selection -----------------------------------------------------------
    def _enabled(self, tier: str) -> list[Instance]:
        return [i for i in self.bank.instances(tier)
                if self.store.get_kv(DISABLED_PREFIX + i.template_id) is None]

    # -- parent-facing read/write helpers (called under the monitor lock) ---------
    def today_lines(self, day: date) -> list[str]:
        tz = self.monitor.s.timezone
        lines = []
        for a in self.store.attempts_on(day):
            line = (f"{a.issued_utc.astimezone(tz):%H:%M} {TIER_LABEL.get(a.tier, a.tier)} "
                    f"{a.template_id} {STATE_LABEL.get(a.state, a.state)} "
                    f"+{_fmt(a.credited_minutes)}")
            if ps.is_passage(a) and a.progress["parts"]:
                right = sum(1 for p in a.progress["parts"] if p["correct"])
                line += f" 答对 {right}/{len(a.snapshot['parts'])}"
            lines.append(line)
        return lines

    def spot_check(self, budget: int = TELEGRAM_LIMIT) -> tuple[str, str]:
        pool = self._enabled("regular") + self._enabled("challenge")
        if not pool:
            raise QuizUnavailable("disabled")
        inst = self.rng.choice(pool)
        if inst.answer_type == "passage":
            return inst.instance_id, _passage_check_text(inst, budget)
        answer = inst.answer
        if inst.answer_type == "choice":
            answer = next((text for oid, text in inst.options if oid == inst.answer), answer)
        return inst.instance_id, f"{inst.prompt}\n答案：{answer}"

    def disable_template(self, template_id: str) -> bool:
        if template_id not in {*self.bank.templates(), *(x.id for x in self.lessons)}:
            return False
        self.store.set_kv(DISABLED_PREFIX + template_id, "1")
        return True

    def daily_digest(self, day: date) -> str:
        attempts = self.store.attempts_on(day)
        correct = sum(1 for a in attempts if a.state == "correct" and not _is_lesson(a))
        too_fast = sum(1 for a in attempts if a.outcome == "too_fast")
        start, _ = self.monitor._day_bounds(day)
        skip_limit = self.store.count_events(SKIP_LIMIT_EVENT, start)
        denied = self.store.count_events("quiz_denied", start)
        text = (f"答题：答对 {correct} 题，计入 {_fmt(self.store.quiz_credit_minutes(day))} 分钟，"
                f"太快 {too_fast} 次，跳过达上限 {skip_limit} 次，拒绝请求 {denied} 次")
        _, end = self.monitor._day_bounds(day)
        for device in sorted(self.cfg.tokens):
            text += "".join("\n" + line for line in self.lesson_lines(device, day))
            entries = self.mistake_book(device, end)
            if not entries:
                continue
            open_ = [e for e in entries.values() if not e.mastered]
            new_today = sorted(e.template_id for e in open_
                               if e.streak == 0 and start <= e.last_utc < end)
            text += (f"\n错题本：待复习 {len(open_)} 题（到期 {len(mk.due(entries, end))}），"
                     f"已掌握 {len(entries) - len(open_)} 题")
            if new_today:
                text += "；今天新错：" + "、".join(new_today[:8])
            hard = self._newly_hard(device, start, end)
            if hard:
                text += ("\n🧩 反复出错：" + "、".join(hard[:8])
                         + "。可以一起讲讲，或用 /quiz bad <id> 下架")
        from ltp.quiz import generate as gen
        if (hint := gen.suggestion(self.cfg, self.store, sorted(self.cfg.tokens), end)):
            text += "\n" + hint
        return text

    def _newly_hard(self, device: str, start: datetime, end: datetime) -> list[str]:
        """Questions that reached HARD_MISTAKES between `start` and `end`."""
        history = [a for a in self.store.attempts_since(device, "regular", ALL_TIME)
                   if a.finished_utc is not None and a.finished_utc < end]
        before = mk.tally([a for a in history if a.finished_utc < start])
        covered = self._covered_groups()
        return [f"{tid}（{t.mistakes} 次）" for tid, t in sorted(mk.tally(history).items())
                if t.hard and self.bank.root(tid) not in covered
                and (tid not in before or before[tid].mistakes < mk.HARD_MISTAKES)]

    def stats_text(self, template_id: str = "") -> str:
        """Usage of the whole bank, or of one question, for the parents."""
        if template_id:
            return self._question_stats(template_id)
        lines = []
        for device in sorted(self.cfg.tokens):
            for tier in TIERS:
                subjects = {i.template_id: i.subject for i in self._enabled(tier)}
                seen = {k: t for k, t in self._tally(device, tier).items() if k in subjects}
                retired = sum(1 for t in seen.values() if t.retired)
                lines.append(f"📚 {device} {TIER_LABEL[tier]}题 {len(subjects)} 道：没出过 "
                             f"{len(subjects) - len(seen)}，出过 {len(seen) - retired}，"
                             f"已退役 {retired}")
                if tier != "regular":
                    continue
                left = Counter(s for k, s in subjects.items() if k not in seen)
                lines.append("没出过的：" + "，".join(
                    f"{s} {left[s]}" for s in sorted(set(subjects.values()))))
                hard = sorted((k for k, t in seen.items() if t.hard),
                              key=lambda k: (-seen[k].mistakes, k))
                if hard:
                    lines.append("🧩 反复出错：" + "、".join(
                        f"{k}（{seen[k].mistakes} 次）" for k in hard[:10]))
                lines += self.lesson_lines(device, self.monitor.business_day(self.monitor._now()))
        lines.append("单题明细：/quiz stats <id>")
        return "\n".join(lines)

    def _question_stats(self, template_id: str) -> str:
        tier = next((t for t in TIERS for i in self.bank.instances(t)
                     if i.template_id == template_id), None)
        if tier is None:
            return f"找不到 {template_id}"
        lines = [template_id]
        for device in sorted(self.cfg.tokens):
            t = self._tally(device, tier).get(template_id)
            if t is None:
                lines.append(f"{device}：还没出过")
                continue
            last = t.last_utc.astimezone(self.monitor.s.timezone)
            lines.append(f"{device}：出过 {t.asked} 次，干净答对 {t.clean} 次，"
                         f"出错或跳过 {t.mistakes} 次，上次 {last:%m-%d}"
                         + ("，已退役" if t.retired else ""))
        if self.store.get_kv(DISABLED_PREFIX + template_id) is not None:
            lines.append("已下架")
        return "\n".join(lines)

    def mistake_book(self, device: str, now: datetime) -> dict[str, mk.Entry]:
        return mk.book(self.store.attempts_since(device, "regular", now - MISTAKE_HORIZON))

    def _pick_review(self, device: str, now: datetime, day: date,
                     pool: list[Instance]) -> tuple[Instance, str] | None:
        """Every REVIEW_EVERY-th regular question of the day re-asks a due mistake, with
        different numbers where the template has them ("fresh"), else as practice."""
        today = [x for x in self._today(device, day)
                 if x.tier == "regular" and not _is_lesson(x)]
        if len(today) % REVIEW_EVERY != REVIEW_EVERY - 1:
            return None
        last = self.store.last_attempt(device, "regular")
        by_template: dict[str, list[Instance]] = {}
        for i in pool:
            by_template.setdefault(i.template_id, []).append(i)
        for entry in mk.due(self.mistake_book(device, now), now):
            if entry.template_id not in by_template or (
                    last is not None and last.template_id == entry.template_id):
                continue
            others = [i for i in by_template[entry.template_id]
                      if i.instance_id != entry.last_instance]
            if others:
                return self.rng.choice(others), "fresh"
            return by_template[entry.template_id][0], "practice"
        return None

    def _pick_regular(self, device: str, now: datetime,
                      day: date | None = None) -> tuple[Instance, str | None]:
        pool = self._enabled("regular")
        if not pool:
            raise QuizUnavailable("disabled")
        if day is not None:
            lesson, pool = self._lesson_turn(device, day, pool)
            if lesson is not None:
                return lesson
            if review := self._pick_review(device, now, day, pool):
                return review
        candidates = self._freshest(device, "regular", pool, now)
        last = self.store.last_attempt(device, "regular")
        last_kind = last.snapshot["kind"] if last is not None else None
        # Freshness beats kind variety.
        candidates = [c for c in candidates if c[0].kind != last_kind] or candidates
        return self.rng.choice(candidates)

    # -- lessons ---------------------------------------------------------------
    def _active_lessons(self) -> list[ls.Lesson]:
        if self.cfg.lessons_per_day == 0:
            return []
        return [x for x in self.lessons if self.store.get_kv(DISABLED_PREFIX + x.id) is None]

    def _covered_groups(self) -> set[str]:
        return {group for x in self._active_lessons() for group in x.covers}

    def _lesson_progress(self, history: list[Attempt]) -> list[tuple[ls.Lesson, ls.Progress]]:
        return [(x, ls.progress([a for a in history if a.template_id == x.id
                                 or self.bank.root(a.template_id) in x.covers], x.id))
                for x in self._active_lessons()]

    def _lesson_turn(self, device: str, day: date, pool: list[Instance]
                     ) -> tuple[tuple[Instance, str | None] | None, list[Instance]]:
        """A follow-up question that is due, else today's lesson, else None; plus the pool
        without the groups that are waiting for either."""
        if not self._active_lessons():
            return None, pool
        history = self.store.attempts_since(device, "regular", ALL_TIME)
        taught_today = [a.template_id for a in history if a.day == day and _is_lesson(a)]
        waiting: list[tuple[ls.Lesson, ls.Progress, list[Instance]]] = []
        held: set[str] = set()
        for lesson, p in self._lesson_progress(history):
            phase = p.phase(day)
            questions = [i for i in pool if self.bank.root(i.template_id) in lesson.covers]
            if phase is ls.Phase.IDLE or not questions:
                continue
            if phase is ls.Phase.CHECK and p.due <= day:
                return self._follow_up(questions, history, day), pool
            if not (phase is ls.Phase.TEACH and p.skips):  # skipping a lesson is no way out
                held.update(lesson.covers)
            if phase is ls.Phase.TEACH and lesson.id not in taught_today:
                waiting.append((lesson, p, questions))
        if waiting and len(taught_today) < self.cfg.lessons_per_day:
            lesson, _, questions = max(
                waiting, key=lambda x: (-x[1].skips, x[1].failed, x[1].missed))
            return (lesson.instance(self._lesson_intro(questions, history, day)), None), pool
        return None, [i for i in pool if self.bank.root(i.template_id) not in held] or pool

    def _follow_up(self, questions: list[Instance], history: list[Attempt],
                   day: date) -> tuple[Instance, str]:
        """A version the child never saw, else the one seen longest ago; that one is practice
        while its answer was shown within dedup_days."""
        last = {a.instance_id: a for a in history}
        if new := [i for i in questions if i.instance_id not in last]:
            return self.rng.choice(new), "fresh"
        oldest = min(questions, key=lambda i: last[i.instance_id].issued_utc)
        rested = (day - last[oldest.instance_id].day).days >= self.cfg.dedup_days
        return oldest, "fresh" if rested else "practice"

    def _lesson_intro(self, questions: list[Instance], history: list[Attempt],
                      day: date) -> str:
        """Promises only what the follow-up is sure to pay, whichever question it will be."""
        minutes = self.cfg.lesson_minutes
        kinds = {i.kind for i in questions}
        paid = (self._follow_up(questions, history, day)[1] == "fresh"
                and not any(self._kind_limit_reached(k, day) for k in kinds))
        then = f": +{min(map(self._regular_minutes, kinds))} min" if paid else ""
        held = (f"\nAnswer that question and this lesson adds +{minutes} min. "
                "Skip it and the lesson adds nothing." if minutes else "")
        return (f"Learn this trick{' (one slip is OK)' if minutes else ''}.\n"
                f"Then solve one like it{then}.{held}")

    def _finish_lesson(self, a: Attempt, ctx: QuizContext) -> None:
        wrong, steps = ps.wrong_parts(a), len(a.snapshot["parts"])
        nominal = self.cfg.lesson_minutes if wrong <= 1 else 0
        if wrong > 1:
            outcome = "parts_wrong"
        elif (ctx.now - a.issued_utc).total_seconds() < a.snapshot["min_seconds"]:
            outcome = "too_fast"
        elif not nominal:
            outcome = "practice"
        else:
            outcome = HELD
        self.store.update_attempt(
            a.id, state="exhausted" if wrong > 1 else "correct", finished_utc=ctx.now,
            nominal_minutes=float(nominal), credited_minutes=0.0, outcome=outcome)
        ctx.notify(f"📘 学完小课「{self._lesson_title(a)}」（{steps} 步对了 {steps - wrong} 步）"
                   + {"too_fast": "（答得太快，没有奖励）",
                      "parts_wrong": "（错了不止一步，没有奖励）",
                      HELD: f"，做完接下来的同类题再发 +{_fmt(nominal)} 分钟"}.get(outcome, "")
                   + "，接着出一道同类题")

    def _lesson_title(self, a: Attempt) -> str:
        return next((x.title for x in self.lessons if x.id == a.template_id), a.template_id)

    def _settle_lesson_reward(self, a: Attempt, ctx: QuizContext) -> None:
        """A finished lesson is paid when the child answers the question that follows it,
        right or wrong; skipping that question drops the lesson's minutes."""
        if (a.state not in ("correct", "exhausted", "skipped") or a.tier != "regular"
                or _is_lesson(a)):
            return
        root = self.bank.root(a.template_id)
        waiting = {x.id for x in self.lessons if root in x.covers}
        if not waiting:
            return
        for held in self.store.attempts_since(a.device, "regular", ALL_TIME):
            if held.template_id not in waiting or held.outcome != HELD:
                continue
            title, nominal = self._lesson_title(held), held.nominal_minutes
            if a.state == "skipped":
                self.store.update_attempt(held.id, outcome="forfeited")
                ctx.notify(f"📘 同类题被跳过，小课「{title}」的 {_fmt(nominal)} 分钟没有发")
                continue
            credited = ctx.award(held.id, nominal, f"lesson:{held.template_id}")
            outcome = ("cap_full" if credited <= 0 else "cap" if credited < nominal
                       else "credited")
            self.store.update_attempt(held.id, credited_minutes=float(credited),
                                      outcome=outcome)
            ctx.notify(f"📘 同类题做完了，小课「{title}」+{_fmt(credited)} 分钟"
                       + ("（今日答题奖励已到上限）" if credited < nominal else ""))

    def _lesson_news(self, a: Attempt, ctx: QuizContext) -> None:
        """Tell the parents when the attempt that just finished settled a lesson either way."""
        if a.state == "issued" or a.tier != "regular" or _is_lesson(a):
            return
        if self.bank.root(a.template_id) not in self._covered_groups():
            return
        history = self.store.attempts_since(a.device, "regular", ALL_TIME)
        for lesson, p in self._lesson_progress(history):
            if p.last_id != a.id:
                continue
            if p.failed >= ls.MAX_FAILED:
                ctx.notify(f"⚠️ 「{lesson.title}」学完小课后又有 {p.failed} 次没做出来，孩子还是不会，"
                           f"可能需要你讲一下。这类题先停 {ls.REST_DAYS} 天")
            elif p.learned == ctx.day and p.missed == 0:
                ctx.notify(f"🎉 学会了「{lesson.title}」：学完小课后 {len(ls.CHECK_GAPS)} 次都直接做对")

    def lesson_lines(self, device: str, day: date) -> list[str]:
        """Where the child stands with each lesson, and stuck groups that have none."""
        if not self.cfg.lessons_per_day:
            return []
        _, end = self.monitor._day_bounds(day)
        history = [a for a in self.store.attempts_since(device, "regular", ALL_TIME)
                   if a.issued_utc < end]
        states = []
        for lesson, p in self._lesson_progress(history):
            phase = p.phase(day)
            if phase is ls.Phase.CHECK:
                states.append(f"{lesson.title}：学完了，复考对 {p.clean}/{len(ls.CHECK_GAPS)}")
            elif phase is ls.Phase.TEACH:
                states.append(f"{lesson.title}：" + ("复考没过，等着再学" if p.failed else "等着学")
                              + (f"（小课跳过 {p.skips} 次）" if p.skips else ""))
            elif phase is ls.Phase.REST:
                states.append(f"{lesson.title}：还是不会，停到 {p.due:%m-%d}")
            elif p.learned is not None:
                states.append(f"{lesson.title}：已学会")
        lines = ["📘 小课：" + "；".join(states)] if states else []
        covered = self._covered_groups()
        groups: dict[str, list[Attempt]] = {}
        for a in history:
            if not _is_lesson(a):
                groups.setdefault(self.bank.root(a.template_id), []).append(a)
        stuck = [f"{group}（{_snippet(attempts[-1])}）" for group, attempts in sorted(groups.items())
                 if group not in covered and ls.progress(attempts, None).stuck]
        if stuck:
            lines.append("卡住了，还没有小课：" + "、".join(stuck[:5]))
        return lines

    def _tally(self, device: str, tier: str) -> dict[str, mk.Tally]:
        return mk.tally(self.store.attempts_since(device, tier, ALL_TIME))

    def _freshest(self, device: str, tier: str, pool: list[Instance],
                  now: datetime) -> list[tuple[Instance, str | None]]:
        """The questions to pick from next, each with its review mark: never asked ones, else
        active ones that rested for dedup_days, else whatever was asked longest ago. Retired
        questions only turn up in that last group, marked so that they earn nothing.

        "Asked" = any terminal attempt (its answer was revealed), not only correct ones,
        so skip/exhaust cannot be used to read an answer and get the item back."""
        seen = self._tally(device, tier)
        never = [i for i in pool if i.template_id not in seen]
        if never:
            return [(i, None) for i in never]
        rested_before = now - timedelta(days=self.cfg.dedup_days)
        rested = [i for i in pool if not seen[i.template_id].retired
                  and seen[i.template_id].last_utc <= rested_before]
        if rested:
            return [(i, None) for i in rested]
        oldest = min(seen[i.template_id].last_utc for i in pool)
        return [(i, "retired" if seen[i.template_id].retired else None)
                for i in pool if seen[i.template_id].last_utc == oldest]

    def _pick_challenge(self, device: str, now: datetime,
                        day: date) -> tuple[Instance, str | None]:
        pool = self._enabled("challenge")
        if not pool:
            raise QuizUnavailable("disabled")
        candidates = self._freshest(device, "challenge", pool, now)
        return candidates[pick_challenge_index(self.seed_provider(), day, len(candidates))]

    def _issue(self, device: str, tier: str, inst: Instance, ctx: QuizContext,
               review: str | None = None) -> Attempt:
        options = [{"id": oid, "text": text} for oid, text in inst.options]
        order: Any = None
        answer: Any = inst.answer
        progress: Any = None
        if inst.answer_type == "choice":
            order = [o["id"] for o in options]
            self.rng.shuffle(order)
        snapshot: dict[str, Any] = {
            "prompt": inst.prompt, "figure": inst.figure, "hints": list(inst.hints),
            "explanation": inst.explanation, "answer_type": inst.answer_type,
            "options": options, "content_hash": inst.content_hash,
            "subject": inst.subject, "kind": inst.kind,
        }
        if inst.min_seconds is not None:
            snapshot["min_seconds"] = inst.min_seconds
        if review is not None:
            snapshot["review"] = review
        if inst.answer_type == ps.PASSAGE:
            extra, answer, order, progress = ps.build(inst, self.rng)
            snapshot.update(extra)
        a = Attempt(id=secrets.token_urlsafe(16), device=device, tier=tier,
                    template_id=inst.template_id, instance_id=inst.instance_id,
                    content_hash=inst.content_hash, snapshot=snapshot, answer=answer,
                    option_order=order, day=ctx.day, issued_utc=ctx.now, state="issued",
                    progress=progress)
        self.store.insert_attempt(a)
        return a

    # -- public API ------------------------------------------------------------
    async def status(self, device: str) -> StatusView:
        def fn(ctx: QuizContext) -> StatusView:
            _, used_s, allowance = self.monitor.usage(ctx.now)
            challenge = next((a for a in self._today(device, ctx.day)
                              if a.tier == "challenge"), None)
            exc = self._unavailable(ctx, device)
            return StatusView(
                remaining_s=max(0.0, allowance * 60 - used_s),
                quiz_today=self._correct_today(device, ctx.day),
                earned_minutes=self.store.quiz_credit_minutes(ctx.day),
                challenge_state=challenge.state if challenge is not None else "none",
                available=exc is None, reason=None if exc is None else exc.reason,
                retry_after_s=None if exc is None else exc.retry_after_s)
        return await self._txn(fn, write=False, device=device)

    async def result(self, device: str, attempt_id: str) -> AttemptView:
        return await self._txn(lambda ctx: self._view(self._owned(device, attempt_id)),
                               write=False, device=device)

    async def current(self, device: str, tier: str) -> AttemptView:
        if tier not in TIERS:
            raise QuizRejected("bad_input")
        self.maybe_reload()

        def fn(ctx: QuizContext) -> AttemptView:
            a = self.store.open_attempt(device, tier)
            if a is None and tier == "challenge":
                a = next((x for x in self._today(device, ctx.day) if x.tier == "challenge"), None)
                if a is None:
                    inst, review = self._pick_challenge(device, ctx.now, ctx.day)
                    a = self._issue(device, tier, inst, ctx, review=review)
            elif a is None:
                inst, review = self._pick_regular(device, ctx.now, ctx.day)
                a = self._issue(device, tier, inst, ctx, review=review)
            return self._view(a)
        return await self._txn(fn, write=True, device=device)

    async def open_attempts(self, device: str) -> list[AttemptView]:
        """All issued attempts of the device, regular first. Read-only: never issues."""
        def fn(ctx: QuizContext) -> list[AttemptView]:
            open_ = [a for a in self.store.attempts_on(ctx.day)
                     if a.device == device and a.state == "issued"]
            open_.sort(key=lambda a: TIERS.index(a.tier) if a.tier in TIERS else len(TIERS))
            return [self._view(a) for a in open_]
        return await self._txn(fn, write=False, device=device)

    async def hint(self, device: str, attempt_id: str, rev: int) -> AttemptView:
        def fn(ctx: QuizContext, a: Attempt) -> AttemptView:
            # Passage hints are only available while parts remain.
            usable = not ps.is_passage(a) or ps.stage(a) == "parts"
            if a.state == "issued" and usable and a.hints_used < len(a.snapshot["hints"]):
                self.store.update_attempt(a.id, hints_used=a.hints_used + 1)
                a = self._owned(device, attempt_id)
            return self._view(a)
        return await self._write(device, attempt_id, rev, fn)

    async def skip(self, device: str, attempt_id: str, rev: int) -> AttemptView:
        def fn(ctx: QuizContext, a: Attempt) -> AttemptView:
            if a.state != "issued":
                return self._view(a)
            if a.tier == "challenge":
                raise QuizRejected("no_skip_challenge")
            free = a.reward_lost and not ps.is_passage(a)
            if not free and self._skips_used(device, ctx.day) >= self.cfg.skips_per_day:
                raise QuizRejected("skip_limit")
            if wait := self._skip_wait(a, ctx.now):
                raise QuizRejected("skip_wait", wait)
            self.store.update_attempt(a.id, state="skipped", finished_utc=ctx.now)
            return self._settled(device, attempt_id, ctx)
        return await self._write(device, attempt_id, rev, fn)

    async def submit(self, device: str, attempt_id: str, answer: str, rev: int,
                     step: int | None = None) -> AttemptView:
        # `step` is required for passage sets and ignored for single questions.
        def fn(ctx: QuizContext, a: Attempt) -> AttemptView:
            if a.state != "issued":
                return self._view(a)
            if ps.is_passage(a):
                self._submit_passage(a, answer, step, ctx)
                return self._settled(device, attempt_id, ctx)
            atype = a.snapshot["answer_type"]
            if atype == "choice":
                ids = {o["id"] for o in a.snapshot["options"]}
                if not isinstance(answer, str) or answer.strip() not in ids:
                    raise QuizRejected("bad_input")
            elif a.last_wrong_utc is not None:
                ready = a.last_wrong_utc + timedelta(seconds=self.cfg.wrong_cooldown_s)
                if ctx.now < ready:
                    raise QuizRejected("cooldown",
                                       math.ceil((ready - ctx.now).total_seconds()))
            verdict = check_answer(atype, a.answer, answer)
            if verdict is None:
                raise QuizRejected("bad_input")
            if verdict:
                self._finish_correct(a, ctx)
            elif atype == "choice":
                self.store.update_attempt(a.id, reward_lost=1, wrong_count=a.wrong_count + 1,
                                          last_wrong_utc=ctx.now)
            else:
                wrong = a.wrong_count + 1
                changes: dict[str, Any] = {"wrong_count": wrong, "last_wrong_utc": ctx.now}
                if wrong >= self.cfg.numeric_tries:
                    changes.update(state="exhausted", finished_utc=ctx.now)
                self.store.update_attempt(a.id, **changes)
            return self._settled(device, attempt_id, ctx)
        return await self._write(device, attempt_id, rev, fn)

    def _settled(self, device: str, attempt_id: str, ctx: QuizContext) -> AttemptView:
        a = self._owned(device, attempt_id)
        self._settle_lesson_reward(a, ctx)
        self._lesson_news(a, ctx)
        return self._view(a)

    async def review(self, device: str, attempt_id: str, rev: int) -> AttemptView:
        """The child re-read the current vocab card after a wrong check answer."""
        def fn(ctx: QuizContext, a: Attempt) -> AttemptView:
            if a.state != "issued" or not ps.is_passage(a):
                return self._view(a)
            card = ps.current_card(a) if ps.stage(a) == "vocab" else None
            if card is not None and a.progress["vocab"][card]["need_review"]:
                self.store.update_attempt(
                    a.id, progress=ps.with_card(a.progress, card, need_review=False))
                a = self._owned(device, attempt_id)
            return self._view(a)
        return await self._write(device, attempt_id, rev, fn)

    # -- passage sets ------------------------------------------------------------
    def _submit_passage(self, a: Attempt, answer: str, step: int | None,
                        ctx: QuizContext) -> None:
        """Apply one passage submission; a step other than the current one is a no-op."""
        if not isinstance(step, int) or isinstance(step, bool) or not isinstance(answer, str):
            raise QuizRejected("bad_input")
        if step != ps.current_step(a):
            return
        given = answer.strip()
        if ps.parts_left(a):
            i = len(a.progress["parts"])
            if given not in a.option_order["parts"][i]:
                raise QuizRejected("bad_input")
            correct = given == a.answer["parts"][i]
            changes: dict[str, Any] = {"progress": ps.with_part(
                a.progress, given, correct, len(a.snapshot["parts"]), ctx.now)}
            # wrong parts feed the daily wrong pause; vocab and lesson wrongs never do
            if not correct and not _is_lesson(a):
                changes.update(wrong_count=a.wrong_count + 1, last_wrong_utc=ctx.now)
            self.store.update_attempt(a.id, **changes)
            settled = self.store.get_attempt(a.id)
            if (settled is not None and not ps.parts_left(settled)
                    and ps.current_card(settled) is None):  # no vocab cards (word set)
                self._finish_passage(settled, ctx)
            return
        card = ps.current_card(a)
        if card is None:
            return
        if a.progress["vocab"][card]["need_review"]:
            raise QuizRejected("review_required")
        last = ps.last_vocab_utc(a)
        if last is not None:
            ready = last + timedelta(seconds=self.cfg.vocab_cooldown_s)
            if ctx.now < ready:
                raise QuizRejected("cooldown", math.ceil((ready - ctx.now).total_seconds()))
        if given not in a.option_order["vocab"][card]:
            raise QuizRejected("bad_input")
        stamp = ctx.now.isoformat()
        if given == a.answer["vocab"][card]:
            progress = ps.with_card(a.progress, card, done=True, last_utc=stamp)
        else:
            c = a.progress["vocab"][card]
            progress = ps.with_card(a.progress, card, wrong=c["wrong"] + 1,
                                    need_review=True, last_utc=stamp)
        self.store.update_attempt(a.id, progress=progress)
        settled = self.store.get_attempt(a.id)
        if settled is not None and ps.current_card(settled) is None:
            self._finish_passage(settled, ctx)

    def _finish_passage(self, a: Attempt, ctx: QuizContext) -> None:
        """Settle a passage once its last vocab card is done."""
        if _is_lesson(a):
            self._finish_lesson(a, ctx)
            return
        wrong = ps.wrong_parts(a)
        word_set = a.snapshot.get("kind") == WORD_SET_KIND
        if wrong >= (1 if word_set else 2):  # no reward and no notification
            self.store.update_attempt(a.id, state="exhausted", finished_utc=ctx.now,
                                      outcome="parts_wrong", credited_minutes=0.0)
            return
        challenge = a.tier == "challenge"
        base = self._base_minutes(a)
        nominal = base // 2 if wrong == 1 else base
        if a.hints_used > 0:
            nominal //= 2
        min_s = a.snapshot.get("min_seconds") or (
            self.cfg.min_seconds_passage_challenge if challenge
            else self.cfg.min_seconds_passage_regular)
        done = ps.parse_utc(a.progress["parts_done_utc"])
        elapsed = ((done or ctx.now) - a.issued_utc).total_seconds()
        if elapsed < min_s:
            outcome, credited = "too_fast", 0.0
            reason = f"（答得太快：用时 {elapsed:.0f} 秒，少于 {min_s} 秒，未计入）"
        elif (nc := self._no_credit(a, ctx.day)) is not None:
            (outcome, reason), credited = nc, 0.0
        else:
            credited = ctx.award(a.id, nominal, f"{a.tier}:{a.template_id}")
            if credited <= 0:
                outcome, reason = "cap_full", "（今日答题奖励已到上限，未计入）"
            elif credited < nominal:
                outcome = "cap"
                reason = f"（已到上限，只计入 {_fmt(credited)}/{nominal} 分钟）"
            elif wrong == 1:
                outcome = "half"
                reason = ("（错 1 道小题且用了提示，奖励两次减半）" if a.hints_used > 0
                          else "（错 1 道小题，奖励减半）")
            elif a.hints_used > 0:
                outcome, reason = "hint", "（用了提示，奖励减半）"
            else:
                outcome, reason = "credited", ""
        self.store.update_attempt(a.id, state="correct", finished_utc=ctx.now,
                                  nominal_minutes=float(nominal),
                                  credited_minutes=float(credited), outcome=outcome)
        n = self._correct_today(a.device, ctx.day)
        total = self.store.quiz_credit_minutes(ctx.day)
        n_parts = len(a.snapshot["parts"])
        label = "单词题" if word_set else "阅读题"
        ctx.notify(f"✅ {label}答对 {n_parts - wrong}/{n_parts} +{_fmt(credited)} 分钟"
                   f"（今日 {n} 题，已赚 {_fmt(total)} 分钟）{reason}")
        if challenge:
            ctx.notify("🏆 今日挑战完成")

    # -- grading -----------------------------------------------------------------
    @staticmethod
    def _family(kind: str, table: Mapping[str, int]) -> str | None:
        """The key of `table` covering this kind ("vocab" covers vocab_*), if any."""
        return next((f for f in table if kind == f or kind.startswith(f + "_")), None)

    def _base_minutes(self, a: Attempt) -> int:
        if a.tier == "challenge":
            return self.cfg.challenge_minutes
        return self._regular_minutes(a.snapshot.get("kind") or "")

    def _regular_minutes(self, kind: str) -> int:
        family = self._family(kind, self.cfg.kind_minutes)
        return self.cfg.regular_minutes if family is None else self.cfg.kind_minutes[family]

    def _no_credit(self, a: Attempt, day: date) -> tuple[str, str] | None:
        """Outcome and parent note for a correct answer that earns nothing by design."""
        if a.snapshot.get("review") == "practice":
            return "practice", "（错题复习，答案之前看过，这题算练习，未计入）"
        if a.snapshot.get("review") == "retired":
            return "practice", "（这题早就掌握，已退役，这题算练习，未计入）"
        limit = (None if a.tier == "challenge"
                 else self._kind_limit_reached(a.snapshot.get("kind") or "", day, a.id))
        if limit is not None:
            return "kind_cap", f"（这类题今天已奖励 {limit} 个，这题算练习，未计入）"
        return None

    def _kind_limit_reached(self, kind: str, day: date, but: str = "") -> int | None:
        """The daily limit when this kind's family already used it up today, not counting
        the attempt `but`."""
        table = self.cfg.kind_daily_limit
        family = self._family(kind, table)
        if family is None:
            return None
        used = sum(1 for x in self.store.attempts_on(day)
                   if x.id != but and x.tier == "regular" and x.credited_minutes > 0
                   and self._family(x.snapshot.get("kind") or "", {family: 0}) == family)
        return table[family] if used >= table[family] else None

    def _finish_correct(self, a: Attempt, ctx: QuizContext) -> None:
        challenge = a.tier == "challenge"
        base = self._base_minutes(a)
        nominal = base // 2 if a.hints_used > 0 else base
        min_s = a.snapshot.get("min_seconds") or (
            self.cfg.min_seconds_challenge if challenge else self.cfg.min_seconds_regular)
        elapsed = (ctx.now - a.issued_utc).total_seconds()
        if elapsed < min_s:
            outcome, credited = "too_fast", 0.0
            reason = f"（答得太快：用时 {elapsed:.0f} 秒，少于 {min_s} 秒，未计入）"
        elif a.reward_lost:
            outcome, credited = "lost", 0.0
            reason = "（选择题答错过，未计入）"
        elif (nc := self._no_credit(a, ctx.day)) is not None:
            (outcome, reason), credited = nc, 0.0
        else:
            credited = ctx.award(a.id, nominal, f"{a.tier}:{a.template_id}")
            if credited <= 0:
                outcome, reason = "cap_full", "（今日答题奖励已到上限，未计入）"
            elif credited < nominal:
                outcome = "cap"
                reason = f"（已到上限，只计入 {_fmt(credited)}/{nominal} 分钟）"
            elif a.hints_used > 0:
                outcome, reason = "hint", "（用了提示，奖励减半）"
            else:
                outcome, reason = "credited", ""
        self.store.update_attempt(a.id, state="correct", finished_utc=ctx.now,
                                  nominal_minutes=float(nominal),
                                  credited_minutes=float(credited), outcome=outcome)
        n = self._correct_today(a.device, ctx.day)
        total = self.store.quiz_credit_minutes(ctx.day)
        ctx.notify(f"✅ 答对 1 题 +{_fmt(credited)} 分钟（今日 {n} 题，已赚 {_fmt(total)} 分钟）"
                   + reason)
        if challenge:
            ctx.notify("🏆 今日挑战完成")
