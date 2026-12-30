# How it works

## Why the server does the policing

An ordinary webOS app gets suspended once it leaves the foreground, and its background services are time-limited. So an app on the TV can't watch the TV and block things all day. Instead, a daemon on a home server holds a WebSocket connection to the TV. Over it, the daemon gets pushes of power and foreground-app changes, sends toasts, closes apps, launches the quiz app and switches the TV off. The TV quiz app is only a display and a remote-control input. All state lives on the server.

## Components

| Component | File | Role |
|---|---|---|
| TV adapter | `server/src/ltp/tv/lg_webos.py` | SSAP over `wss://<tv>:3001` (bscpylgtv): state subscriptions, toast, close app, launch app, power off, remote key presses. Wake-on-LAN lives in `tv/wol.py`. A fake TV for tests lives in `tv/fake.py`. |
| Policy | `server/src/ltp/policy.py` | Pure functions that turn usage, allowance, curfew and lock state into a decision. Every rule change starts here, together with its tests. |
| App rules | `server/src/ltp/rules.py` | Per app: whether it counts toward the allowance, and when it may be used (always, only once time is up, or never during limits). |
| Monitor | `server/src/ltp/monitor.py` | Session accounting, enforcement, parent commands, daily summary. It decides while holding a lock and acts on the TV after releasing it, because TV actions come back as state pushes. |
| Store | `server/src/ltp/store.py` | SQLite holding sessions, credits (allowance ledger), events, key/value state and quiz attempts. The schema migrates forward on start-up. |
| Telegram | `server/src/ltp/notify.py` | Sends messages and long-polls for parent commands, answering only allowlisted chat ids. |
| Quiz | `server/src/ltp/quiz/` | Bank loader and validator (`bank.py`), the attempt state machine, grading and rewards (`service.py`, `passage.py`), and the LAN HTTP API (`http.py`). |
| Developer Mode keeper | `server/src/ltp/devmode.py` | Renews the TV's Developer Mode session every day and checks that the apps are still installed. |
| TV quiz app | `tv-app/quiz/` | A TypeScript single-page app for the TV's Chrome 79 engine. It handles remote-control focus and retries with backoff when the server is unreachable. |

## Time accounting and enforcement

- A session counts while the TV is on and an app that counts toward the allowance is in front. The home screen, launcher, settings, screensaver and quiz app don't count.
- Today's allowance is the free minutes, plus minutes earned from quizzes (both limited by the daily cap), plus parent grants (which aren't). Days roll over at local midnight in the configured time zone.
- Warnings appear as toasts a set number of minutes before time runs out (5 and 1 by default).
- When time is up, enforce mode closes the foreground app and, if the quiz is available, opens the quiz app. Reopening an app 3 times within 10 minutes switches the TV off. With `enforcement.curfew_power_off: true`, any open during curfew switches the TV off straight away. Parent messages for a run of back-to-back violations are merged: the first close and the first power-off are reported, the rest are counted and sent as one summary once 10 quiet minutes have passed.
- During curfew or a parent lock, nothing may be used, including the quiz.
- Observe mode runs every rule and records and reports what it would do, but never acts on the TV.
- If the TV drops off the network while a session is running and isn't back within a minute (`notify.tv_lost_delay_seconds`), the parents are alerted.

## The quiz

The server owns every attempt. The TV app never sees an answer, and explanations arrive only once an attempt is finished.

- **One open attempt per tier.** Each device holds at most one open regular question and one open challenge question. Leaving the app, losing the network or reinstalling it brings back the same attempt with its timer and mistakes intact, so restarting never swaps the question. Unfinished attempts expire at local midnight.
- **Picking questions.** Questions the child has never been asked always come first. When there are none left, questions last asked more than 30 days ago come back, and after that whatever was asked longest ago. The same kind is avoided twice in a row where possible. The challenge is one question per day and follows the same order; among equals it is picked from a secret seed and the date, so nobody can work out future challenges in advance.
- **Retired questions.** A question the child clearly knows is retired: two clean answers at least 30 days apart if it was never missed, or mastered in the mistake book if it was. Retired questions only come back when nothing fresher is left, and then as practice without a reward. Nothing is deleted: the state is worked out from the attempt history, and a new mistake makes the question active again.
- **Answers.** Integers are compared by value. Decimals are compared exactly, so `1.5` equals `1.50`. Multiple choice uses fixed option ids, and the order is shuffled per attempt.
- **Mistakes.** A numeric question gets 3 tries, with a 60-second wait after each wrong one. Multiple choice forfeits the reward after one wrong answer. Ten wrong answers in a day pause the quiz for 15 minutes.
- **Hints.** Hints come in order. Using any hint halves the reward, rounded down.
- **Too fast.** A correct answer submitted sooner than the minimum thinking time (20 s regular, 180 s challenge) is recorded but earns nothing, and the parents are told.
- **Mistake book.** A regular question answered wrongly, with a hint, skipped or run out of tries enters the mistake book (`server/src/ltp/quiz/mistakes.py`, derived from attempt history). It comes back 1 day later, then 3, then 7; three clean answers in a row mark it mastered, and any new slip restarts the schedule. Every third regular question of the day is a due review. A review with different numbers earns the normal reward; a template with only one version is practice and earns nothing, because its answer was already shown. The daily summary lists open, due and mastered entries and today's new mistakes, and names a question on the day it reaches its third mistake.
- **Lessons.** When the child keeps missing one group of questions, the quiz teaches it (`server/src/ltp/quiz/lessons.py`, derived from attempt history). See [Lessons](#lessons) below.
- **Skips.** The child can skip up to 3 regular questions a day, and only once a question has been open for `quiz.skip_wait_s` seconds (20 by default), so that it gets read first; until then the Skip button on the TV counts down. The challenge can't be skipped.
- **Rewards.** By default 10 minutes for a regular question and 25 for the challenge. `quiz.kind_minutes` sets a different reward for a family of regular kinds; vocabulary word sets (`vocab_*`) earn 3 minutes by default, and only when both steps are right. `quiz.kind_daily_limit` caps how many questions of a family are rewarded per day (3 word sets by default); later ones still count as practice. Rewards are capped by what is left under the daily cap. Notifications and stats always show the minutes actually credited.

### Reading sets with vocabulary

An English reading set is a single attempt: a passage, a few comprehension questions, then one or two vocabulary cards.

- Each question is answered once, in order.
- Each vocabulary card shows the word, its meaning and the sentence from the passage, followed by a check question. A wrong check sends the child back to re-read the card before trying again, with a short cooldown.
- The set is settled only after the last card. One wrong part halves the reward. A hint halves it again. Two or more wrong parts earn nothing.
- The minimum time for a whole set is 60 s regular and 300 s challenge.
- A skipped or expired set shows every answer and won't come back for at least 30 days.

### Lessons

Answers and explanations are shown after every question, but a child who wants more TV time clicks straight past them. A lesson makes the child work through the idea instead.

- **Group.** An original question plus every variant generated from it.
- **Stuck.** Since the last clean answer, 3 misses with at least one real try, or 4 misses that were all skips without an answer. A right answer after a wrong try or a hint neither counts nor resets. Answers that were too fast and expired questions don't count.
- **The lesson.** A few multiple-choice steps on a worked example, each explained as soon as it is answered. It earns `quiz.lesson_minutes` (3 by default) with at most one wrong step and at least 20 seconds spent. The minutes are not added when the lesson ends: they are added when the child answers the question that follows it, right or wrong, even on a later day. If the child skips that question, the lesson's minutes are lost. Wrong steps don't count towards the wrong-answer pause or the mistake book. Skipping it uses one of the day's skips and gains nothing: the questions of that group go back into the normal mix, and the lesson returns on a later day, after any other lesson that is waiting, unless the child solves one of the questions cleanly in the meantime. There are at most `quiz.lessons_per_day` a day (1 by default, 0 turns lessons off), skipped ones included.
- **Follow-ups.** A question from the same group with new numbers comes right after the lesson, then after 1 day and after 3 more days, for the normal reward. If every version was already shown within the last 30 days, it is practice and earns nothing. Three clean answers mean the child has learned it. After a wrong try, a hint or an answer that was too fast, the same step is asked again the next day. Answers given before a follow-up is due don't count either way.
- **Still stuck.** A missed follow-up repeats the lesson. After the second miss the parents are told, and the group rests for 14 days before the lesson starts over.
- While a group waits for its lesson or its next follow-up, its questions stay out of the normal mix.

The daily summary and `/quiz stats` show where the child stands with each lesson, and name stuck groups that have no lesson yet. `/quiz bad <lesson-id>` turns a single lesson off.

### HTTP API

The API listens on the LAN only and checks every request three ways:

1. The source IP must be on the allowlist (only the TV by default), so a token copied to another device is useless.
2. There must be a bearer token for the device. It's compared in constant time and never logged.
3. There must be an API version header. An app/server mismatch tells the child to ask a parent to update the app.

Requests are also rate-limited per device, separately for reads and writes. Every write carries the attempt's revision number, and a stale write gets the current state back instead of being applied. Submissions are idempotent. Rejected requests are recorded as events with the source IP and the reason, never the token.

## Parent commands (Telegram)

| Command | Effect |
|---|---|
| `/status` | Today's usage, with buttons (+10, +30, lock/unlock, power, refresh) |
| `/add <minutes>` | Grant 1–180 minutes; grants ignore the daily cap |
| `/lock`, `/unlock` | Lock or unlock the TV immediately |
| `/on`, `/off` | Wake-on-LAN power-on (needs `LG_TV_MAC`; takes about a minute), or power-off |
| `/mode observe` or `/mode enforce` | Switch the mode |
| `/adult [minutes]`, `/kid` | Adult mode: nothing counts and nothing is enforced. It ends by itself when the TV turns off or after the given minutes (240 by default, at most 480), so the next power-on is always back in kid mode. `/kid` ends it at once |
| `/quiz` | Today's quiz details |
| `/quiz check` | A random live question with its answer, for spot-checking |
| `/quiz stats` | How many questions were never asked, asked or retired, and which ones keep going wrong |
| `/quiz stats <id>` | How often one question was asked, answered cleanly or missed |
| `/quiz bad <id>` | Pull a question or a lesson |
| `/quiz generate` | Write new questions with an LLM: variants of open mistakes and top-ups for subjects running low. One run at a time, at most `quiz.generate_max` questions |
| `/quiz pending` | Show generated questions waiting for approval, with their answers and one-tap publish/drop buttons per batch |
| `/quiz publish <batch>`, `/quiz drop <batch>` | Put a pending batch live, or discard it |

## Data

SQLite lives at `server/data/ltp.db` (configurable with `db_path`). It's ignored by git. To archive it, rename it with a timestamp instead of deleting it.
