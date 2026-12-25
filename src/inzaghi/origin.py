"""Which entries in a channel a machine wrote, so the timeline can set them aside.

A channel with a relay delivering its inbox and a monitor waking its session
fills with entries nobody typed: a delivery receipt for every message, an idle
check every half hour, and the session's ack to each one. They are true and
occasionally useful, and they bury what the session and the person watching it
said to each other.

What wrote an entry is read, never guessed from the wording:

* ``writer:`` in its front matter. ``agent`` (or nothing) is the session; any
  other name is a machine.
* Failing that, a name from the config's ``automated_writers`` as the first or
  last word of the entry's slug -- the way a relay or a monitor that writes no
  front matter tags its files, ``..._ack_<message>-relay.md`` or
  ``..._monitor-idle-....md``. A whole word, at either end, and nowhere else:
  a session that mentions the monitor in a title has not become it.

Every ack to a machine's message is set aside with the message, because they are
one exchange. An ``error`` or ``hard-stop`` never is,
whoever wrote it: a relay reporting that the agent is stuck at a dialog is the
reason to look, not noise around it. A relay that goes on reporting the *same*
error is saying one thing many times, though, so only the newest of a run stands
for it (:func:`repeats`) and the rest are set aside like anything else it wrote.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import timedelta

from .model import Doc, Event, Snapshot

#: ``writer:`` values that mean the session itself, or a person.
SESSION_WRITERS = frozenset({"", "agent", "session", "human", "user", "you"})

#: Kinds that are shown whoever wrote them.
ALWAYS_SHOWN = frozenset({"error", "hard-stop"})

#: How far apart two reports of one error may be and still be one incident. A
#: monitor that repeats itself does so every few minutes, or every half hour;
#: the same name turning up hours later is something that happened again.
REPEAT_GAP = timedelta(hours=1)


def normalise(writers: Iterable[str]) -> frozenset[str]:
    return frozenset(w.strip().lower() for w in writers if w and w.strip())


def _declared(doc: Doc) -> str:
    return str(doc.meta.get("writer") or "").strip().strip("`").lower()


def writer(doc: Doc, slug: str, known: frozenset[str]) -> str | None:
    """The machine that wrote this entry, or ``None`` for the session or you."""
    declared = _declared(doc)
    if declared:
        return None if declared in SESSION_WRITERS else declared
    if not known:
        return None
    # A stamp with seconds (``_161618_``) is not stripped from the slug, so
    # its digits lead; they are nobody's name.
    words = [w for w in re.split(r"[-_]", slug.lower()) if w]
    while words and words[0].isdigit():
        words.pop(0)
    for word in (words[0], words[-1]) if words else ():
        if word in known:
            return word
    return None


def receipt_writer(ack: Event, known: frozenset[str]) -> str | None:
    """The machine that wrote this ack, when the message it cites is known.

    Stricter than :func:`writer`, because an ack's slug usually echoes the name
    of the message it answers: a leading ``monitor-`` says what was answered,
    not who is answering. A relay signs at the end, and a last word that the
    message's own name ends with is an echo too.
    """
    declared = _declared(ack.doc)
    if declared:
        return None if declared in SESSION_WRITERS else declared
    words = [w for w in re.split(r"[-_]", ack.slug.lower()) if w]
    if words and words[-1] in known and not (ack.ref or "").endswith(words[-1]):
        return words[-1]
    return None


def repeats(snapshot: Snapshot, known: frozenset[str]) -> dict[str, str]:
    """Path of each superseded error -> path of the newest report in its run.

    One machine, one slug, and no more than ``REPEAT_GAP`` between a report and
    the next. Only a machine's: a session that writes the same error twice hit
    it twice. And never a ``hard-stop``, where each one is a question of its
    own and collapsing two would hide one that is waiting for an answer.
    """
    found: dict[str, str] = {}
    runs: dict[tuple[str, str], tuple[Event, str]] = {}
    for event in snapshot.events:  # newest first
        if event.kind != "error":
            continue
        name = writer(event.doc, event.slug, known)
        if name is None:
            continue
        path = str(event.path)
        newest = path
        later = runs.get((name, event.slug))
        if later is not None and later[0].ts - event.ts <= REPEAT_GAP:
            newest = later[1]
            found[path] = newest
        runs[name, event.slug] = (event, newest)
    return found


def automated(snapshot: Snapshot, known: frozenset[str]) -> dict[str, str]:
    """Path -> writer, for every entry the timeline may set aside.

    Messages a machine sent into the inbox and every ack that cites one, and
    log entries a machine wrote, except the kinds in ``ALWAYS_SHOWN`` -- and of
    those, the reports a newer one of the same error has superseded.
    """
    found: dict[str, str] = {}
    superseded = repeats(snapshot, known)
    machines: dict[str, str] = {}
    yours: set[str] = set()
    for thread in snapshot.threads:
        name = writer(thread.sent.doc, thread.sent.slug, known)
        if name is None:
            yours.add(thread.sent.key)
        else:
            found[str(thread.sent.path)] = name
            machines[thread.sent.key] = name
    for event in snapshot.events:
        if event.kind in ALWAYS_SHOWN and str(event.path) not in superseded:
            continue
        if event.kind == "ack" and event.ref in yours:
            # Checked first, so that a name shared with a machine's message
            # can only ever show too much, never hide an answer to you.
            name = receipt_writer(event, known)
        elif event.kind == "ack" and event.ref in machines:
            name = machines[event.ref]
        else:
            name = writer(event.doc, event.slug, known)
        if name is not None:
            found[str(event.path)] = name
    return found
