"""Reading a channel folder into a :class:`~inzaghi.model.Snapshot`.

A channel is one folder shared with one unattended session:

    <root>/
      README.md            the contract
      notifications/       session -> you   (singletons + an append-only log)
        attachments/       files a notification delivers, never read on their own
      inbox/               you -> session   (moved to inbox/done/ once read)

Scanning is deliberately dumb and repeatable: no watcher state, no incremental
diffing beyond a content cache.  The folder is the only source of truth, and it
is edited by another machine over a sync client, so a full re-read is the only
honest way to answer "what is there now".
"""

from __future__ import annotations

import os

import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic, time
from typing import NamedTuple

from collections.abc import Iterable

from . import attach, origin, parse
from .model import (
    DEFAULT_GRACE,
    Attachment,
    Doc,
    Event,
    Heartbeat,
    Snapshot,
    Status,
    Thread,
    Transport,
)

NOTIFICATIONS = "notifications"
ATTACHMENTS = attach.ATTACHMENTS
INBOX = "inbox"
DONE = "done"

#: How long a cached parse is trusted before the file is read again whatever
#: ``stat`` says about it.  Nothing on a local disk needs this; a synced folder
#: does.  See :meth:`Channel._doc`.
CACHE_SECONDS = 60.0

#: How long after its last write an append-only entry is taken to be finished
#: with.  Past this a cached parse is kept for as long as the fingerprint
#: agrees, rather than re-read every ``CACHE_SECONDS`` against the chance that
#: a session rewrote an old entry in place while its stat froze.  Generous on
#: purpose: the cost of being wrong is a stale row until the file is touched,
#: and the cost of being right is a cold scan per channel per minute.
SETTLED_SECONDS = 600.0

_TEXT_SUFFIXES = frozenset({".md", ".txt", ".markdown"})
_ACK_REF_RE = re.compile(r"\bre[:\-]\s*(?P<ref>.+?)\s*$", re.I)
#: A citation given as the path the message was read from.
_INBOX_PATH_RE = re.compile(r"^\W*(?:\S*/)?inbox/(?:done/)?", re.I)
#: A message filename anywhere in an ack's text.
_MESSAGE_NAME_RE = re.compile(r"[\w.\-]+\.md\b", re.I)


class ReadOnlyChannel(RuntimeError):
    """Raised when a channel marked read-only would be modified."""


def is_channel(path: Path) -> bool:
    """A folder is a channel when it has both halves of the conversation."""
    return (path / NOTIFICATIONS).is_dir() and (path / INBOX).is_dir()


def absence_is_real(path: Path) -> bool:
    """Whether a channel's disappearance can be believed.

    A folder that is simply gone looks identical to one on an unmounted volume,
    and identical again to one a sync client is halfway through rewriting. Two
    conditions have to hold before we act on an absence: the parent directory
    must be readable, so we know we are actually looking at the right place,
    and the channel's own directory must be gone. A directory that still exists
    but no longer looks like a channel is treated as mid-sync, not deleted.
    """
    return path.parent.is_dir() and not path.exists()


class _Cached(NamedTuple):
    """A parse, with what the file looked like and when we last believed it."""

    #: mtime, size, ctime and inode, as of the read.
    fingerprint: tuple[float, int, float, int]
    #: ``monotonic()`` at the read, so that a clock the sync client adjusts
    #: cannot make a parse look newer than it is.
    read_at: float
    doc: Doc


@dataclass
class Channel:
    """One folder, plus how we are allowed to treat it."""

    root: Path
    name: str = ""
    #: Refuse every write.  Set for channels a live session owns while we are
    #: still developing against them.
    read_only: bool = False
    #: Slack allowed past a promised heartbeat before it counts as late.
    grace: timedelta = DEFAULT_GRACE
    #: A file the transport touches on success, if we are watching one.
    sync_marker: Path | None = None
    #: The cadence that marker is expected to keep.
    sync_interval: timedelta | None = None
    #: ``user@host:/path`` this folder is mirrored from, for ``inz sync``.
    remote: str = ""
    #: Names machines tag their files with (``Config.automated_writers``), so
    #: that a relay's receipt is not taken for the session's answer.
    automated_writers: frozenset[str] = frozenset()
    _cache: dict[Path, _Cached] = field(default_factory=dict, repr=False)
    #: The attachment names each parse points at, kept beside the parse it was
    #: read out of.  Held by the ``Doc`` it came from rather than by path, so
    #: a file that was re-read never answers with the old document's names.
    _refs: dict[Path, tuple[Doc, tuple[tuple[str, str], ...]]] = field(
        default_factory=dict, repr=False
    )

    def __post_init__(self) -> None:
        self.root = Path(self.root).expanduser()
        self.name = self.name or self.root.name

    @property
    def key(self) -> str:
        return str(self.root)

    @property
    def notifications_dir(self) -> Path:
        return self.root / NOTIFICATIONS

    @property
    def attachments_dir(self) -> Path:
        return self.notifications_dir / ATTACHMENTS

    @property
    def inbox_dir(self) -> Path:
        return self.root / INBOX

    @property
    def done_dir(self) -> Path:
        return self.inbox_dir / DONE

    def _doc(
        self, path: Path, *, trust_stat: bool = True, listed: "os.stat_result | None" = None
    ) -> Doc | None:
        """Load a document, reusing the cached parse when it has not changed.

        "Has not changed" is a question for the filesystem, and a File Provider
        mount -- iCloud, Dropbox, Nextcloud on macOS -- answers it about the
        placeholder standing in for the file rather than about the file. The
        contents live on a server until something opens them; until then
        ``stat`` reports whatever the provider last wrote into the placeholder,
        which is not necessarily what the session has written since. A cache
        that believes it will stop reading the file, and a file nobody reads is
        a file the provider is never asked to fetch: the staleness holds until
        the process restarts. Three things follow, and they are this method.

        ``trust_stat=False`` reads every time, and the scan passes it for the
        files that are overwritten in place. Those are the only ones a stale
        stat can hide -- a new notification is a new path, and a new path is
        always read -- and they are the ones whose freshness is the entire
        point of the panels above the log. Opening them is also what prompts
        the provider to fetch them, so the files that most need to be current
        are the ones we keep asking for.

        The fingerprint carries ``st_ctime`` and the inode beside mtime and
        size. A provider swapping a file's contents underneath us touches the
        inode, and marks the metadata, even when the modification date it
        reports stays where it was; and a heartbeat rewritten with a new
        timestamp is almost always the same length as the one before it, so
        size vouches for nothing on its own.

        And no parse of a file that might still be *rewritten* is trusted for
        longer than ``CACHE_SECONDS``, so that a stat which has stopped moving
        altogether costs one stale minute rather than the rest of the session.
        Which files those are: the ones overwritten in place, and any entry
        written recently enough that a session could still be fixing it.

        The rest of the log is not re-read on a timer. It is append-only by
        contract -- a new entry is a new path, and a new path is always read --
        and an atomic replace of an old one moves the inode the fingerprint
        above carries. Re-reading all of it every minute cost a cold scan's
        worth of opens per channel per minute, in one poll, for the case of a
        session rewriting an old entry in place *and* a stat frozen over it.
        """
        # ``listed`` is what the directory entry already knew, from the same
        # moment: the listing stat-ed this file to decide it was one, and
        # asking the volume again for the same four numbers is a round trip
        # bought twice.
        stat = listed
        if stat is None:
            try:
                stat = path.stat()
            except OSError:
                self._cache.pop(path, None)
                return None
        fingerprint = (stat.st_mtime, stat.st_size, stat.st_ctime, stat.st_ino)
        cached = self._cache.get(path)
        if (
            trust_stat
            and cached is not None
            and cached.fingerprint == fingerprint
            and (
                monotonic() - cached.read_at < CACHE_SECONDS
                or time() - stat.st_mtime > SETTLED_SECONDS
            )
        ):
            return cached.doc
        try:
            doc = Doc.load(path)
        except OSError:
            return None
        # A file that turned out to be unchanged keeps the document it already
        # had. Re-reading is about not trusting the stat, not about handing the
        # widgets a new object every poll: the panes compare what they are
        # showing against what the scan found, and an identical parse under a
        # new identity is a redraw nobody asked for.
        if cached is not None and cached.doc == doc:
            doc = cached.doc
        self._cache[path] = _Cached(fingerprint, monotonic(), doc)
        return doc


    def _references(self, doc: Doc) -> tuple[tuple[str, str], ...]:
        """The attachment names ``doc`` points at, extracted once per parse.

        The extraction is a regex pass over the whole body -- fences and code
        spans stripped, then every link -- and it is the single most expensive
        thing a scan does to a document that has not changed. It is also a
        pure function of the text, so it can be kept for as long as the parse
        is: the ``Doc`` is held in the entry and compared by identity, so a
        file that was read again never answers with the old one's names.

        What is *not* kept is whether those names are on disk. That answer
        changes when a payload finishes syncing, with the prose untouched.
        """
        entry = self._refs.get(doc.path)
        if entry is not None and entry[0] is doc:
            return entry[1]
        found = tuple(attach.refs(doc))
        self._refs[doc.path] = (doc, found)
        return found

    def scan(self, now: datetime | None = None) -> Snapshot:
        now = now or datetime.now().astimezone()
        pinned: dict[str, Doc] = {}
        events: list[Event] = []
        conflicts: list[Path] = []
        problems: list[str] = []

        for path, listed in _text_files(self.notifications_dir, problems):
            if parse.is_conflict_copy(path.name):
                conflicts.append(path)
                continue
            # Asked before the load rather than after it: whether a file is
            # rewritten in place is exactly the question of whether its cached
            # parse may be trusted.
            singleton = _is_singleton(path.name)
            doc = self._doc(path, trust_stat=not singleton, listed=listed)
            if doc is None:
                continue
            if singleton:
                pinned[path.name] = doc
                continue
            events.append(_inbound_event(doc))

        readme = self._doc(self.root / "README.md", trust_stat=False)
        if readme is not None:
            pinned.setdefault("README.md", readme)

        # Resolved here rather than inside ``_doc``, which caches: a
        # notification does not change when the file it announced finally
        # finishes syncing, so the answer cannot be cached with the parse.
        # Notifications only -- an attachment is something the session
        # delivers, and the folder it delivers into is its own.
        attachments: dict[Path, tuple[Attachment, ...]] = {}
        for doc in (*pinned.values(), *(event.doc for event in events)):
            found = attach.resolve(
                self.attachments_dir, doc, references=self._references(doc)
            )
            if found:
                attachments[doc.path] = found

        # Read here, with the rest of the volume work: the marker may itself
        # sit on the folder being synced, and stat-ing it can block.
        transport = (
            Transport.read(self.sync_marker, self.sync_interval)
            if self.sync_marker is not None
            else None
        )

        outbound = self._scan_outbound(conflicts, problems)
        events.sort(key=lambda e: e.ts, reverse=True)
        outbound.sort(key=lambda e: e.ts, reverse=True)
        events = _resolve_acks(outbound, events)

        return Snapshot(
            root=self.root,
            name=self.name,
            scanned_at=now,
            heartbeat=Heartbeat.from_doc(pinned["HEARTBEAT.md"]) if "HEARTBEAT.md" in pinned else None,
            status=Status.from_doc(pinned["STATUS.md"]) if "STATUS.md" in pinned else None,
            transport=transport,
            pinned=pinned,
            events=events,
            threads=_weave(outbound, events, self.automated_writers),
            conflicts=conflicts,
            problems=problems,
            attachments=attachments,
            grace=self.grace,
        )

    def _scan_outbound(self, conflicts: list[Path], problems: list[str]) -> list[Event]:
        out: list[Event] = []
        for in_flight, directory in ((True, self.inbox_dir), (False, self.done_dir)):
            for path, listed in _text_files(directory, problems):
                if parse.is_conflict_copy(path.name):
                    conflicts.append(path)
                    continue
                doc = self._doc(path, listed=listed)
                if doc is not None:
                    out.append(_outbound_event(doc, in_flight=in_flight))
        return out


def _text_files(directory: Path, problems: list[str]) -> list[tuple[Path, os.stat_result | None]]:
    """The text files in ``directory``, each with what the listing already knew.

    ``scandir`` carries the file type in the directory entry on the systems
    this runs on, and the ``stat`` it caches is the one ``_doc`` would have
    asked for a moment later -- so the entry is handed on rather than the path
    alone, and the same file is not stat-ed twice for two questions about it.

    ``None`` where the entry could not answer from what it had: the caller
    asks for itself, as it always did.
    """
    try:
        with os.scandir(directory) as entries:
            found: list[tuple[Path, os.stat_result | None]] = []
            for entry in entries:
                if entry.name.startswith(".") or Path(entry.name).suffix.lower() not in _TEXT_SUFFIXES:
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    info = None
                found.append((directory / entry.name, info))
            return sorted(found, key=lambda pair: pair[0])
    except FileNotFoundError:
        return []
    except OSError as exc:  # a sync client can yank the mount mid-scan
        problems.append(f"{directory}: {exc}")
        return []


def _is_singleton(name: str) -> bool:
    """Overwritten-in-place files: the named ones, plus any SHOUTING stem."""
    if name in parse.SINGLETON_NAMES:
        return True
    stem = Path(name).stem
    return stem.upper() == stem and not stem[:1].isdigit()


def _inbound_event(doc: Doc) -> Event:
    parsed = parse.parse_event_filename(doc.path.name)
    kind = (doc.meta.get("kind") or parsed.kind or "note").lower()
    ts = (
        parse.parse_timestamp(doc.meta.get("ts", ""))
        or parsed.ts
        or parse.parse_timestamp(doc.body[:400])
        or datetime.fromtimestamp(doc.mtime).astimezone()
    )
    return Event(doc=doc, direction="in", kind=kind, slug=parsed.slug, ts=ts, ref=_ack_ref(doc, kind))


def _outbound_event(doc: Doc, *, in_flight: bool) -> Event:
    """Build the "you said" side of a thread.

    The send time is the file's mtime, not its name: a message keeps its
    original mtime when the session moves it to ``done/``, but the session
    prefixes the *pickup* time onto the filename, which would otherwise make
    every delivered message look instantaneous.
    """
    parsed = parse.parse_event_filename(doc.path.name)
    ts = parse.parse_timestamp(doc.meta.get("ts", "")) or datetime.fromtimestamp(doc.mtime).astimezone()
    return Event(
        doc=doc,
        direction="out",
        kind=(doc.meta.get("kind") or "message").lower(),
        slug=parsed.slug,
        ts=ts,
        in_flight=in_flight,
    )


def _ack_ref(doc: Doc, kind: str) -> str | None:
    """Which outbound message this event answers, as a comparison key."""
    if kind != "ack":
        return None
    explicit = doc.meta.get("re") or doc.meta.get("ref")
    if explicit:
        return parse.normalise_ref(_INBOX_PATH_RE.sub("", explicit))
    heading = parse.first_heading(doc.body) or ""
    heading = re.sub(r"^\[[^\]]+\]\s*", "", heading)  # drop the "[ack]" marker
    match = _ACK_REF_RE.search(heading)
    if match:
        return parse.normalise_ref(_INBOX_PATH_RE.sub("", match["ref"]))
    return parse.normalise_ref(parse.parse_event_filename(doc.path.name).slug)


def _resolve_acks(outbound: list[Event], inbound: list[Event]) -> list[Event]:
    """Settle acks whose heading names no message but whose text does.

    Only an exact filename counts, and only when the text names one message: an
    ack that mentions several does not say which of them it answers. One that
    names none is left alone -- the nearest message in time is a guess. So is
    one with a ``re:`` in its front matter, which has already said.
    """
    keys = {event.key for event in outbound}
    settled: list[Event] = []
    for event in inbound:
        meta = event.doc.meta
        if event.kind == "ack" and event.ref not in keys and not (meta.get("re") or meta.get("ref")):
            cited = {
                key
                for name in _MESSAGE_NAME_RE.findall(event.doc.body)
                if (key := parse.normalise_ref(name)) in keys
            }
            if len(cited) == 1:
                event = replace(event, ref=cited.pop())
        settled.append(event)
    return settled


def _weave(
    outbound: list[Event], inbound: list[Event], known: frozenset[str] = frozenset()
) -> list[Thread]:
    """Pair each message with the session's newest ack that cites it."""
    acks = {
        e.ref: e
        for e in reversed(inbound)
        if e.kind == "ack" and e.ref and origin.receipt_writer(e, known) is None
    }
    threads: list[Thread] = []
    for sent in outbound:
        key = sent.key
        stamped = parse.parse_event_filename(sent.doc.path.name)
        threads.append(
            Thread(
                sent=sent,
                ack=acks.get(key),
                picked_up=None if sent.in_flight else stamped.ts,
                writer=origin.writer(sent.doc, sent.slug, known),
            )
        )
    return threads


def remove_conflicts(channel: Channel, paths: Iterable[Path]) -> tuple[list[Path], list[str]]:
    """Delete a sync client's leftover duplicates. Returns (removed, problems).

    The only deletion Inzaghi performs, so it re-checks every path against the
    conflict pattern and the channel's own directories at the moment of
    unlinking rather than trusting the snapshot it was handed -- that snapshot
    may be seconds old, and the folder is being written by someone else.
    """
    if channel.read_only:
        raise ReadOnlyChannel(f"{channel.name} is configured read-only; refusing to delete")

    removed: list[Path] = []
    problems: list[str] = []
    for path in paths:
        if not _is_conflict_in(channel, path):
            problems.append(f"{path.name}: not a conflict copy in this channel")
            continue
        try:
            path.unlink()
        except OSError as exc:
            problems.append(f"{path.name}: {exc}")
            continue
        channel._cache.pop(path, None)
        removed.append(path)
    return removed, problems


def _is_conflict_in(channel: Channel, path: Path) -> bool:
    """A real file, named like a conflict copy, inside this channel's folders."""
    return (
        parse.is_conflict_copy(path.name)
        and path.is_file()
        and path.parent in {channel.notifications_dir, channel.inbox_dir, channel.done_dir}
    )
