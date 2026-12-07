# Handoff at the session limit, and the time budget for tests — specification

Status: **built 2026-12-01 (KST)** on branch `session-rotation`. Written by
CLA. The decisions marked *operator* are the operator's; the rest is CLA's
design as built. What is not verified is in §7.

It extends `docs/work-queues-and-workers.md` (§3.3 the flow of a queue, §9
configuration).

---

## 1. Decisions of the operator

Operator, 2026-12-01:

| id | decision |
|---|---|
| H-D1 | When a session has run for 2 hours, the milestone runner has it hand off and starts a new session. |
| H-D2 | A build or a test that went in within 5 minutes before that end is waited for. |
| H-D3 | The time budget for tests is 25 minutes per stage and 80 minutes for the whole milestone (it was 20 minutes and about 1 hour). |

Operator, 2026-12-02:

| id | decision |
|---|---|
| H-D4 | A whole-milestone job no longer keeps one session for the milestone: each stage runs in its own session, and at a stage's land the session hands off to a new one. |
| H-D5 | The 2-hour handoff counts per stage, not per milestone. |

How H-D4 and H-D5 are built (`runner/executor.py`):

- The whole-milestone prompt tells the session it does one step: the first
  stage the Stage log does not record as landed, or the close when every stage
  has landed; after its `STAGE <id> landed` line it ends the turn.
- The runner takes `STAGE <id> landed` on a line of its own (markdown marks
  allowed; not when quoted inside a sentence) as the stage's end. It does not
  auto-continue that session; it sends the stage notice (`STAGE_PROMPT`: do
  not begin the next stage, let what is running finish, write the handoff),
  and starts the next session with the handoff, `handoff_reason = stage`.
  The queue item goes on with the next run, as at the time limit (§4).
- The close is a step of its own: the session after the last stage does it.
  A session that writes `MILESTONE <id> closed` in the same turn as its stage
  is not handed off: the work has ended.
- H-D5: the 2-hour clock starts with each session, and a session now holds
  one stage, so the limit is per stage. A stage that runs past it is handed
  to a new session for the same stage, as before. `RUNNER_MAX_SESSIONS`
  counts the sessions of one stage: it starts again at 0 at each stage.
- A job of one stage (`sid` not `ALL`) is unchanged: it ends at its stage.

Operator, 2026-12-02: **H-D6** — the runner sends each session a heartbeat
every 4 minutes that checks where the work stands, so the prompt cache is kept.

Operator, 2026-12-02 (later): **H-D7** — the heartbeat is also the progress
update; not every answer is shown on the web, only those with something
important on the implementation and development side.

How H-D6 and H-D7 are built (`RUNNER_HEARTBEAT_S`, 240; `0` = off):

- Every session gets `HEARTBEAT_*_PROMPT` 4 minutes after its last turn ended
  (idle) or after the last heartbeat or the turn's start (a turn running).
  Not during a handoff, while an approval is waited for, or after the end
  marker.
- The answer is one line: `PROGRESS [tag] <what, with its figure or commit>`
  when the engine work moved since the last heartbeat (tags: implemented,
  improved, measured, benchmark, experiment, poc, error, hypothesis,
  verified, refuted, discarded), else `NO CHANGE`.
- A `PROGRESS` line is recorded once as a milestone note, source runner (the
  milestone page's History). The heartbeat prompt and a `NO CHANGE` answer are
  marked `heartbeat` and the run page does not show them.
- Idle: during that turn every tool call is denied, its text is not read for
  markers, and the run's state and outcome stay the wait they were; a prompt
  that arrives meanwhile goes in after the answer.
- Mid-turn: the CLI gives the heartbeat to the model after the tool call in
  flight, and the work goes on after the answer. One unanswered heartbeat at a
  time: a tool call longer than 4 minutes does not pile them up. A tool call
  longer than 5 minutes (a build, the suite) still lets the cache expire;
  no prompt reaches the model before it ends.

CLA's readings, recorded as readings:

- **H-D2 is built wider than its words.** Whatever tool call is in flight at
  the 2-hour mark ends before the session hears of the handoff, whenever it
  started — the last 5 minutes included, and a command of any kind, not only
  one the runner would recognise as a build or a test. A build, a test or a
  measurement left running in the background is waited for by the session
  too. Basis: a test that started 10 minutes before the mark loses more when
  cut than one that started 3 minutes before it; and the runner cannot tell a
  build or a measurement from another command by its text reliably. Nothing
  the words ask to be waited for is cut. The wait has an end
  (`RUNNER_SESSION_WAIT_S`, 90 minutes): CLA's addition.
- **H-D3's budget is the one of ckdbs `CLAUDE.md`**, "A measurement has a
  time budget" (operator, 2026-10-13: 20 minutes per stage, around 1 hour per
  milestone) — the only per-stage and per-milestone time budget there is. The
  suite has no budget of its own and gets none here.

## 2. What happens at the limit

A session's age is counted from the start of its run (a resumed run counts
from its resume). `RUNNER_SESSION_MAX_S` (7200) after that:

```
 mark ──▶ due ──(a turn is running: the notice is sent)──▶ asked ──▶ written ─▶ next run
                                                             │
                                                             └─ no handoff RUNNER_SESSION_WAIT_S (5400)
                                                                after the mark: what still runs is cut, and
                                                                the next run asks the old session by resume
```

1. **The notice.** The runner sends the live session one prompt, without
   interrupting it. Claude Code delivers a prompt that arrives during a turn
   after the tool call in flight has returned and before the next one starts
   (measured, §8), so the build, the test or whatever else is running ends
   first, and no command is cut.
2. **What the notice says.** The session starts no new step and no new
   build, test or measurement and changes nothing more — with one exception:
   a build, a test run or a measurement it started and that is still running,
   a background command included, is let finish and its result recorded where
   it would have been. The runner names what it counts as running (the tool
   calls in flight and the session's background tasks, which the CLI
   reports). Then the session writes the handoff — where the work stands,
   what is uncommitted and where, results, decisions, the operator's
   instructions that still hold, the next steps — and closes it with the line
   `HANDOFF COMPLETE`.
3. **Waiting in the background.** A session that ends its turn to wait (the
   CLI wakes it when a background command ends) writes `HANDOFF WAITING:
   <what>`. A turn that ends without the closing line is not taken as the
   handoff while a background task of the session is running, nor in the 20 s
   after a turn ended or the task list changed. The session's process — and
   with it its background commands — is closed only after the handoff.
4. **The next run.** The session is closed, its run ends `stopped` with the
   outcome `session limit 2 h: handed off to run <id>`, and a new run of the
   same job starts: a new session, the fixed prompt, the operator's note, and
   the handoff inside `<handoff>` — the same way a requeued job starts.
   Model, billing, auto gate and scope are the old run's.

What is not cut, and what is:

| at the mark | what the runner does |
|---|---|
| a build, a test or any other command is running in the foreground | sends the notice; it reaches the session when that command has ended |
| a build, a test or a measurement runs as a background command | the session waits for it before the handoff; its process is not closed meanwhile |
| the session is between turns, waiting for the operator (auto gate off) | nothing. It is handed off when its next turn would start: the operator's prompt is not answered by the old session but goes, word for word, to the next one, with the handoff |
| the session waits for an approval | nothing until the approval is answered |
| the turn ended by itself (auto gate on) | the notice is sent in place of the automatic "continue" |
| the work has its end marker | no handoff: the run ends as it would |
| something is still running `RUNNER_SESSION_WAIT_S` after the mark (and at least 10 minutes after the notice) | the turn is interrupted and the session closed: this is the one case a command is cut. It hangs, or the limit would mean nothing |

## 3. When the handoff fails

| failure | what happens |
|---|---|
| the session's last turn has text but no closing line | that text (200 characters or more) is the handoff |
| the session writes nothing, or not in time | the session is closed; the next run resumes the old session once, read only, and asks for the handoff (at most 15 turns; no cost limit, as for every session); a background command of the old session has ended with it |
| that fails too | the next session is told to rebuild the state from the order's Stage log, the branch's commits, the worktree and the msync history |
| the next run cannot start (the worktree, the billing key) | the old run ends `failed` with the reason; its queue item fails and its milestone is flagged for the operator, as for any run that could not start (the queue pauses only for a blocking item) |

While the handoff is being written the work's markers are not read from the
session's text: a handoff says "STAGE ZZ-S1 landed" as an account, not as an
event.

## 4. The queue

The item stays `running` through a handoff and moves to the next run
(`QueueLoop._watch` follows `run.successor`; the worker wakes its flow when a
handoff is made). The other queue is not touched. A handoff is not a failure
and counts for nothing in a queue's pause.

A worker that restarts in the instant between the next run's start and the
item's update resumes the old session instead of the new one: that session
has its handoff in it and is told to continue. Not handled further.

## 5. Bounds

- **Sessions in a row on one stage: `RUNNER_MAX_SESSIONS` (8)** (per job before H-D4). The eighth
  session is not handed off; it ends at the other limits (turns, the wall
  clock of 4 h). Basis: without it a job that never reaches its end marker
  would take a new session every 2 hours for ever. CLA's addition, not asked for by the operator; `0` removes
  it. The count is kept in the worker's memory and starts again after a
  worker restart.
- The limits per session (`RUNNER_MAX_TURNS`, `RUNNER_MAX_WALL_S`) are
  unchanged and are per session, so per run. A session's cost ends nothing
  since 2026-12-02 (operator): past `RUNNER_COST_WARN_USD` the run's events
  carry a warning (`docs/work-queues-and-workers.md` §9).

## 6. The time budget for tests

Every prompt the runner starts or resumes a session with carries one line:
the time budget for tests and measurements is `RUNNER_STAGE_TEST_MIN` (25)
minutes per stage and `RUNNER_MILESTONE_TEST_MIN` (80) minutes per milestone,
by the operator's word of 2026-12-01, in place of the two figures of ckdbs
`CLAUDE.md`'s rule; the rest of that rule stands (building is counted, what
does not fit is cut and the results file says so, a quiet gate's hold is
outside the budget). Either value `0` leaves the line out, and `CLAUDE.md`'s
figures hold.

The rule itself is in ckdbs `CLAUDE.md`, which every session reads. Its
figures are changed there too (§7 says where that stands): a session not
started by the runner reads only that file.

## 7. Configuration

Worker (`deploy/systemd/milestone-runner-worker@.service`):

| variable | default | meaning |
|---|---|---|
| `RUNNER_SESSION_MAX_S` | 7200 | a session older than this is handed off; `0` = never |
| `RUNNER_SESSION_WAIT_S` | 5400 | how long after the mark what is running is waited for, and the handoff turn's time |
| `RUNNER_MAX_SESSIONS` | 8 | sessions in a row on one job; `0` = no cap |
| `RUNNER_STAGE_TEST_MIN` | 25 | the test budget per stage, minutes |
| `RUNNER_MILESTONE_TEST_MIN` | 80 | the test budget per milestone, minutes |

A session that is running when the worker is deployed is resumed by a run
that has the new limits; its age counts from that resume.

## 8. Verified, not verified

Verified on 2026-12-01 (KST), on the main server:

| what | how | result |
|---|---|---|
| a prompt sent while a turn runs is delivered between two tool calls, and cuts nothing | `claude` 2.1.333, claude-agent-sdk 0.2.189: six 9 s commands in one turn, a prompt sent during the second | the second command ended (`step 2`), the prompt was answered, commands 3-6 were not run; one turn, no interrupt |
| the CLI reports a session's background tasks, and wakes the session when one ends | the same, one background command | `background_tasks_changed` carries the list; a turn starts by itself when the command ends |
| §2-§5 | `pytest tests/test_handoff.py`: the real executor and queue flow, a scripted session | 14 passed; the whole suite 173 passed, 11 skipped (no store) |
| a handoff with a build in flight, end to end | the real executor, real Claude Code sessions, a scratch repository, the limit set to 40 s | the notice was sent at 41 s with `bash build.sh` running; the build ended at 62 s uncut; the handoff was written at 80 s; the next session did not build again |
| a handoff with a measurement in the background | the same run, its second session | the notice at 40 s of that session, a 100 s background measurement and a foreground wait running; both ended uncut 67 s later; the handoff recorded the result; the third session ran neither again and closed the milestone |
| that run as a whole | | 3 sessions, 2 handoffs, 0 interrupts, both stages committed, `MILESTONE ZZ closed`; $0.85 |

An earlier design interrupted the turn at the mark and then asked for the
handoff. It was dropped after its real-session run: the session took the
interrupt for the operator's, and a background task's notice started a turn
before the handoff prompt was read.

The last 7 finished runs of the live queue took 17 to 82 minutes each
(store, 2026-12-01): the 2-hour limit is not reached by a milestone of the
usual size.

Not verified:

- a handoff at the real 2-hour mark of a real ckdbs milestone (the handoff's
  content after 2 hours of work, the cost of its turn);
- a real ckdbs build or suite in flight at the mark;
- the handoff on the other server's worker (the code path is the worker's
  own; nothing in it crosses to main but the usual writes).

Found on the way, not changed: under auto gate, a session that ends its turn
to wait for a background command gets the automatic "continue" at once, and
again after each answer - 5 times in 25 s in the scratch run, each a turn.
The live runs show 0 to 4 automatic continues per run, so real sessions
rarely end a turn that way. Recommendation in the report of 2026-12-01.
