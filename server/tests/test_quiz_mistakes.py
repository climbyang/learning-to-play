"""Mistake book: spaced re-asking of templates the child got wrong."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from ltp.quiz import mistakes as mk
from ltp.store import Attempt
from quiz_fixtures import DEV
from test_quiz_passage import make_env, numeric

T0 = datetime(2026, 11, 18, 0, 0, tzinfo=timezone.utc)


def attempt(tid, minutes, state="correct", wrong=0, hints=0, outcome="credited", inst=None):
    t = T0 + timedelta(minutes=minutes)
    return Attempt(id=f"{tid}-{minutes}", device=DEV, tier="regular", template_id=tid,
                   instance_id=inst or f"{tid}-1", content_hash="h", snapshot={"kind": "k"},
                   answer="1", option_order=None, day=t.date(), issued_utc=t, state=state,
                   wrong_count=wrong, hints_used=hints, finished_utc=t, outcome=outcome)


def test_schedule_and_mastery():
    day = 24 * 60
    hist = [attempt("a", 0, state="skipped", outcome="skipped")]
    e = mk.book(hist)["a"]
    assert e.streak == 0 and e.due_utc == T0 + timedelta(days=1)
    hist.append(attempt("a", day))
    assert mk.book(hist)["a"].due_utc == T0 + timedelta(days=4)
    hist.append(attempt("a", 4 * day))
    assert mk.book(hist)["a"].due_utc == T0 + timedelta(days=11)
    hist.append(attempt("a", 11 * day))
    assert mk.book(hist)["a"].mastered and mk.due(mk.book(hist), T0 + timedelta(days=99)) == []
    hist.append(attempt("a", 12 * day, wrong=1, outcome="credited"))  # a slip restarts it
    assert mk.book(hist)["a"].streak == 0


def test_clean_answers_alone_never_enter_the_book():
    assert mk.book([attempt("b", 0), attempt("b", 5, hints=0)]) == {}
    assert "c" in mk.book([attempt("c", 0, hints=1, outcome="hint")])
    assert mk.due(mk.book([attempt("d", 0, state="exhausted", outcome="")]),
                  T0 + timedelta(hours=23)) == []


async def _third_question_after_a_mistake(env, mistake_tid, inst_id):
    """Day 1: record a skipped attempt of `mistake_tid`; day 2: answer two regular
    questions; return the third."""
    v = await env.svc.current(DEV, "regular")
    env.store.update_attempt(v.id, state="skipped", outcome="skipped", finished_utc=env.clock(),
                             template_id=mistake_tid, instance_id=inst_id)
    env.clock.advance(days=1, hours=1)
    for _ in range(2):
        v = await env.svc.current(DEV, "regular")
        env.clock.advance(seconds=30)
        await env.svc.submit(DEV, v.id, env.answer(v), env.rev(v.id))
    v = await env.svc.current(DEV, "regular")
    return v, env.store.get_attempt(v.id)


async def test_due_mistake_comes_back_with_other_numbers_and_full_reward(tmp_path):
    m = numeric("m1")
    pool = [m, replace(m, instance_id="m1-2"), numeric("f1"), numeric("f2"), numeric("f3")]
    env = make_env(tmp_path, pool)
    v, a = await _third_question_after_a_mistake(env, "m1", "m1-1")
    assert a.template_id == "m1" and a.instance_id == "m1-2"
    assert a.snapshot["review"] == "fresh"
    env.clock.advance(seconds=30)
    r = await env.svc.submit(DEV, v.id, env.answer(v), env.rev(v.id))
    assert r.outcome == "credited" and r.credited_minutes == 10


async def test_single_version_mistake_comes_back_as_practice(tmp_path):
    env = make_env(tmp_path, [numeric(t) for t in ("s1", "f1", "f2", "f3")])
    v, a = await _third_question_after_a_mistake(env, "s1", "s1-1")
    assert a.template_id == "s1" and a.snapshot["review"] == "practice"
    env.clock.advance(seconds=30)
    r = await env.svc.submit(DEV, v.id, env.answer(v), env.rev(v.id))
    assert r.outcome == "practice" and r.credited_minutes == 0
    assert env.sink.has("错题复习")


async def test_digest_reports_the_mistake_book(tmp_path):
    env = make_env(tmp_path, [numeric(t) for t in ("s1", "f1")])
    env.svc.cfg = replace(env.svc.cfg, tokens={DEV: "x"})
    v = await env.svc.current(DEV, "regular")
    await env.svc.skip(DEV, v.id, env.rev(v.id))
    day = env.clock().astimezone(env.settings.timezone).date()
    text = env.svc.daily_digest(day)
    assert "错题本：待复习 1 题" in text and "今天新错：" in text


# -- tallies, retirement and picking order ----------------------------------------
DAY = 24 * 60


def test_tally_counts_clean_answers_and_mistakes():
    t = mk.tally([attempt("a", 0, state="skipped"), attempt("a", DAY, wrong=1),
                  attempt("a", 2 * DAY), attempt("a", 3 * DAY, state="expired", outcome="")])["a"]
    assert (t.asked, t.clean, t.mistakes) == (4, 1, 2)
    assert t.last_utc == T0 + timedelta(days=3) and not t.retired


def test_never_missed_question_retires_after_two_clean_answers_30_days_apart():
    first = attempt("a", 0)
    assert not mk.tally([first])["a"].retired
    assert not mk.tally([first, attempt("a", 29 * DAY)])["a"].retired
    assert mk.tally([first, attempt("a", 30 * DAY)])["a"].retired


def test_expired_attempt_does_not_stretch_the_retirement_gap():
    hist = [attempt("a", 0), attempt("a", DAY), attempt("a", 40 * DAY, state="expired", outcome="")]
    assert not mk.tally(hist)["a"].retired


def test_missed_question_retires_only_when_mastered():
    hist = [attempt("a", 0, state="skipped"), attempt("a", DAY), attempt("a", 40 * DAY)]
    assert not mk.tally(hist)["a"].retired
    hist.append(attempt("a", 47 * DAY))
    assert mk.tally(hist)["a"].retired
    hist.append(attempt("a", 48 * DAY, hints=1))
    assert not mk.tally(hist)["a"].retired


def past(env, tid, days_ago, tier="regular", **kw):
    """Store a finished attempt of `tid` from `days_ago` days before now."""
    t = env.clock() - timedelta(days=days_ago)
    a = replace(attempt(tid, 0, **kw), id=f"{tid}-{tier}-{days_ago}", tier=tier, day=t.date(),
                issued_utc=t, finished_utc=t)
    env.store.insert_attempt(a)


async def finish(env, v, seconds=200):
    env.clock.advance(seconds=seconds)
    return await env.svc.submit(DEV, v.id, env.answer(v), env.rev(v.id))


async def test_never_asked_question_comes_before_an_old_one(tmp_path):
    env = make_env(tmp_path, [numeric(t) for t in ("o1", "o2", "o3", "o4", "new")])
    for t in ("o1", "o2", "o3", "o4"):
        past(env, t, 40)
    v = await env.svc.current(DEV, "regular")
    assert env.store.get_attempt(v.id).template_id == "new"


async def test_old_question_comes_before_a_retired_one_and_still_pays(tmp_path):
    env = make_env(tmp_path, [numeric(t) for t in ("r1", "r2", "r3", "old")])
    for t in ("r1", "r2", "r3"):
        past(env, t, 90)
        past(env, t, 50)
    past(env, "old", 40)
    v = await env.svc.current(DEV, "regular")
    assert env.store.get_attempt(v.id).template_id == "old"
    assert (await finish(env, v)).credited_minutes == 10


async def test_question_is_rested_after_exactly_30_days(tmp_path):
    env = make_env(tmp_path, [numeric("r1"), numeric("old")])
    past(env, "r1", 90)
    past(env, "r1", 50)
    past(env, "old", 30)
    v = await env.svc.current(DEV, "regular")
    assert env.store.get_attempt(v.id).template_id == "old"


async def test_retired_question_is_practice_only(tmp_path):
    env = make_env(tmp_path, [numeric("r1")])
    past(env, "r1", 90)
    past(env, "r1", 50)
    v = await env.svc.current(DEV, "regular")
    r = await finish(env, v)
    assert r.outcome == "practice" and r.credited_minutes == 0
    assert env.sink.has("已退役")


async def test_one_recent_question_is_not_asked_over_and_over(tmp_path):
    # Retired questions take their turn, or the last few active ones would pay repeatedly.
    env = make_env(tmp_path, [numeric(t) for t in ("r1", "recent")])
    past(env, "r1", 90)
    past(env, "r1", 50)
    past(env, "recent", 1)
    v = await env.svc.current(DEV, "regular")
    assert env.store.get_attempt(v.id).template_id == "r1"


async def test_challenges_do_not_repeat_until_all_were_asked(tmp_path):
    env = make_env(tmp_path, [replace(numeric(f"c{i}"), tier="challenge") for i in range(6)])
    asked = []
    for _ in range(6):
        v = await env.svc.current(DEV, "challenge")
        asked.append(env.store.get_attempt(v.id).template_id)
        await finish(env, v)
        env.clock.advance(days=1)
    assert sorted(asked) == [f"c{i}" for i in range(6)]


async def test_retired_challenge_is_practice_only(tmp_path):
    env = make_env(tmp_path, [replace(numeric("c1"), tier="challenge")])
    past(env, "c1", 90, tier="challenge")
    past(env, "c1", 50, tier="challenge")
    r = await finish(env, await env.svc.current(DEV, "challenge"))
    assert r.outcome == "practice" and r.credited_minutes == 0


async def test_digest_names_a_question_on_the_day_of_its_third_mistake(tmp_path):
    env = make_env(tmp_path, [numeric("h1"), numeric("h2")])
    env.svc.cfg = replace(env.svc.cfg, tokens={DEV: "x"})
    for days in (9, 5, 0):
        past(env, "h1", days, state="skipped")
    past(env, "h2", 0, state="skipped")
    day = env.clock().astimezone(env.settings.timezone).date()
    text = env.svc.daily_digest(day)
    assert "反复出错：h1（3 次）" in text
    env.clock.advance(days=1)
    assert "反复出错" not in env.svc.daily_digest(day + timedelta(days=1))


async def test_stats_command_summarises_the_bank_and_one_question(tmp_path):
    env = make_env(tmp_path, [numeric(t) for t in ("new", "old", "r1", "h1")])
    env.svc.cfg = replace(env.svc.cfg, tokens={DEV: "x"})
    past(env, "old", 40)
    past(env, "r1", 90)
    past(env, "r1", 50)
    for days in (9, 5, 2):
        past(env, "h1", days, state="skipped")
    text = env.svc.stats_text()
    assert "普通题 4 道：没出过 1，出过 2，已退役 1" in text
    assert "h1（3 次）" in text
    one = env.svc.stats_text("r1")
    assert "出过 2 次" in one and "干净答对 2 次" in one and "已退役" in one
    assert "找不到" in env.svc.stats_text("nope")
