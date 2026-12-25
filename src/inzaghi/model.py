"""The objects a channel folder is read into."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from . import parse

#: ``offline`` is about the link rather than the session: nothing has
#: reached this end recently, so the folder cannot be read as evidence.
Health = Literal["fresh", "paused", "late", "stale", "unknown", "offline"]
Direction = Literal["in", "out"]
#: Whether a delivered file has arrived yet, or was refused on sight.
Arrival = Literal["here", "syncing", "refused"]
#: What showing one to a person means: render it in the reader ourselves,
#: hand it to the desktop, or only point a file manager at the folder it
#: sits in.
Disposition = Literal["read", "view", "reveal"]

# How far past its own deadline a session must drift before "late" becomes
# "probably dead".  Two missed windows: one can be a slow job, two is a pattern.
_STALE_FACTOR = 2

#: Kinds that ask for a human the moment they appear.
LOUD_KINDS = frozenset({"hard-stop", "error"})

#: Default slack allowed past a promised update before calling it late. The
#: heartbeat has to cross a sync client to reach us, so a deadline that has just
#: passed usually means the file is still in flight, not that anything is wrong.
DEFAULT_GRACE = timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class Doc:
    """A whole-file document, parsed as far as it will go."""

    path: Path
    text: str
    meta: dict[str, str]
    body: str
    mtime: float
    size: int

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def title(self) -> str:
        return parse.first_heading(self.body) or self.path.stem.replace("_", " ").title()

    @classmethod
    def load(cls, path: Path) -> "Doc":
        stat = path.stat()
        text = path.read_text(encoding="utf-8", errors="replace")
        meta, body = parse.split_front_matter(text)
        return cls(path=path, text=text, meta=meta, body=body, mtime=stat.st_mtime, size=stat.st_size)


@dataclass(frozen=True, slots=True)
class Attachment:
    """A file a notification delivered, and whether it is here yet.

    Resolved fresh on every scan rather than cached with the document that
    names it: the prose does not change when the payload finally lands.
    """

    #: As the notification wrote it, relative to the attachments folder.
    name: str
    #: Where it belongs in the channel.  Meaningless when ``refused``.
    path: Path
    #: The session's own description of the file, if it gave one.
    note: str = ""
    arrival: Arrival = "syncing"
    disposition: Disposition = "reveal"
    #: Bytes, once there are any to count.
    size: int | None = None
    #: Last-modified time, once there is a file to ask.  Carried so that a
    #: payload rewritten while it is being read is noticed by the scan that
    #: everything else here is noticed by: the tuple simply stops comparing
    #: equal, the same way a size filling in does.
    mtime: float | None = None
    #: ``(ctime, inode)``: the part of a file's identity that its size and its
    #: modification time miss.  A sync client swapping new contents in touches
    #: both of these even where the modification date it reports does not move,
    #: and a rewritten payload is often exactly as long as the one before it.
    #: Compared, never shown -- the same reason ``channel._doc`` fingerprints
    #: what it caches.
    fingerprint: tuple[float, int] | None = None
    #: Why it was refused, in the words shown to the person reading.
    problem: str = ""

    @property
    def openable(self) -> bool:
        """Only a file that is actually here can be shown at all."""
        return self.arrival == "here"

    @property
    def readable(self) -> bool:
        """Whether showing it means rendering it in the reader ourselves."""
        return self.arrival == "here" and self.disposition == "read"


@dataclass(frozen=True, slots=True)
class Transport:
    """How the folder gets here, and when it last did.

    A channel reaches this end through *something* -- a sync client, or rsync
    over ssh on a timer -- and that something can stop without the session
    noticing or caring. The marker is a file whatever moves the folder touches
    on success, so its mtime is the last time this end heard anything at all.

    It earns its place by separating two failures that look identical from
    inside the folder: a link that has been down for an hour and a session
    that died an hour ago both show up as nothing new arriving. Only something
    outside the channel can tell them apart.
    """

    #: Just a path.  Outside the channel when this end drives the sync,
    #: inside it when the far end pushes -- both work, and the difference is
    #: the config's business rather than ours.
    path: Path
    #: Mtime of the marker, or ``None`` when there is no marker yet: a sync
    #: that has never succeeded, or one not wired up to touch it.
    synced_at: datetime | None
    #: The cadence the sync was set up to keep.
    interval: timedelta | None = None

    @classmethod
    def read(cls, path: Path, interval: timedelta | None = None) -> "Transport":
        """Read the marker: the timestamp inside it, or its mtime failing that.

        *Opened*, not stat-ed, and that is the point. A marker is a file
        overwritten in place, and on a File Provider mount -- iCloud, Dropbox,
        Nextcloud on macOS -- a stat describes the placeholder the provider
        last wrote down rather than the file. It is the same trap ``_doc``
        sidesteps by reading every singleton on every scan: opening is what
        makes the provider answer, and a file nobody opens is never fetched.

        Writing the time inside rather than relying on the mtime also survives
        a transport that rewrites mtimes on the way. An empty marker -- one a
        plain ``touch`` left -- still works, on its mtime.

        Touches the filesystem, so it belongs in the scan with everything else
        that can wait on a volume.
        """
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                # Capped: this is a timestamp, and the file is whatever
                # somebody's script actually wrote there.
                stamped = parse.parse_timestamp(handle.read(200))
        except OSError:
            return cls(path=path, synced_at=None, interval=interval)
        if stamped is not None:
            return cls(path=path, synced_at=stamped, interval=interval)
        try:
            synced_at = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
        except OSError:
            synced_at = None
        return cls(path=path, synced_at=synced_at, interval=interval)

    def age(self, now: datetime) -> timedelta | None:
        return None if self.synced_at is None else now - self.synced_at

    def health(self, now: datetime, grace: timedelta = DEFAULT_GRACE) -> Health:
        """Whether the link is keeping the cadence it was given.

        ``unknown`` covers both "no marker" and "no declared cadence": absence
        of a promise is not a broken one, and a marker nobody touches must not
        make a working channel look dead.
        """
        age = self.age(now)
        if age is None or self.interval is None:
            return "unknown"
        if age <= self.interval + grace:
            return "fresh"
        return "stale" if age > self.interval * _STALE_FACTOR else "late"


@dataclass(frozen=True, slots=True)
class Heartbeat:
    """Liveness: when the session last spoke and when it promised to speak next."""

    doc: Doc
    updated: datetime | None
    next_by: datetime | None
    state: str | None
    #: When a session that has stopped on purpose expects to be back. A usage
    #: limit, a maintenance window, a human it is waiting for: the silence
    #: that follows is explained, and an explained silence is not an alarm.
    paused_until: datetime | None = None
    #: What wrote this file: the agent, or a timer or monitor outside it. A
    #: heartbeat a monitor writes says the monitor is alive and what it saw;
    #: read as the agent's own word it would vouch for a turn nobody took.
    writer: str | None = None

    @classmethod
    def from_doc(cls, doc: Doc) -> "Heartbeat":
        bullets = parse.parse_kv_bullets(doc.body)
        # ``ts`` counts as the update time. It is one of the four front-matter
        # keys the contract advertises, and on a file that is overwritten at
        # every wakeup "when this was written" is the same fact as "when this
        # was last updated" -- a session that filled it in was following the
        # contract, and was being read as though it had never said.
        updated = _first_ts(
            doc.meta.get("updated"), doc.meta.get("ts"), bullets.get("updated")
        )
        next_by = _first_ts(
            doc.meta.get("next_by"),
            *(v for k, v in bullets.items() if "next update" in k or k == "next"),
        )
        state = doc.meta.get("state") or bullets.get("state")
        paused_until = _first_ts(
            doc.meta.get("paused_until"),
            *(v for k, v in bullets.items() if k.startswith("paused")),
        )
        return cls(
            doc=doc,
            updated=updated,
            next_by=next_by,
            state=state,
            paused_until=paused_until,
            writer=(doc.meta.get("writer") or bullets.get("writer") or "").strip().strip("`") or None,
        )

    @property
    def interval(self) -> timedelta | None:
        """The cadence the session set for itself, if it declared both ends."""
        if self.updated and self.next_by and self.next_by > self.updated:
            return self.next_by - self.updated
        return None

    def overdue_by(self, now: datetime) -> timedelta | None:
        if not self.next_by:
            return None
        late = now - self.next_by
        return late if late > timedelta(0) else None

    def paused(self, now: datetime) -> bool:
        """Whether the session said it would be away, and still has time left.

        A pause that has run out is not a pause: a session which said it would
        be back at 15:40 and was not is exactly as late as one that said
        nothing, and the clock goes back to answering for it.
        """
        return self.paused_until is not None and now < self.paused_until

    def health(self, now: datetime, grace: timedelta = DEFAULT_GRACE) -> Health:
        """Liveness, allowing ``grace`` for the update to make it across the sync.

        ``overdue_by`` stays truthful -- the countdown should say what the clock
        says. Only the judgement of whether that is a problem is softened.

        A declared pause outranks the deadline, because it *is* a statement
        about the deadline: the three silences a watcher cannot otherwise tell
        apart are dead, wedged, and waiting on something it cannot control,
        and only the session knows which. It is trusted no further than the
        moment it named.
        """
        if self.paused(now):
            return "paused"
        if not self.next_by:
            return "unknown"
        late = now - self.next_by
        if late <= grace:
            return "fresh"
        interval = self.interval
        if interval and late > interval * _STALE_FACTOR:
            return "stale"
        return "late"


#: How the contract's ``harness:`` values are shown. A value not listed here
#: is shown as the session wrote it.
HARNESS_NAMES = {
    "claude-code": "Claude Code",
    "claude_code": "Claude Code",
    "claude": "Claude Code",
    "codex": "Codex",
    "opencode": "opencode",
    "pi": "pi",
    "none": "no agent",
    "shell": "no agent",
}

#: And ``provider:``, where the model is served from.
PROVIDER_NAMES = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "azure": "Azure",
    "bedrock": "Bedrock",
    "vertex": "Vertex AI",
    "local": "local",
}


# Only the heading the contract names. A plain ``## Next`` predates it and
# holds whatever a session felt like writing there, blocked or not -- read as
# this list, it would announce work that is waiting on someone.
_NEXT_HEADING = r"^next\s*\(\s*not\s+blocked\s*\)"
_LIST_MARKER_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+")


def _next_items(body: str) -> tuple[str, ...]:
    """The lines of ``## Next (not blocked)``, without their list markers.

    One task per line is the contract, so a line is an item; a wrapped bullet
    is joined back onto the line it continues. Blank lines and ``Nothing.``
    come out as no items at all.
    """
    section = parse.find_section(body, _NEXT_HEADING)
    if section is None or Status.says_nothing(section.strip()):
        return ()
    items: list[str] = []
    for raw in section.splitlines():
        line = raw.strip()
        if not line:
            continue
        marker = _LIST_MARKER_RE.match(line)
        if marker:
            items.append(line[marker.end():].strip())
        elif raw[:1].isspace() and items:
            items[-1] = f"{items[-1]} {line}"
        else:
            items.append(line)
    return tuple(item for item in items if item)


@dataclass(frozen=True, slots=True)
class Status:
    """The overwritten run-state file, plus whether it is asking for you."""

    doc: Doc
    updated: datetime | None
    waiting: str | None
    #: What is on the other end of the channel, as the session declared it:
    #: the harness it runs in, whose servers its model is served from, and
    #: the model. Three channels running the same harness can be three
    #: different things to read -- a hosted frontier model, the same model
    #: through a cloud provider's quota, a local one -- and nothing else in
    #: the folder says which.
    harness: str | None = None
    provider: str | None = None
    model: str | None = None
    #: The work the session can do without anyone, from ``## Next (not
    #: blocked)``, most important first. Empty when it wrote ``Nothing.`` or
    #: has no such section. The other half of ``waiting``: one says what is
    #: held up on you, this says what is not -- so a session sitting idle with
    #: this non-empty is idle by choice, not because it is blocked.
    next: tuple[str, ...] = ()

    #: Things a session writes under "Waiting on you" that mean "nothing".
    NOTHING = frozenset({"", "-", "none", "none.", "nothing", "nothing.", "n/a", "na"})

    @classmethod
    def says_nothing(cls, section: str) -> bool:
        """Whether a "Waiting on you" section is answering "nothing".

        The first sentence decides, not the whole section. A session with
        nothing to ask writes "Nothing." and then, as often as not, a
        paragraph about what is running instead -- and the flag has to go
        quiet for that, or it stands until the next wakeup rewrites the file
        and teaches you to ignore it.

        Only a sentence that is *nothing but* the word counts. "Nothing is
        blocked except the licence decision" keeps its flag, because there the
        word is the subject of a question rather than the answer to one. That
        asymmetry is deliberate: an unflagged question waits until somebody
        happens to read the channel, which is the expensive way to be wrong.
        """
        return parse.first_sentence(section).lower() in cls.NOTHING

    @classmethod
    def from_doc(cls, doc: Doc) -> "Status":
        # ``ts`` for the same reason as on a heartbeat: this file is rewritten
        # whole at every wakeup, so the time it carries is the time it holds.
        updated = _first_ts(doc.meta.get("updated"), doc.meta.get("ts")) or parse.parse_timestamp(
            doc.body[:400]
        )
        section = parse.find_section(doc.body, r"waiting on you|needs? you|blocked on you")
        waiting = None
        if section is not None:
            stripped = section.strip()
            if not cls.says_nothing(stripped):
                waiting = stripped
        if doc.meta.get("needs_reply", "").lower() in {"true", "yes", "1"} and not waiting:
            waiting = section or "(flagged by the session)"
        # Front matter first, then a bullet: the same precedence every other
        # key here has, and a session told either form was told correctly.
        bullets = parse.parse_kv_bullets(doc.body)

        def declared(key: str) -> str | None:
            value = (doc.meta.get(key) or bullets.get(key) or "").strip().strip("`")
            return value or None

        return cls(
            doc=doc,
            updated=updated,
            waiting=waiting,
            next=_next_items(doc.body),
            harness=declared("harness"),
            provider=declared("provider"),
            model=declared("model"),
        )

    @property
    def session(self) -> str:
        """What the session is, in one phrase: ``Claude Code · Azure · <model>``.

        Empty when the session declared nothing. Known names are spelled the
        way their makers spell them; anything else is shown as written, because
        the contract invites a custom harness and a self-hosted provider and
        cannot list them all.
        """
        parts = []
        if self.harness:
            parts.append(HARNESS_NAMES.get(self.harness.lower(), self.harness))
        if self.provider:
            parts.append(PROVIDER_NAMES.get(self.provider.lower(), self.provider))
        if self.model:
            parts.append(self.model)
        return " · ".join(parts)

    @property
    def headline(self) -> str:
        """First substantive line, for the one-row overview."""
        for raw in self.doc.body.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(("*", "_")) and line.endswith(("*", "_")):
                continue  # an italic metadata line, not the state
            return line.lstrip("-* ").strip()
        return ""


@dataclass(frozen=True, slots=True)
class Event:
    """One immutable entry in the log, in either direction."""

    doc: Doc
    direction: Direction
    kind: str
    slug: str
    ts: datetime
    #: For an ack: the message it answers, as a comparison key.
    ref: str | None = None
    #: Outbound only: still sitting in inbox/, not yet moved to inbox/done/.
    in_flight: bool = False

    @property
    def path(self) -> Path:
        return self.doc.path

    @property
    def title(self) -> str:
        heading = parse.first_heading(self.doc.body)
        if heading:
            return heading
        first = next((l.strip() for l in self.doc.body.splitlines() if l.strip()), "")
        return first[:120] or self.slug.replace("-", " ")

    @property
    def key(self) -> str:
        return parse.normalise_ref(self.doc.path.name)


@dataclass(frozen=True, slots=True)
class Thread:
    """A message in the inbox, together with the session's answer to it.

    ``ack`` is only ever the session's own. A relay's delivery receipt cites
    the message too, but being handed something is not having answered it.
    """

    sent: Event
    ack: Event | None = None
    #: When the session moved the message to inbox/done/, from the stamp it
    #: prefixed onto the filename.  Absent while the message is still in flight.
    picked_up: datetime | None = None
    #: The machine that sent the message, or ``None`` when you did.
    writer: str | None = None

    @property
    def round_trip(self) -> timedelta | None:
        """How long the session took to answer.

        ``None`` when the two timestamps disagree about their order -- the send
        time comes from an mtime that a sync client may have rewritten, and a
        negative duration is noise, not information.
        """
        if self.ack:
            elapsed = self.ack.ts - self.sent.ts
            if elapsed >= timedelta(0):
                return elapsed
        return None

    @property
    def state(self) -> Literal["in-flight", "picked-up", "acked"]:
        if self.ack:
            return "acked"
        return "in-flight" if self.sent.in_flight else "picked-up"


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Everything one scan of a channel folder found."""

    root: Path
    name: str
    scanned_at: datetime
    heartbeat: Heartbeat | None = None
    status: Status | None = None
    #: How the folder reaches us, when the config says how to tell.
    transport: Transport | None = None
    pinned: dict[str, Doc] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)  # inbound, newest first
    threads: list[Thread] = field(default_factory=list)  # outbound, newest first
    conflicts: list[Path] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    #: Files each notification delivers, keyed by the notification's own path.
    #: Only notifications carry these: a file nobody points at is not a
    #: delivery, and nothing outside ``notifications/`` may name one.
    attachments: dict[Path, tuple[Attachment, ...]] = field(default_factory=dict)
    #: Slack allowed past a promised heartbeat before it counts as late.
    grace: timedelta = DEFAULT_GRACE

    @property
    def waiting(self) -> str | None:
        return self.status.waiting if self.status else None

    @property
    def next(self) -> tuple[str, ...]:
        return self.status.next if self.status else ()

    @property
    def in_flight(self) -> list[Thread]:
        """What *you* sent that the session has not answered.

        A machine's message is left out: nobody is waiting on that answer, and
        a wake the session acted on without an ack would hold the flag up for
        good.
        """
        return [t for t in self.threads if t.state != "acked" and t.writer is None]

    def session_health(self, now: datetime | None = None) -> Health:
        """What the heartbeat alone says, taking the folder at face value."""
        if not self.heartbeat:
            return "unknown"
        return self.heartbeat.health(now or self.scanned_at, self.grace)

    def link_health(self, now: datetime | None = None) -> Health:
        """What the transport marker says, or ``unknown`` without one."""
        if self.transport is None:
            return "unknown"
        return self.transport.health(now or self.scanned_at, self.grace)

    def health(self, now: datetime | None = None) -> Health:
        """The honest verdict, which is not always the heartbeat's.

        A silent folder means a dead session only if the folder is arriving.
        When the link is overdue and the heartbeat has nothing current to say,
        the staleness is unexplained rather than damning, and reporting it as
        ``offline`` keeps the blame where the evidence is. A heartbeat still
        inside its window is left alone: it was true when it was written, and
        a link that broke a minute ago has not made it false yet.
        """
        now = now or self.scanned_at
        session = self.session_health(now)
        # ``paused`` is not in that set on purpose. It is a statement about a
        # moment in the future, which a link that has stopped arriving does
        # not make any less true -- and when the moment passes, the heartbeat
        # is late like any other and the rule below catches it then.
        if session in {"late", "stale", "unknown"} and self.link_health(now) in {"late", "stale"}:
            return "offline"
        return session

    def attention(self, now: datetime | None = None, unread: set[str] | None = None) -> bool:
        """Does this channel want a human right now?

        A hard-stop or an error is a thing that *happened*, so it asks for
        someone only until they have read it. Trouble that is still going on
        says so on its own -- through ``waiting``, or by the session missing
        its heartbeat -- and neither of those depends on having been read.

        ``unread`` is the set of paths not yet read. ``None`` means no read
        state was supplied, and then an unseen event is the safer assumption.
        """
        loud = [event for event in self.events if event.kind in LOUD_KINDS]
        if unread is not None:
            loud = [event for event in loud if str(event.path) in unread]
        # ``offline`` is included: being unable to see a channel is its own
        # reason to want someone, and the one the folder cannot report itself.
        # ``paused`` is not: a session that said it would be away is the one
        # silence that has already been accounted for.
        wrong = self.health(now) in {"late", "stale", "offline"}
        return bool(self.waiting or wrong or loud)


def _first_ts(*candidates: str | None) -> datetime | None:
    for candidate in candidates:
        if candidate:
            parsed = parse.parse_timestamp(candidate)
            if parsed:
                return parsed
    return None
