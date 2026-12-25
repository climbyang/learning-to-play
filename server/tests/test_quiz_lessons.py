"""Lessons: when a group counts as stuck, the lesson itself, and the follow-up questions."""
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from ltp.config import load_settings
from ltp.quiz import lessons as ls
from ltp.quiz.bank import BankError, QuizBank
from ltp.quiz.lessons import Phase
from ltp.quiz.service import QuizRejected
from quiz_fixtures import DEV
from test_quiz_mistakes import DAY, attempt, finish, past
from test_quiz_passage import answer_parts, make_env, numeric, submit

LESSON = {
    "id": "lesson-g", "title": "测试题型", "covers": ["g"], "subject": "math",
    "text": "A field is 20 metres long and 10 metres wide.",
    "steps": [
        {"prompt": "How far around?", "verify": "2*(20+10)", "answer": "b",
         "options": [{"id": "a", "text": "30 m"}, {"id": "b", "text": "60 m"},
                     {"id": "c", "text": "200 m"}],
         "explanation": "20 + 10 + 20 + 10 = 60."},
        {"prompt": "What changes?", "answer": "a",
         "options": [{"id": "a", "text": "The hat"}, {"id": "b", "text": "The shirt"},
                     {"id": "c", "text": "Nothing"}],
         "explanation": "Only the hat."},
        {"prompt": "How many gaps?", "verify": "60/5", "answer": "a",
         "options": [{"id": "a", "text": "12"}, {"id": "b", "text": "13"},
                     {"id": "c", "text": "11"}],
         "explanation": "60 / 5 = 12."},
    ],
}


def lesson(**changes):
    return ls.parse({**LESSON, **changes})


# -- loading ------------------------------------------------------------------------
def write(tmp_path, *items):
    for i, item in enumerate(items):
        (tmp_path / f"l{i}.json").write_text(json.dumps(item), encoding="utf-8")
    return tmp_path


def test_load_reads_every_lesson(tmp_path):
    other = {**LESSON, "id": "lesson-h", "covers": ["h"]}
    got = ls.load(write(tmp_path, LESSON, other))
    assert [x.id for x in got] == ["lesson-g", "lesson-h"]
    assert got[0].covers == ("g",) and len(got[0].steps) == 3


def _step(n, **changes):
    steps = [dict(s) for s in LESSON["steps"]]
    steps[n].update(changes)
    return {"steps": steps}


@pytest.mark.parametrize("changes, why", [
    ({"title": " "}, "title"),
    ({"text": ""}, "text"),
    ({"covers": []}, "covers"),
    ({"subject": "history"}, "subject"),
    ({"subject": ["math"]}, "subject"),
    ({"steps": []}, "steps"),
    (_step(0, answer="z"), "not an option"),
    (_step(0, answer=["b"]), "not an option"),
    (_step(0, verify="2*(20+11)"), "verify"),
    (_step(0, verify=None), "needs verify"),
    (_step(0, explanation=""), "explanation"),
    (_step(2, options=[{"id": "a", "text": "12"}, {"id": "b", "text": "12 gaps"},
                       {"id": "c", "text": "11"}]), "same number"),
    (_step(2, options=[{"id": "a", "text": "12"}, {"id": "b", "text": "13"},
                       {"id": "c", "text": "13 gaps"}]), "same number"),
])
def test_bad_lessons_are_refused(tmp_path, changes, why):
    with pytest.raises(BankError) as exc:
        ls.load(write(tmp_path, {**LESSON, **changes}))
    assert "lesson-g" in str(exc.value) and why in str(exc.value)


def test_two_lessons_cannot_share_an_id_or_a_group(tmp_path):
    with pytest.raises(BankError, match="duplicate lesson id"):
        ls.load(write(tmp_path, LESSON, {**LESSON, "covers": ["h"]}))
    (tmp_path / "x").mkdir()
    with pytest.raises(BankError, match="already covered"):
        ls.load(write(tmp_path / "x", LESSON, {**LESSON, "id": "lesson-h"}))


def test_a_lesson_id_cannot_be_a_question_id():
    with pytest.raises(BankError, match="g: id must start with lesson-"):
        lesson(id="g")


def test_a_broken_lesson_turns_off_lessons_only(tmp_path):
    from ltp.cli import _load_lessons
    s = load_settings(write_settings(tmp_path, "mode: observe\n"), {})
    s = replace(s, quiz=replace(s.quiz, lessons_dir=write(tmp_path, {**LESSON, "text": ""})))
    lessons, problems = _load_lessons(s)
    assert lessons == () and "lesson-g" in problems[0]


def write_settings(tmp_path, text):
    f = tmp_path / "settings.yaml"
    f.write_text(text, encoding="utf-8")
    return f


def test_lesson_settings(tmp_path):
    q = load_settings(write_settings(tmp_path, "mode: observe\n"), {}).quiz
    assert (q.lesson_minutes, q.lessons_per_day) == (3, 1)
    assert q.lessons_dir.is_absolute() and q.lessons_dir.parts[-2:] == ("quiz", "lessons")
    for key in ("lesson_minutes", "lessons_per_day"):
        f = write_settings(tmp_path, f"mode: observe\nquiz:\n  {key}: 0\n")
        assert getattr(load_settings(f, {}).quiz, key) == 0
        f = write_settings(tmp_path, f"mode: observe\nquiz:\n  {key}: -1\n")
        with pytest.raises(ValueError, match=key):
            load_settings(f, {})


# -- groups -------------------------------------------------------------------------
def test_group_is_the_original_question_of_a_chain_of_variants():
    a, b, c = numeric("a"), replace(numeric("b"), variant_of="a"), replace(
        numeric("c"), variant_of="b")
    bank = QuizBank([a, b, c, replace(numeric("x"), variant_of="gone")], ["a", "b", "c", "x"])
    assert [bank.root(t) for t in ("a", "b", "c", "x", "unknown")] == [
        "a", "a", "a", "gone", "unknown"]


def test_a_loop_of_variants_does_not_hang():
    bank = QuizBank([replace(numeric("a"), variant_of="b"), replace(numeric("b"), variant_of="a")],
                    ["a", "b"])
    assert bank.root("a") == bank.root("b")


# -- when a group is stuck ----------------------------------------------------------
def miss(day, **kw):
    return attempt("g", day * DAY, state="exhausted", outcome="", wrong=3, **kw)


def skip(day):
    return attempt("g", day * DAY, state="skipped", outcome="")


def clean(day):
    return attempt("g", day * DAY)


def slip(day):
    return attempt("g", day * DAY, wrong=1)


def taught(day, state="correct"):
    a = attempt("lesson-g", day * DAY, state=state, outcome="credited")
    return replace(a, snapshot={"kind": "lesson"})


def today(day):
    return date(2026, 11, 18) + timedelta(days=day)


def phase(history, day=99):
    return ls.progress(history, "lesson-g").phase(today(day))


@pytest.mark.parametrize("history, expected", [
    ([miss(0), miss(1)], Phase.IDLE),
    ([miss(0), skip(1), skip(2)], Phase.TEACH),               # three, one of them a real try
    ([skip(0), skip(1), skip(2)], Phase.IDLE),                # skips alone need four
    ([skip(0), skip(1), skip(2), skip(3)], Phase.TEACH),
    ([miss(0), miss(1), clean(2), miss(3)], Phase.IDLE),      # a clean answer starts over
    ([miss(0), miss(1), slip(2), miss(3)], Phase.TEACH),      # a slip neither counts nor clears
    ([miss(0), miss(1), attempt("g", 2 * DAY, outcome="too_fast"),
      attempt("g", 3 * DAY, state="expired", outcome="")], Phase.IDLE),
])
def test_stuck_rule(history, expected):
    assert phase(history) is expected


def test_a_skip_after_a_wrong_try_is_a_real_try():
    tried = replace(skip(0), wrong_count=1)
    assert phase([tried, skip(1), skip(2)]) is Phase.TEACH


def test_opening_a_hint_before_a_skip_is_not_a_real_try():
    peeked = replace(skip(0), hints_used=1)
    assert phase([peeked, skip(1), skip(2)]) is Phase.IDLE


def test_a_half_right_word_answer_is_a_slip_and_a_lost_choice_is_a_miss():
    lost = attempt("g", 0, outcome="lost", wrong=1)
    assert phase([lost, skip(1), skip(2)]) is Phase.TEACH
    half = attempt("g", 0, outcome="half", wrong=1)
    assert phase([half, skip(1), skip(2)]) is Phase.IDLE


STUCK = [miss(0), miss(1), miss(2)]


def test_checks_follow_the_lesson_at_once_then_after_one_and_three_days():
    p = ls.progress([*STUCK, taught(3)], "lesson-g")
    assert p.phase(today(3)) is Phase.CHECK and p.due == today(3)
    p = ls.progress([*STUCK, taught(3), clean(3.1)], "lesson-g")
    assert p.clean == 1 and p.due == today(4)
    p = ls.progress([*STUCK, taught(3), clean(3.1), clean(4)], "lesson-g")
    assert p.clean == 2 and p.due == today(7)
    p = ls.progress([*STUCK, taught(3), clean(3.1), clean(4), clean(7)], "lesson-g")
    assert p.phase(today(7)) is Phase.IDLE and p.learned == today(7)


def test_a_slip_in_a_check_is_asked_again_the_next_day():
    p = ls.progress([*STUCK, taught(3), slip(3.1)], "lesson-g")
    assert p.phase(today(3)) is Phase.CHECK and p.clean == 0 and p.due == today(4)


def test_a_check_answered_too_fast_is_asked_again_the_next_day():
    fast = attempt("g", 3.1 * DAY, outcome="too_fast")
    p = ls.progress([*STUCK, taught(3), fast], "lesson-g")
    assert p.phase(today(3)) is Phase.CHECK and p.clean == 0 and p.due == today(4)


def test_an_answer_before_the_check_is_due_does_not_count():
    p = ls.progress([*STUCK, taught(3), clean(3.1), clean(3.2), slip(3.3), miss(3.4), skip(3.5)],
                    "lesson-g")
    assert p.phase(today(3)) is Phase.CHECK
    assert p.clean == 1 and p.failed == 0 and p.due == today(4)


def test_misses_after_a_failed_check_change_nothing():
    failed = [*STUCK, taught(3), miss(3.1), taught(4), miss(4.1)]
    p = ls.progress(failed, "lesson-g")
    assert ls.progress([*failed, miss(5), skip(6), miss(30)], "lesson-g") == p


def test_a_clean_answer_does_not_cut_the_rest_or_the_second_lesson_short():
    first = [*STUCK, taught(3), miss(3.1), clean(3.2)]
    assert phase(first, 3) is Phase.TEACH
    assert phase([*first, taught(4), miss(4.1), clean(5)], 6) is Phase.REST


def test_skipped_lessons_are_counted_until_one_is_finished():
    skips = [*STUCK, taught(3, "skipped"), taught(4, "skipped")]
    assert ls.progress(skips, "lesson-g").skips == 2
    assert ls.progress([*skips, taught(5)], "lesson-g").skips == 0


def test_a_lesson_counts_as_taught_even_with_wrong_steps_but_not_when_skipped():
    assert phase([*STUCK, taught(3, "exhausted")]) is Phase.CHECK
    assert phase([*STUCK, taught(3, "skipped")]) is Phase.TEACH
    assert phase([*STUCK, taught(3, "expired")]) is Phase.TEACH


def test_first_missed_check_repeats_the_lesson_second_one_rests_the_group():
    first = [*STUCK, taught(3), skip(3.1)]
    assert phase(first, 3) is Phase.TEACH
    second = [*first, taught(4), miss(4.1)]
    p = ls.progress(second, "lesson-g")
    assert p.failed == 2
    assert p.phase(today(4)) is Phase.REST and p.phase(today(17)) is Phase.REST
    assert p.phase(today(18)) is Phase.TEACH
    again = ls.progress([*second, taught(18)], "lesson-g")
    assert again.phase(today(18)) is Phase.CHECK and again.failed == 0


# -- in the quiz --------------------------------------------------------------------
def group(n=6):
    return [replace(numeric("g"), instance_id=f"g-{i}", prompt=f"{i} + 5 - {i} = ?")
            for i in range(n)]


def lesson_env(tmp_path, *more, lessons=None, yaml_text="mode: enforce\n"):
    env = make_env(tmp_path, [*group(), *more], yaml_text)
    env.svc.lessons = tuple(lessons if lessons is not None else [lesson()])
    env.svc.cfg = replace(env.svc.cfg, tokens={DEV: "x"})
    return env


def stick(env, tid="g"):
    for days in (9, 8, 7):
        past(env, tid, days, state="exhausted", wrong=3, outcome="")


def raw(env, v):
    return env.store.get_attempt(v.id)


async def ask(env):
    v = await env.svc.current(DEV, "regular")
    return v, raw(env, v)


async def learn(env, pattern=(True, True, True)):
    v, a = await ask(env)
    assert a.template_id == "lesson-g"
    return await answer_parts(env, v, pattern)


async def test_stuck_child_gets_the_lesson_then_a_paid_question_of_that_kind(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"), numeric("f2"))
    stick(env)
    v, a = await ask(env)
    assert a.template_id == "lesson-g" and v.stage == "parts" and len(v.parts) == 3
    assert "+3 min" in v.passage and "+10 min" in v.passage
    v = await answer_parts(env, v, (True, True, True))
    assert v.state == "correct" and v.outcome == "held" and v.credited_minutes == 0
    assert env.sink.has("学完小课「测试题型」") and env.quiz_credits() == []
    lesson_id = v.id
    v, a = await ask(env)
    assert a.template_id == "g"
    assert (await finish(env, v)).credited_minutes == 10
    paid = env.store.get_attempt(lesson_id)
    assert paid.outcome == "credited" and paid.credited_minutes == 3
    assert sorted(c.minutes for c in env.quiz_credits()) == [3, 10]
    assert env.sink.has("小课「测试题型」+3 分钟")


async def exhaust(env, v):
    for _ in range(env.svc.cfg.numeric_tries):
        env.clock.advance(seconds=200)
        v = await env.svc.submit(DEV, v.id, env.wrong(v), env.rev(v.id))
    return v


async def test_lesson_is_paid_for_a_real_try_at_the_question_even_a_wrong_one(tmp_path):
    env = lesson_env(tmp_path)
    stick(env)
    lesson_id = (await learn(env)).id
    v, _ = await ask(env)
    assert (await exhaust(env, v)).state == "exhausted"
    assert env.store.get_attempt(lesson_id).outcome == "credited"
    assert [c.minutes for c in env.quiz_credits()] == [3]


async def test_skipping_the_question_drops_the_lesson_minutes_for_good(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"))
    stick(env)
    lesson_id = (await learn(env)).id
    v, _ = await ask(env)
    await env.svc.skip(DEV, v.id, env.rev(v.id))
    assert env.store.get_attempt(lesson_id).outcome == "forfeited"
    assert env.sink.has("3 分钟没有发")
    v, _ = await ask(env)
    await finish(env, v)
    assert [c.minutes for c in env.quiz_credits()] == [10]


async def test_lesson_minutes_wait_overnight_and_are_paid_once(tmp_path):
    env = lesson_env(tmp_path)
    stick(env)
    lesson_id = (await learn(env)).id
    await ask(env)
    env.clock.advance(days=1)
    assert env.quiz_credits() == []
    v, a = await ask(env)
    assert a.template_id == "g"
    await finish(env, v)
    assert sorted(c.minutes for c in env.quiz_credits()) == [3, 10]
    env.clock.advance(days=1)
    v, a = await ask(env)
    assert a.template_id == "g"
    await finish(env, v)
    assert [c.minutes for c in env.quiz_credits()] == [10]
    assert env.store.get_attempt(lesson_id).credited_minutes == 3


async def test_not_stuck_means_no_lesson(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"))
    past(env, "g", 9, state="exhausted", wrong=3, outcome="")
    _, a = await ask(env)
    assert a.template_id == "f1"


async def test_one_wrong_step_still_pays_and_two_do_not(tmp_path):
    env = lesson_env(tmp_path)
    stick(env)
    v = await learn(env, (False, True, True))
    assert v.outcome == "held" and v.nominal_minutes == 3
    env2 = lesson_env(tmp_path / "b")
    stick(env2)
    v = await learn(env2, (False, False, True))
    assert v.state == "exhausted" and v.outcome == "parts_wrong" and v.credited_minutes == 0
    _, a = await ask(env2)
    assert a.template_id == "g"


async def test_wrong_steps_never_pause_the_quiz_or_enter_the_mistake_book(tmp_path):
    env = lesson_env(tmp_path)
    stick(env)
    v = await learn(env, (False, False, False))
    assert raw(env, v).wrong_count == 0
    assert "lesson-g" not in env.svc.mistake_book(DEV, env.clock() + timedelta(days=1))


async def test_rushing_through_a_lesson_pays_nothing_but_the_check_still_comes(tmp_path):
    env = lesson_env(tmp_path)
    stick(env)
    v, _ = await ask(env)
    v = await answer_parts(env, v, (True, True, True), total_s=2)
    assert v.outcome == "too_fast" and v.credited_minutes == 0
    _, a = await ask(env)
    assert a.template_id == "g"


async def test_skipped_lesson_uses_a_skip_and_returns_the_next_day(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"), numeric("f2"))
    stick(env)
    v, _ = await ask(env)
    left = v.skips_left
    v = await env.svc.skip(DEV, v.id, env.rev(v.id))
    v, a = await ask(env)
    assert a.template_id in ("f1", "f2") and v.skips_left == left - 1
    await finish(env, v)
    env.clock.advance(days=1)
    _, a = await ask(env)
    assert a.template_id == "lesson-g"


async def test_lesson_can_be_finished_when_no_skips_are_left(tmp_path):
    env = lesson_env(tmp_path)
    env.svc.cfg = replace(env.svc.cfg, skips_per_day=0)
    stick(env)
    v, _ = await ask(env)
    with pytest.raises(QuizRejected, match="skip_limit"):
        await env.svc.skip(DEV, v.id, env.rev(v.id))
    assert (await answer_parts(env, v, (False, False, False))).state == "exhausted"


async def test_one_new_lesson_a_day_and_waiting_groups_stay_out_of_the_mix(tmp_path):
    h = [replace(numeric("h"), instance_id=f"h-{i}") for i in range(3)]
    other = lesson(id="lesson-h", covers=["h"], title="另一种")
    env = lesson_env(tmp_path, *h, *[numeric(f"f{i}") for i in range(6)],
                     lessons=[lesson(), other])
    stick(env)
    stick(env, "h")
    past(env, "h", 6, state="skipped", outcome="")
    v, a = await ask(env)
    assert a.template_id == "lesson-h"  # missed more often
    await answer_parts(env, v, (True, True, True))
    seen = []
    for _ in range(6):
        v, a = await ask(env)
        seen.append(a.template_id)
        await finish(env, v)
    assert seen[0] == "h" and set(seen[1:]) <= {f"f{i}" for i in range(6)}
    env.clock.advance(days=1)
    order = []
    for _ in range(3):
        v, a = await ask(env)
        order.append(a.template_id)
        if a.template_id == "lesson-g":
            await answer_parts(env, v, (True, True, True))
        else:
            await finish(env, v)
    assert order == ["h", "lesson-g", "g"]


def saw(env, **days_by_instance):
    for name, days in days_by_instance.items():
        t = env.clock() - timedelta(days=days)
        inst = name.replace("_", "-")
        env.store.insert_attempt(replace(
            attempt("g", 0, state="exhausted", outcome="", inst=inst), id=inst, day=t.date(),
            issued_utc=t, finished_utc=t))


async def test_checks_use_numbers_the_child_has_not_seen(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"))
    saw(env, g_0=9, g_1=8, g_2=7)
    await learn(env)
    _, a = await ask(env)
    assert a.instance_id in {"g-3", "g-4", "g-5"}
    assert a.snapshot["prompt"] not in {i.prompt for i in group(3)}


async def test_a_check_with_a_recently_shown_answer_is_unpaid_practice(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"))
    saw(env, g_0=7, g_1=9, g_2=6, g_3=5, g_4=4, g_5=3)
    v, _ = await ask(env)
    assert "+3 min" in v.passage and "+10 min" not in v.passage
    await learn(env)
    v, a = await ask(env)
    assert a.instance_id == "g-1"  # seen longest ago
    assert (await finish(env, v)).credited_minutes == 0


async def test_a_check_seen_long_ago_pays_again(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"))
    saw(env, g_0=40, g_1=9, g_2=8, g_3=7, g_4=6, g_5=5)
    await learn(env)
    v, a = await ask(env)
    assert a.instance_id == "g-0" and (await finish(env, v)).credited_minutes == 10


async def test_check_answered_too_fast_does_not_block_other_questions(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"))
    stick(env)
    await learn(env)
    v, _ = await ask(env)
    assert (await finish(env, v, seconds=5)).outcome == "too_fast"
    _, a = await ask(env)
    assert a.template_id == "f1"


async def test_skipping_lessons_is_no_way_out(tmp_path):
    h = [replace(numeric("h"), instance_id=f"h-{i}") for i in range(3)]
    env = lesson_env(tmp_path, *h, lessons=[lesson(), lesson(id="lesson-h", covers=["h"],
                                                             title="另一种")])
    stick(env)
    stick(env, "h")
    past(env, "g", 6, state="skipped", outcome="")
    v, a = await ask(env)
    assert a.template_id == "lesson-g"
    await env.svc.skip(DEV, v.id, env.rev(v.id))
    day = env.clock().astimezone(env.settings.timezone).date()
    assert "测试题型：等着学（小课跳过 1 次）" in env.svc.daily_digest(day)
    v, a = await ask(env)
    assert a.template_id == "g"  # its questions are back, the other group still waits
    await env.svc.skip(DEV, v.id, env.rev(v.id))
    env.clock.advance(days=1)
    v, a = await ask(env)
    assert a.template_id == "lesson-h"


async def test_a_skipped_lesson_does_not_return_the_same_day(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"),
                     yaml_text="mode: enforce\nquiz:\n  lessons_per_day: 3\n")
    stick(env)
    v, _ = await ask(env)
    await env.svc.skip(DEV, v.id, env.rev(v.id))
    _, a = await ask(env)
    assert a.template_id != "lesson-g"


async def test_a_failed_retry_goes_before_a_new_lesson(tmp_path):
    h = [replace(numeric("h"), instance_id=f"h-{i}") for i in range(3)]
    env = lesson_env(tmp_path, *h, lessons=[lesson(), lesson(id="lesson-h", covers=["h"],
                                                             title="另一种")])
    stick(env)
    await learn(env)
    v, _ = await ask(env)
    await env.svc.skip(DEV, v.id, env.rev(v.id))
    for days in (9, 8, 7, 6, 5):
        past(env, "h", days, state="exhausted", wrong=3, outcome="")
    day = env.clock().astimezone(env.settings.timezone).date()
    assert "测试题型：复考没过，等着再学" in env.svc.daily_digest(day)
    env.clock.advance(days=1)
    _, a = await ask(env)
    assert a.template_id == "lesson-g"


async def test_a_resting_group_stays_out_until_the_rest_ends(tmp_path):
    env = lesson_env(tmp_path, *[numeric(f"f{i}") for i in range(3)])
    stick(env)
    for i in range(3):
        past(env, f"f{i}", 1)
    for wait in (0, 1):
        env.clock.advance(days=wait)
        await learn(env)
        v, _ = await ask(env)
        await env.svc.skip(DEV, v.id, env.rev(v.id))
    day = env.clock().astimezone(env.settings.timezone).date()
    until = f"测试题型：还是不会，停到 {day + timedelta(days=14):%m-%d}"
    assert until in env.svc.daily_digest(day) and until in env.svc.stats_text()
    env.clock.advance(days=13)
    for _ in range(4):
        v, a = await ask(env)
        assert a.template_id.startswith("f")
        await finish(env, v)
    env.clock.advance(days=1)
    _, a = await ask(env)
    assert a.template_id == "lesson-g"


async def test_parents_hear_once_even_if_a_resting_question_is_asked(tmp_path):
    env = lesson_env(tmp_path)  # nothing but the group itself is left
    stick(env)
    for wait in (0, 1):
        env.clock.advance(days=wait)
        await learn(env)
        v, _ = await ask(env)
        await env.svc.skip(DEV, v.id, env.rev(v.id))
    env.clock.advance(days=1)
    v, a = await ask(env)
    assert a.template_id == "g"
    await env.svc.skip(DEV, v.id, env.rev(v.id))
    assert sum("孩子还是不会" in x for x in env.sink.msgs) == 1


async def test_a_digest_sent_late_shows_that_day_only(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"))
    stick(env)
    await learn(env)
    day = env.clock().astimezone(env.settings.timezone).date()
    for wait in (0, 1):
        env.clock.advance(days=wait)
        v, _ = await ask(env)
        await finish(env, v)
    assert "复考对 1/3" in env.svc.daily_digest(day)
    assert "复考对 2/3" in env.svc.daily_digest(day + timedelta(days=1))


async def test_parents_are_told_why_a_lesson_earned_nothing(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"))
    stick(env)
    v, _ = await ask(env)
    v = await answer_parts(env, v, (True, True, True), total_s=1)
    assert v.outcome == "too_fast" and env.sink.has("答得太快")


async def test_a_lesson_left_open_overnight_comes_back(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"))
    stick(env)
    first, _ = await ask(env)
    env.clock.advance(days=1)
    v, a = await ask(env)
    assert a.template_id == "lesson-g" and v.id != first.id
    assert raw(env, first).state == "expired"


async def test_lessons_are_not_counted_as_questions(tmp_path):
    env = lesson_env(tmp_path, *[numeric(f"f{i}") for i in range(4)])
    past(env, "f0", 9, state="skipped", outcome="")
    stick(env)
    await learn(env)
    assert (await env.svc.status(DEV)).quiz_today == 0
    v, _ = await ask(env)
    await finish(env, v)
    assert env.sink.has("今日 1 题")
    assert "答对 1 题" in env.svc.daily_digest(
        env.clock().astimezone(env.settings.timezone).date())
    _, a = await ask(env)  # the 2nd question of the day, so not a review yet
    assert a.template_id in {"f1", "f2", "f3"}


async def test_lesson_promises_what_the_question_really_pays(tmp_path):
    env = lesson_env(tmp_path, yaml_text="mode: enforce\nquiz:\n"
                                         "  kind_minutes: {multi_step: 4}\n")
    stick(env)
    v, _ = await ask(env)
    assert "Then solve one like it: +4 min." in v.passage


async def test_lesson_promises_the_least_its_questions_pay(tmp_path):
    h = [replace(numeric("h"), instance_id=f"h-{i}", kind="other") for i in range(40)]
    env = lesson_env(tmp_path, *h, lessons=[lesson(covers=["g", "h"])],
                     yaml_text="mode: enforce\nquiz:\n  kind_minutes: {multi_step: 4}\n")
    stick(env)
    v, _ = await ask(env)
    assert "Then solve one like it: +4 min." in v.passage


async def test_lesson_promises_nothing_once_the_kind_limit_is_reached(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"), yaml_text="mode: enforce\nquiz:\n"
                                                        "  kind_daily_limit: {multi_step: 1}\n")
    stick(env)
    lessons, env.svc.lessons = env.svc.lessons, ()
    v, a = await ask(env)
    assert a.template_id == "f1" and (await finish(env, v)).credited_minutes == 10
    env.svc.lessons = lessons
    v, _ = await ask(env)
    assert v.passage.startswith("Learn this trick") and "Then solve one like it." in v.passage


async def test_a_lesson_without_a_reward(tmp_path):
    env = lesson_env(tmp_path, yaml_text="mode: enforce\nquiz:\n  lesson_minutes: 0\n")
    stick(env)
    v, _ = await ask(env)
    assert v.passage.startswith("Learn this trick.\n")
    v = await answer_parts(env, v, (True, True, True))
    assert v.outcome == "practice" and v.credited_minutes == 0


async def test_variants_count_towards_the_group(tmp_path):
    v1 = replace(numeric("v1"), variant_of="g")
    env = lesson_env(tmp_path, v1, replace(numeric("v2"), variant_of="v1"), numeric("f1"))
    for tid, days in (("g", 9), ("v1", 8), ("v2", 7)):
        past(env, tid, days, state="exhausted", wrong=3, outcome="")
    _, a = await ask(env)
    assert a.template_id == "lesson-g"


async def test_learned_after_three_clean_checks(tmp_path):
    env = lesson_env(tmp_path, *[numeric(f"f{i}") for i in range(4)])
    stick(env)
    await learn(env)
    for wait in (0, 1, 3):
        env.clock.advance(days=wait)
        v, a = await ask(env)
        assert a.template_id == "g"
        await finish(env, v)
    assert env.sink.has("学会了「测试题型」")
    past(env, "g", 0)  # a further clean answer the same day is not news
    for i in range(4):
        env.svc.disable_template(f"f{i}")
    v, a = await ask(env)
    assert a.template_id == "g"
    await finish(env, v)
    assert len([m for m in env.sink.msgs if "学会了" in m]) == 1
    day = env.clock().astimezone(env.settings.timezone).date()
    assert "测试题型：已学会" in env.svc.daily_digest(day)
    assert "测试题型：已学会" in env.svc.stats_text()


async def test_parents_hear_once_when_two_checks_are_missed(tmp_path):
    env = lesson_env(tmp_path, *[numeric(f"f{i}") for i in range(4)])
    stick(env)
    await learn(env)
    v, _ = await ask(env)
    await env.svc.skip(DEV, v.id, env.rev(v.id))
    assert not env.sink.has("还是不会")
    env.clock.advance(days=1)
    await learn(env)
    v, a = await ask(env)
    assert a.template_id == "g"
    for _ in range(3):
        env.clock.advance(seconds=61)
        await env.svc.submit(DEV, v.id, env.wrong(v), env.rev(v.id))
    alerts = [m for m in env.sink.msgs if "还是不会" in m]
    assert len(alerts) == 1 and "测试题型" in alerts[0]
    for _ in range(4):
        v, a = await ask(env)
        assert a.template_id.startswith("f")
        await finish(env, v)
    assert len([m for m in env.sink.msgs if "还是不会" in m]) == 1


async def test_lesson_running_when_the_group_leaves_the_bank_does_not_block(tmp_path):
    env = lesson_env(tmp_path, numeric("f1"))
    stick(env)
    await learn(env)
    env.svc.disable_template("g")
    _, a = await ask(env)
    assert a.template_id == "f1"


async def test_a_waiting_group_is_asked_when_nothing_else_is_left(tmp_path):
    env = lesson_env(tmp_path)
    stick(env)
    v, _ = await ask(env)
    await env.svc.skip(DEV, v.id, env.rev(v.id))
    _, a = await ask(env)
    assert a.template_id == "g"


async def test_lessons_can_be_switched_off(tmp_path):
    env = lesson_env(tmp_path, yaml_text="mode: enforce\nquiz:\n  lessons_per_day: 0\n")
    stick(env)
    _, a = await ask(env)
    assert a.template_id == "g"


async def test_a_lesson_can_be_pulled_like_a_question(tmp_path):
    env = lesson_env(tmp_path)
    stick(env)
    assert env.svc.disable_template("lesson-g")
    _, a = await ask(env)
    assert a.template_id == "g"


async def test_lesson_reward_respects_the_daily_cap(tmp_path):
    env = lesson_env(tmp_path, yaml_text="mode: enforce\nquota:\n  free_minutes: 20\n"
                                         "  daily_cap_minutes: 22\n")
    stick(env)
    lesson_id = (await learn(env)).id
    v, _ = await ask(env)
    assert (await exhaust(env, v)).state == "exhausted"
    paid = env.store.get_attempt(lesson_id)
    assert paid.outcome == "cap" and paid.credited_minutes == 2
    full = lesson_env(tmp_path / "b", yaml_text="mode: enforce\nquota:\n  free_minutes: 20\n"
                                                "  daily_cap_minutes: 20\n")
    stick(full)
    lesson_id = (await learn(full)).id
    v, a = await ask(full)
    assert a.template_id == "g"
    await finish(full, v)
    paid = full.store.get_attempt(lesson_id)
    assert paid.outcome == "cap_full" and paid.credited_minutes == 0


async def test_digest_shows_progress_and_stuck_groups_without_a_lesson(tmp_path):
    env = lesson_env(tmp_path, numeric("u"), numeric("f1"))
    stick(env)
    stick(env, "u")
    day = env.clock().astimezone(env.settings.timezone).date()
    text = env.svc.daily_digest(day)
    assert "测试题型：等着学" in text and "跳过 0" not in text
    assert "还没有小课" in text and "u（" in text
    await learn(env)
    v, _ = await ask(env)
    await finish(env, v)
    text = env.svc.daily_digest(day)
    assert "测试题型：学完了，复考对 1/3" in text


async def test_covered_questions_are_not_also_reported_as_hard(tmp_path):
    env = lesson_env(tmp_path)
    past(env, "g", 9, state="skipped", outcome="")
    past(env, "g", 8, state="skipped", outcome="")
    past(env, "g", 0, state="skipped", outcome="")
    day = env.clock().astimezone(env.settings.timezone).date()
    assert "反复出错" not in env.svc.daily_digest(day)


# -- shipped content ----------------------------------------------------------------
SHIPPED = Path(__file__).resolve().parents[1] / "quiz"


def test_shipped_lessons_load_and_cover_real_questions():
    bank = QuizBank.load(SHIPPED / "bank", SHIPPED / "reviews")
    numeric_groups = {i.template_id for i in bank.instances("regular")
                      if i.answer_type in ("integer", "decimal") and i.variant_of is None}
    got = ls.load(SHIPPED / "lessons")
    assert len(got) >= 4
    for item in got:
        assert set(item.covers) <= numeric_groups, item.id
        assert 3 <= len(item.steps) <= 5, item.id
        assert len(item.text.split()) <= 90 and item.text.count("\n") <= 12, item.id


def test_shipped_options_are_long_enough_to_stack_on_the_tv():
    # Short ones share a line, but the remote moves between options with up and down only.
    for item in ls.load(SHIPPED / "lessons"):
        for step in item.steps:
            shortest = sorted(len(o["text"]) for o in step["options"])[:2]
            assert sum(shortest) >= 40, (item.id, step["prompt"])


async def test_submitting_a_stale_step_changes_nothing(tmp_path):
    env = lesson_env(tmp_path)
    stick(env)
    v, a = await ask(env)
    v = await submit(env, v, a.answer["parts"][0], step=2)
    assert v.step == 0
