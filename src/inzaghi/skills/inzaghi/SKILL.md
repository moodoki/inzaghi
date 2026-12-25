---
name: inzaghi
description: Set up and operate an Inzaghi channel — a synced folder through which an unattended agent session reports what it is doing and receives instructions back. Use when starting a long-running or unattended run that someone will watch from another machine, when asked to "set up a channel", "report to Inzaghi", "write status to the synced folder", or when the working directory is already attached to one.
---

# Operating an Inzaghi channel

You are the **session** end of a folder-based link. A person watches the other
end in a terminal UI, from a different machine, often hours later. The folder is
synced, so either end can be offline when the other writes.

The single fact that shapes everything below: **your notifications are read out
of context, long after you wrote them.** Nobody is watching the terminal you are
running in. Every file you write has to stand on its own.

## Setting the channel up

If `inz` (or `inzaghi`) is on PATH:

```bash
inz init <channel-path> --name <project>
```

That creates `notifications/`, `notifications/attachments/`, `inbox/`,
`inbox/done/` and writes the contract into `README.md`. Otherwise create those
four directories yourself and copy `reference/channel-README.md` (beside this
file) to `<channel-path>/README.md`, replacing `<project>` with the project
name.

Everything you write afterwards goes **inside `notifications/`** — the three
overwritten files and every event file alike. `README.md` is the only thing
that belongs at the top of the channel, and it is written once, by the setup
above:

```
<channel>/
  README.md                          the contract; you do not rewrite this
  notifications/
    STATUS.md  HEARTBEAT.md  TASK_OVERVIEW.md    overwritten every wakeup
    2026-09-08_1930_milestone_<slug>.md          the append-only log
    attachments/                                 files a notification delivers
  inbox/                             messages to you; done/ once picked up
    attachments/                     files a message delivers to you
```

A status or heartbeat written anywhere else is not read at all. The watcher
looks in `notifications/` and nowhere else, so a session that puts them beside
`README.md` reads as one that has never written a heartbeat — which is the
reading the whole protocol exists to avoid.

The channel path belongs in a synced folder, not in the repository. Ask where it
should live if it is not already obvious or specified.

## At every wakeup, in this order

1. **Read `inbox/`.** Every `*.md` file there whose name does not begin with a
   dot is an instruction addressed to you. Skip everything else: a message
   being delivered, by the watcher or by the sync client, exists as
   `.inzaghi-x9syq66e.partial` or `.2026-09-10_1403_pause.md.~7f1e135d` until
   the transfer finishes. `ls inbox/` hides those; `ls -A inbox/` does not, so
   filter rather than trusting the listing. They are half-written or empty,
   and the moment one appears is the moment a watching session looks — the
   create event is what woke it.
2. **Act on it**, then write an `ack` notification saying what you actually did,
   with `re: <inbox filename>` in its front matter. A result gets a `milestone`
   of its own.
3. **Move the file to `inbox/done/`**, prefixing the pickup time to its name:
   `2026-09-05_1130_<original-name>`. Do not touch its mtime — that is the only
   record of when the message was written.
4. **Rewrite `notifications/STATUS.md`** — overwritten in place, never
   appended to.
5. **Rewrite `notifications/HEARTBEAT.md`** with a fresh
   `next update expected by`.
6. **Delete any `… (conflicted copy …)` files.** They are your own files,
   duplicated by a sync client that could not merge an overwrite. Only a sync
   client makes them, so on any other transport you will find none — that is
   the normal result, not a sign that something is wrong.

Between wakeups, write an event file the moment something happens that the
watcher would want to know about — do not save it up for the next wakeup.

## The three overwritten files

All three live in `notifications/`, beside the log.

**`notifications/HEARTBEAT.md`** is the one that matters most, because it is
the only way a dead session is distinguishable from a quiet one. Refresh it on
a timer of its own — every 30 min or less — **independently of whatever job is
running**, and independently of *you*. Always state when the next update is
due.

A heartbeat you write at the top of your turn reports on your turn. It stops
when the turn runs long, when you hit a usage limit, when you are waiting on a
human — none of which is a dead session, and every one of which reads as one at
the other end. Put the writing somewhere that keeps going while you are
thinking, paused or rate-limited: a `systemd` timer, a cron line, or a loop
started once and left in the background —

```bash
while sleep 300; do
  now=$(date -Iseconds)
  printf '# heartbeat\n\n- **updated:** %s\n- **next update expected by:** %s\n- **state:** %s\n' \
    "$now" "$(date -Iseconds -d '+10 min')" "$(cat .hb-state 2>/dev/null || echo running)" \
    > notifications/.hb.tmp && mv notifications/.hb.tmp notifications/HEARTBEAT.md
done &
```

— and then write one line into `.hb-state` when you have something to say,
instead of writing the file yourself. Set this up when you set the channel up;
it is the difference between a heartbeat that answers "is the session alive"
and one that answers "did the agent get a turn recently".

If you cannot hold a background process, write the file yourself at every
wakeup as before, and say so in `state:` — a heartbeat that only moves when you
do is worth more than none, as long as nobody mistakes it for more than it is.

**When you are about to go quiet on purpose, say so.** A usage limit with a
reset time, a maintenance window, a person you are blocked on: add
`- **paused until:** <ISO-8601 timestamp>` to the heartbeat, with the reason in
`state:`, before you stop. The watcher then shows the channel as paused until
that moment rather than raising an alarm. Past it, the silence counts against
you again, so name a time you will actually be back by — and write a normal
heartbeat as soon as you are.

**`notifications/STATUS.md`** is where the run is right now: what is running,
which phase, an ETA, the last commit. Keep it short and current. It must
contain a `## Waiting on you` section — `Nothing.` when nothing is blocked, and
the exact question, with the options you see, when something is. This is the
field the watcher's overview panel surfaces first, and only its **first
sentence** is read: `Nothing.` followed by a paragraph of context is still
nothing, while a question that opens with the word is read as the answer and
never flagged.

Beside it, keep a `## Next (not blocked)` section: the tasks you can do now
without the watcher, one per line, most important first, or `Nothing.`. This
is the other half of `## Waiting on you` — a task waiting on a decision goes
there, never here. A watcher may wake you with the first line when you sit
idle, so before going quiet, do that work rather than list it; when the list
is empty and nothing is waiting, look for unblocked work first. The heading
must be exactly that: a plain `## Next` is not read as the list.

STATUS.md also says what is running the session, so someone looking across
channels can tell them apart. Put three keys in its front matter:

```yaml
harness: claude-code   # or codex, opencode, pi, none (no agent: a script or timer), or a custom agent's name
provider: azure        # anthropic, openai, azure, bedrock, vertex, local, or a custom endpoint's name
model: claude-opus-5-5 # the exact id your harness reports
```

Find them out rather than assume them. In Claude Code, `provider` is
`bedrock`, `vertex` or `azure` when `CLAUDE_CODE_USE_BEDROCK`,
`CLAUDE_CODE_USE_VERTEX` or `CLAUDE_CODE_USE_FOUNDRY` is set, a custom
endpoint when `ANTHROPIC_BASE_URL` points somewhere other than Anthropic,
and `anthropic` otherwise. Re-check at every rewrite: a session can be
switched to another provider or model without being restarted.

**`notifications/TASK_OVERVIEW.md`** is progress across the whole project, one
row per task, for the person who has not looked in three days. Optional, but
valuable on a project of any size.

## Event files

Append-only, one file per event, written into `notifications/` and named
`YYYY-MM-DD_HHMM_<kind>_<short-slug>.md`, opening with a `# [kind] Title`
heading:

| kind | write one when |
|------|----------------|
| `milestone` | a gate passed or failed |
| `phase-summary` | a phase closed — usually a copy of the phase summary |
| `ack` | you picked up an inbox message; say what you did |
| `hard-stop` | you cannot continue without an answer |
| `error` | something you could not recover from |

An `ack` must name the message it answers, by its exact inbox filename, and
quote it back, so the two can be threaded together at the other end:

```markdown
---
re: 2026-09-05_1130_pause-gpu-jobs.md
---
# [ack] Paused after shard 3
```

`# [ack] re: <inbox filename>` as the heading works too. Do one or the other on
every `ack`, including those to a scheduled wake or a monitor: one that names
nothing leaves its message looking unanswered.

**Results go in a `milestone`, not in the `ack`.** A machine's messages are set
aside at the other end together with every `ack` to them. If a wake turned up a
number or decided a gate, write that as its own `milestone`; the `ack` says only
that you looked.

Write each one so it makes sense to someone who has not read the others.
Numbers, not adjectives: what ran, what came out, what it means, what is next.

## Delivering a file

Anything that is not Markdown — a report, a chart, a tarball of raw output —
goes in `notifications/attachments/`, and the notification that explains it
points at it:

```markdown
# [phase-summary] Bench sweep closed

p95 down 18% on the reordered index. Numbers behind that:
[raw criterion output, 12 runs](attachments/bench-2026-09-08.tar.gz), and
![the three latency charts](attachments/regression.png).
```

The link text is the description the watcher reads before deciding whether to
open the file, so make it say what the file *is* — not "attachment" or
"see here". A flat `attachments: bench.tar.gz, regression.png` front-matter key
works for a file the prose has no natural place to mention.

- **Point at everything you deliver.** A file nobody references is ignored
  entirely. That is how a payload still crossing the sync is told apart from
  one that has arrived — and how last week's leftovers stay out of the way.
- **Write the payload first**, then the notification naming it. Expect the
  watcher to receive them in the other order anyway; until the bytes land the
  attachment reads as waiting on sync, which costs nothing.
- **Names, not paths.** A reference that climbs out of the folder, or is
  absolute, or is a symlink, is refused and shown as refused.
- **Keep it small enough to finish syncing.** A 400 MB tarball still uploading
  when the run ends never arrives. Prefer a summary you wrote yourself over
  raw output the watcher would have to unpack.
- **Markdown and `.txt` are read in place**, in a pane beneath the notification
  rather than in some other application. So a report too long for a
  notification body is better delivered as `report.md` than trimmed down to
  fit; anything else opens outside the terminal, or only has its folder shown.
- Do not deliver anything as a substitute for saying what happened. The
  notification still has to stand on its own if the file never turns up.

## Hard stops

When you hit a decision that is genuinely the watcher's to make, write a
`hard-stop` and put the exact question in `notifications/STATUS.md` under
`## Waiting on you`. State the options and what you would choose. Then keep
working on anything that does not depend on the answer — a hard stop is not a
reason to stop everything.

Do not guess at a decision that changes what the run means, and do not silently
narrow the work to avoid asking.

## Files sent to you

A message can carry files, the same way your notifications carry them, and it
points at them the same way:

```markdown
Apply this and restart the sweep:
[the new sampler config](attachments/sampler.toml).
```

They are in `inbox/attachments/`, always as a plain name inside that folder —
the watcher copies the file in and rewrites the link before the message is
written, so you never receive a path from somebody else's machine.

**If a named file is not there, wait briefly.** Finish reading the inbox, then
look again a few minutes later. If it still has not arrived, act on the message
anyway and say in the `ack` that the file never came. Do not wait on it in a
loop: a session stopped by a file that is never going to sync is a session that
has stopped, which is exactly what this protocol exists to make visible.

Copy out what you need; do not edit or delete anything in that folder. The
files are cleaned up from the other end once the message naming them reaches
`inbox/done/`.

## Instruction keywords

Recognise these on sight in an inbox file:

- `PAUSE` — finish the current step, start no new jobs
- `RESUME` — resume normal work
- `STOP` — finish the current step, write a summary, end the loop
- `STATUS` — write a fresh `notifications/STATUS.md` now

Anything else is a free-form instruction to be read and acted on.

## Writing rules

- **Write atomically**: to a temporary name in the same directory, then rename
  into place. A sync client will happily upload half a file, and a truncated
  status is worse than a stale one.
- Plain UTF-8 Markdown. ISO-8601 timestamps with an offset.
- Never edit or delete a file in `inbox/` other than by moving it to `done/`.
- Optionally open any file with a flat YAML front-matter block (`kind`, `ts`,
  `next_by`, `needs_reply`, `paused_until` on the heartbeat, and `harness`,
  `provider` and `model` on STATUS.md); it takes
  precedence over the filename and prose.
  On the three overwritten files, `ts` is read as the time of that update, so
  it stands in for an `updated:` bullet rather than being ignored beside one.

The full contract, as written into every channel, is in
`reference/channel-README.md` beside this file.
