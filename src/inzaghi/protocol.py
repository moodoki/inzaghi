"""The channel contract, and scaffolding a folder that follows it.

The README this writes is the interface between Inzaghi and a session: the session
is pointed at the folder and told to obey the file, so the text here is a
specification, not documentation of one.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .channel import Channel, is_channel

#: Bumped when the text below changes in a way a session should re-read.
#: Every change so far has been an addition, so a channel still carrying an
#: older README is not broken by one -- ``inz init --force`` is what rewrites it.
PROTOCOL_VERSION = 6

CHANNEL_README = """\
# {name} — unattended-run channel

This folder is the link between the session running the **{name}** project and
whoever is watching it from elsewhere. It is synced, so either end can be
offline when the other writes. Protocol v{version} (Inzaghi).

Everything is plain UTF-8 Markdown. Timestamps are ISO-8601 with an offset.
Write every file atomically — to a temporary name in the same directory, then
rename into place — so the sync client never uploads half a file.

## notifications/ (session → watcher)

Everything the session writes lives in this folder — the three files below and
every event file. `README.md`, at the top of the channel, is the only exception,
and it is written once. A status or heartbeat put anywhere else is not read at
all: the watcher looks here and nowhere else.

Three files are **overwritten** at every wakeup:

* `STATUS.md` — what is running, where it is, ETA, last commit. Include a
  `## Waiting on you` section; put `Nothing.` there when nothing is blocked, and
  the exact question when something is. Only the first sentence of that section
  is read, so `Nothing.` followed by context is still nothing — and a question
  must not open with the word, or it is read as the answer.

  Keep a `## Next (not blocked)` section beside it: the tasks you can do now
  without anyone, one per line, most important first, or `Nothing.`. Anything
  that waits on a decision belongs under `## Waiting on you` instead. A
  watcher reads the first line to wake an idle session with the work it
  already chose, so keep the order honest. The heading is exact: a plain
  `## Next` is not read as this list.

  Say what is on this end of the channel, in three keys, as front matter or
  as `- **key:** value` bullets:

  * `harness:` what runs the session — `claude-code`, `codex`, `opencode`,
    `pi`, `none` for a channel written by a script or a timer with no agent
    behind it, or the name of a custom agent.
  * `provider:` where the model is served from — `anthropic`, `openai`,
    `azure`, `bedrock`, `vertex`, `local` for a model running on this
    network, or the name of a custom endpoint. Say it even when it is the
    harness's default: the same harness reads very differently on a hosted
    frontier model and on a local one.
  * `model:` the exact model id, as the harness reports it.

  Leave out `provider:` and `model:` only when `harness:` is `none`. Check
  them at every rewrite rather than copying them forward: a session can be
  switched to another provider or model without being restarted.
* `HEARTBEAT.md` — liveness, independent of any job, so a dead session is
  visible. Key lines, as bullets:
  `- **updated:** <now>`, `- **next update expected by:** <now + interval>`,
  `- **state:** <one line>`, and, when the session has stopped on purpose,
  `- **paused until:** <when it expects to be back>`.

  Write it from something that is not the agent. A heartbeat the agent writes
  at the top of its turn reports on the agent's turn: it stops when the turn
  runs long, when a usage limit is reached, when the model is waiting on a
  human — none of which is a dead session, and all of which read as one. A
  timer, a cron line or a shell loop bound to the harness process keeps
  writing through all of it:

  ```bash
  while sleep 300; do
    now=$(date -Iseconds)
    printf '# heartbeat\n\n- **updated:** %s\n- **next update expected by:** %s\n- **state:** %s\n' \
      "$now" "$(date -Iseconds -d '+10 min')" "$(cat .state 2>/dev/null || echo running)" \
      > notifications/.hb.tmp && mv notifications/.hb.tmp notifications/HEARTBEAT.md
  done &
  ```

  The agent then only supplies `state:` — a line in a file the loop reads —
  when it has something to say. This is a recommendation, not a requirement: a
  channel whose agent writes its own heartbeat is a valid channel. It is just
  one whose heartbeat answers a narrower question than the watcher is asking.

  **`paused until:`** is how a session that is about to go quiet says so: a
  usage limit with a reset time, a maintenance window, a human it is blocked
  on. The watcher shows a paused channel as paused until that moment and does
  not raise an alarm; after it, the silence is late like any other. Put the
  reason in `state:`.
* `TASK_OVERVIEW.md` — progress across the whole project, one row per task.

Everything else is an **append-only log**, one file per event, named
`YYYY-MM-DD_HHMM_<kind>_<slug>.md`, where `<kind>` is one of:

| kind | when |
|------|------|
| `milestone` | a gate passed or failed |
| `phase-summary` | a phase closed; usually a copy of the phase summary |
| `ack` | receipt of an inbox message, and what was done about it |
| `hard-stop` | work stopped and cannot continue without an answer |
| `error` | something the session could not recover from |

Start each with a `# [kind] Title` heading.

An `ack` must name the message it answers, by its exact inbox filename, and
quote it. Put the name in front matter, which leaves the heading free to say
what you did:

```
---
re: 2026-09-05_1130_pause-gpu-jobs.md
---
# [ack] Paused after shard 3
```

`# [ack] re: <inbox filename>` as the heading is read the same way. One of the
two has to be there on every `ack`, to a scheduled wake or a monitor's message
as much as to a person's: an `ack` that names nothing cannot be threaded, so the
message still looks unanswered, and the watcher never guesses from the timing.

**An `ack` is not where a result goes.** The watcher sets aside messages that a
machine sent, together with every `ack` to them, so a finding reported only in
the `ack` to a wake is one nobody sees. When a wake turns up a result — a
number, a finished job that decides something, a gate passed or failed — write
it as a `milestone` of its own, and let the `ack` say only that you looked.

## notifications/attachments/ (session → watcher)

Anything that does not belong in the body of a notification — a PDF, a tarball,
a chart, a note too long to read inline — goes here, and the notification that
explains it points at it:

```
Numbers behind this: [raw criterion output, 12 runs](attachments/bench.tar.gz)
and ![the three charts](attachments/regression.png).
```

The link text is the description the watcher sees, so make it say what the file
is. A flat `attachments: bench.tar.gz, regression.png` front-matter key works
too, for a file the prose has no natural place to mention; names there are
comma-separated, so one containing a comma has to be linked from the prose
instead.

Rules, all of them consequences of the folder being synced and read later:

* **Reference every file you deliver.** A file nobody points at is ignored
  completely — not shown, not counted. That is deliberate: it is how a payload
  still crossing the sync is told apart from one that has arrived, and how a
  leftover from three runs ago stays out of the way.
* **Write the payload before the notification that names it**, and expect the
  watcher to receive them in the other order anyway. Until the bytes land, the
  attachment shows as waiting on sync. Nothing is lost by being early.
* **Name files, not paths.** `attachments/report.pdf`, or `report.pdf` in the
  header. A reference that climbs out of the folder, or is absolute, or is a
  symlink, is refused and shown as refused.
* **Keep them small enough to sync.** A payload the client is still uploading
  when the run ends never arrives.

What the watcher's reader can render, it renders: a delivered `.md` or `.txt`
opens in a pane beneath the notification, without leaving the terminal. So a
long report is fine as a file — it does not have to be squeezed into the prose.
Everything else is handed to the desktop, where a known viewable type (`.pdf`,
images, `.csv`, `.log`) opens in a viewer and the rest — archives included —
only ever gets its folder opened. Nothing from a channel is ever executed.

## inbox/ (watcher → session)

One instruction per file, named descriptively; the content is read as
instructions. Read new files at every wakeup, act, write an `ack` notification,
then move the file to `inbox/done/`, prefixing the pickup time
(`YYYY-MM-DD_HHMM_`) onto its name. Leave the file's mtime alone — it is the
only record of when the message was written.

**Read only `*.md` files whose names do not begin with a dot.** Everything
else in this folder is a delivery in progress: a watcher staging a message, or
a sync client fetching one, leaves entries like `.inzaghi-x9syq66e.partial` or
`.2026-09-10_1403_pause.md.~7f1e135d` for as long as the transfer takes. They
are half-written or empty by definition, and the instant one appears is the
instant a session watching the folder looks — the create event is what wakes
it. The same rule reads `notifications/` from the other end, and it is the
mirror of writing atomically: a temporary is not a message until it has been
renamed.

Keywords recognised on sight: `PAUSE` (finish the current step, start no new
jobs), `RESUME`, `STOP` (finish the current step, write a summary, end the
loop), `STATUS` (write a fresh `STATUS.md` now). Anything else is free-form.

## inbox/attachments/ (watcher → session)

A message can carry files — a log excerpt too long to paste, a config to
apply, a screenshot of what went wrong. They live here, and the message that
needs them points at them exactly the way a notification points at its own:

```
Apply this and restart the sweep: [the new sampler config](attachments/sampler.toml).
```

The watcher copies the file into the folder and rewrites the link before the
message is written, so what reaches you is always a name inside
`attachments/`, never a path on somebody else's machine.

* **A file nobody points at is not a delivery.** Same rule as the outbound
  folder, for the same reason: it is how a payload still crossing the sync is
  told apart from one that has arrived.
* **The payload is written before the message**, and you will still sometimes
  see them in the other order — that is what a synced folder does. So if a
  message names a file that is not there, **wait briefly**: finish reading the
  inbox, look again a few minutes later, and if it still has not come, act on
  the message anyway and say in the `ack` that the file never arrived. Do not
  wait on it in a loop. A session stopped by a file that is never going to
  sync is a session that has stopped, which is the failure this whole protocol
  exists to make visible.
* **Leave the files alone.** Copy what you need out of the folder; do not edit
  or delete what is in it. They are retired from this end when the message
  that named them reaches `done/`.
* Names are refused on the same terms as the outbound folder: no path that
  climbs out, nothing absolute, no symlinks.

## Optional front matter

Any file may open with a flat YAML block, which takes precedence over what the
filename and prose imply:

```
---
kind: hard-stop
ts: 2026-09-05T06:27:46+08:00
next_by: 2026-09-05T06:57:46+08:00
needs_reply: true
---
```

On an `ack`, `re:` is the filename of the inbox message it answers.
On `HEARTBEAT.md`, `paused_until:` is read the same way as the
`- **paused until:**` bullet above, and means the same thing.
`writer:` names what wrote it — `agent`, or the timer, script or monitor
that did — and the watcher shows it beside the time, so a monitor's word
that the session is alive is not taken for the session's own.
On `STATUS.md`, `harness:`, `provider:` and `model:` are read the same way as
their bullets.

It is entirely optional; a channel that never emits it works the same. On the
three overwritten files, `ts` is read as the time of that update — the same
fact as an `updated:` bullet in the prose, since those files are rewritten
whole every time.

## Housekeeping

How this folder reaches the other end is not part of the contract. A
filesystem the watcher can read directly, a sync client (Dropbox, iCloud,
Syncthing), rsync over ssh on a timer — all satisfy it, and nothing above
changes between them. One chore depends on which:

A sync client that cannot merge an overwritten file leaves a
`… (conflicted copy …)` duplicate beside it. Those are copies of the
session's own files, and the session deletes them at wakeups. Nothing else
produces them, so on any other transport the step finds nothing — do it
anyway, and do not read an empty result as a sign that something is wrong.
"""


@dataclass(frozen=True, slots=True)
class InitResult:
    channel: Channel
    created: list[Path]
    existed: bool


def init_channel(path: Path | str, name: str = "", *, force: bool = False) -> InitResult:
    """Create (or complete) a channel folder and write the contract into it.

    Safe to run on a folder that already is a channel: missing pieces are
    added, and an existing README is left alone unless ``force`` is set, since
    a session may have been given a hand-edited contract.
    """
    root = Path(path).expanduser()
    name = name or root.name
    existed = is_channel(root)

    created: list[Path] = []
    for directory in (
        root,
        root / "notifications",
        root / "notifications" / "attachments",
        root / "inbox",
        root / "inbox" / "attachments",
        root / "inbox" / "done",
    ):
        if not directory.exists():
            directory.mkdir(parents=True)
            created.append(directory)

    readme = root / "README.md"
    if force or not readme.exists():
        readme.write_text(
            CHANNEL_README.format(name=name, version=PROTOCOL_VERSION), encoding="utf-8"
        )
        created.append(readme)

    return InitResult(channel=Channel(root=root, name=name), created=created, existed=existed)
