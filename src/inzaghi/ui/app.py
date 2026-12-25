"""The Inzaghi application.

Structure: an overview tab, then one tab per channel.  A background thread
re-reads the folders on a timer -- a sync client's writes arrive without any
local filesystem event, and the volume can block, so scanning never runs on the
UI thread, and never more than one scan at a time.  A separate one-second tick
refreshes only the countdowns.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from dataclasses import replace
from datetime import datetime
from itertools import count
from pathlib import Path

from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.timer import Timer
from textual.containers import Horizontal
from textual.widgets import Footer, Header, Static, TabbedContent, TabPane

from .. import attach, origin
from .. import compose as composer
from .. import fmt
from .. import version
from ..channel import Channel, absence_is_real, remove_conflicts
from ..compose import QUICK_ACTIONS, QUICK_BY_KEYWORD, QuickAction, ReadOnlyChannel
from ..config import Config
from ..model import LOUD_KINDS, Attachment, Snapshot
from ..state import ReadState
from . import split
from .channel_view import ChannelPane
from .modals import ConfirmScreen
from .mounting import composed
from .overview import OverviewPane
from .rows import HEALTH_STYLE
from .vim import half_page, move
from .volume import VolumePool, WorkerPool

OVERVIEW_ID = "overview"
#: Inside OverviewPane; its presence answers for the whole overview subtree.
OVERVIEW_TABLE = "#overview-table"

#: How a scan that raised is written into the snapshot it could not replace.
#: A prefix rather than a flag, because ``Snapshot.problems`` is a list of
#: sentences the strip prints, and this one has to be findable again to be
#: replaced on the next failure.
SCAN_FAILED = "scan failed: "

#: Which way ``ctrl+w`` and a key means to move the keyboard.
PANES = {"h": "left", "j": "down", "k": "up", "l": "right"}

#: Every two-key sequence, as {prefix: {second key: what it runs}}.  One table
#: rather than a chain of conditions, because it is also the answer to "may
#: this key be taken out of the chain" -- see ``check_action``.
CHORDS: dict[str, dict[str, str]] = {
    "g": {"g": "motion('top')", "f": "open_reference"},
    "window": {
        **{key: f"pane('{way}')" for key, way in PANES.items()},
        # vim's window widths: narrower, wider, and back to even.
        "<": "split(-1)",
        ">": "split(1)",
        "=": "split(0)",
    },
    "]": {"f": "reference(1)"},
    "[": {"f": "reference(-1)"},
}

#: Threads set aside for the calls that wait on a channel's volume: the scan
#: and the discovery sweep.  They are kept apart from the pool Textual hands
#: every other worker so that a volume which has stopped answering cannot take
#: sending, deleting and opening down with it -- and bounded so that a wedged
#: read costs one thread rather than a new one every poll.  One in flight of
#: each, plus room for the threads a cancelled worker leaves behind.
VOLUME_THREADS = 4

#: And the bound on the pool everything else threaded lands in -- sending,
#: deleting, opening, the preview's re-read.  Textual hands those to the
#: loop's default executor, so this pool replaces it; the figure is the one
#: asyncio would have chosen for the pool being replaced.
WORKER_THREADS = min(32, (os.cpu_count() or 1) + 4)

#: How long a prefix waits for the key that finishes it.  Vim calls this
#: timeoutlen.  A sequence nobody completed has to expire rather than sit
#: there waiting to give the next h a meaning it was not typed for.
CHORD_SECONDS = 1.0


class InzaghiApp(App):
    CSS_PATH = "inzaghi.tcss"
    TITLE = "Inzaghi"

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("o", "overview", "Overview"),
        Binding("tab", "next_channel", "Next", show=False),
        # The arrows step through the tabs from wherever the keyboard is,
        # because the widgets that bind them cannot use them: a vertical-only
        # scroll has no sideways to go, and a row cursor has no column to move
        # to, and Textual hands a key back rather than eating it when the
        # action it is bound to would do nothing. A text box is the exception,
        # and keeps them: in a draft they are a cursor.
        Binding("right", "next_channel", "Next channel", show=False),
        Binding("left", "prev_channel", "Prev channel", show=False),
        Binding("c", "compose", "Compose"),
        Binding("s", "quick('STATUS')", "Status"),
        Binding("p", "quick('PAUSE')", "Pause"),
        Binding("u", "quick('RESUME')", "Resume", show=False),
        Binding("x", "quick('STOP')", "Stop"),
        Binding("a", "mark_all_read", "Mark read"),
        Binding("K", "clean_conflicts", "Clean"),
        Binding("r", "refresh_all", "Refresh"),
        Binding("i", "compose", "Compose", show=False),  # insert, as in write
        Binding("semicolon", "command_palette", "Commands", show=False),
        # -- vim motions, in whichever pane holds the keyboard -------------
        # j and k are the arrows, down to the wrap at the end of a list: the
        # same key doing the same thing, not a second nearly-identical one.
        Binding("j", "motion('down')", "Down", show=False),
        Binding("k", "motion('up')", "Up", show=False),
        Binding("G", "motion('bottom')", "Bottom", show=False),
        Binding("ctrl+d", "half(1)", "Half page down", show=False),
        Binding("ctrl+u", "half(-1)", "Half page up", show=False),
        # -- the two-key sequences ------------------------------------------
        # A prefix arms; the keys that complete it are the priority bindings
        # below, which run ahead of everything else in the chain and are
        # refused by check_action until there is something to complete. That
        # is what lets g, h and l keep their own meanings the rest of the time.
        Binding("g", "prefix('g')", "Top (gg)", show=False),
        Binding("ctrl+w", "prefix('window')", "Pane", show=False),
        # ] and [ are prefixes now rather than channel keys of their own:
        # h, l, the arrows and tab all still step the tabs, and ]f is worth
        # more than a fifth way to do that.
        Binding("]", "prefix(']')", "Next file", show=False),
        Binding("[", "prefix('[')", "Prev file", show=False),
        Binding("g", "chord('g')", priority=True, show=False),
        Binding("h", "chord('h')", priority=True, show=False),
        Binding("j", "chord('j')", priority=True, show=False),
        Binding("k", "chord('k')", priority=True, show=False),
        Binding("l", "chord('l')", priority=True, show=False),
        Binding("f", "chord('f')", priority=True, show=False),
        Binding("less_than_sign", "chord('<')", priority=True, show=False),
        Binding("greater_than_sign", "chord('>')", priority=True, show=False),
        Binding("equals_sign", "chord('=')", priority=True, show=False),
        # Channels are the only horizontal axis here, so h and l are what the
        # arrows are.
        Binding("l", "next_channel", "Next channel", show=False),
        Binding("h", "prev_channel", "Prev channel", show=False),
    ]

    def __init__(self, config: Config, channels: list[Channel] | None = None) -> None:
        super().__init__()
        self.config = config
        self.channels = channels if channels is not None else config.discover()
        self.state = ReadState.load()
        #: The timeline column's share of the width, shared by every channel.
        self.split_percent = split.START_PERCENT
        self.snapshots: dict[str, Snapshot] = {}
        self._pane_ids: dict[str, str] = {}  # channel key -> TabPane id
        # Pane ids are never reused: a removed tab's id must not collide
        # with a later one, or Textual would mount into the wrong place.
        self._pane_counter = count()
        self._known_events: dict[str, set[str]] = {}
        self._known_health: dict[str, str] = {}
        #: Unread paths per channel, or None when they need recomputing.
        self._unread: dict[str, set[str]] | None = None
        #: Whether the last poll found conflicts, so the footer is recomposed
        #: when that changes rather than every poll.
        self._had_conflicts = False
        #: Where a read of a channel's volume happens.  See ``VOLUME_THREADS``.
        self._volume = VolumePool(VOLUME_THREADS, name="inzaghi-volume")
        #: And where every other threaded call happens.  See ``WORKER_THREADS``
        #: -- not ``_workers``, which is Textual's own worker manager.
        self._worker_pool = WorkerPool(WORKER_THREADS, name="inzaghi-worker")
        #: Whether a scan or a sweep is out there, and whether one was asked
        #: for while it was.  A blocked read cannot be cancelled, only waited
        #: for, so the only way not to pile them up is not to start them.
        self._scanning = False
        self._scan_again = False
        self._discovering = False
        #: Set once the app is going away, so that a timer which fires during
        #: teardown does not hand work to a pool that has been shut down.
        self._closing = False
        #: Files whose read is out, as ``(channel key, attachment name)``. A
        #: poll that finds one already reading leaves it alone; see
        #: ``_open_attachment``.
        self._reading: set[tuple[str, str]] = set()
        #: The half-typed key sequence, if there is one, and the timer that
        #: gives up on it.
        self._pending: str | None = None
        self._pending_timer: Timer | None = None

    # -- layout -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with TabbedContent(id="tabs"):
            with TabPane("Overview", id=OVERVIEW_ID):
                yield OverviewPane()
            for channel in self.channels:
                pane_id = self._new_pane_id(channel)
                with TabPane(channel.name, id=pane_id):
                    yield ChannelPane(channel)
        # The footer row: the keys, and the build in the far corner. There are
        # no releases yet, so what identifies a running copy is the commit
        # under it -- see ``inzaghi.version``. It is asked once: a commit made
        # while the app is up is not the commit the app is running.
        with Horizontal(id="statusbar"):
            yield Footer()
            yield Static(version.line(), id="build", markup=False)

    def on_mount(self) -> None:
        # Before anything is scheduled: from here on, a Textual thread worker
        # runs on threads nothing joins.  See ``ui/volume.py``.
        asyncio.get_running_loop().set_default_executor(self._worker_pool)
        self.prune_receipts(self.config, set())
        self.rescan()
        self.set_interval(self.config.poll_seconds, self._poll)
        self.set_interval(self.config.discover_seconds, self.rediscover)
        self.set_interval(1.0, self._tick)

    def _new_pane_id(self, channel: Channel) -> str:
        pane_id = f"ch{next(self._pane_counter)}"
        self._pane_ids[channel.key] = pane_id
        return pane_id

    def on_unmount(self) -> None:
        self._closing = True
        self.state.save()
        # Without waiting: a read that is still out there is out there on a
        # volume that has stopped answering, and quitting must not wait on it
        # -- not here, and not at the interpreter's own exit either, which is
        # the half a thread pool gets wrong.  See ``ui/volume.py``.
        self._volume.shutdown()

    # -- scanning ---------------------------------------------------------

    def action_refresh_all(self) -> None:
        """Re-read the config, look for new channels, and rescan every folder."""
        self.rediscover()

    def _poll(self) -> None:
        """The interval's own request. Due, rather than urgent -- see ``rescan``."""
        self.rescan(urgent=False)

    def rescan(self, urgent: bool = True) -> None:
        """Ask for a re-read of every channel, unless one is already out.

        A scan reads a volume a sync client owns, and such a read answers when
        that client feels like it. Textual can cancel the worker waiting on
        one; nothing can cancel the read itself, so the thread stays where it
        is. A poll firing every couple of seconds at a volume that has gone
        quiet therefore does not queue scans, it accumulates threads -- and
        they come from the pool that sending, deleting and opening are drawing
        on, so once it fills, everything that touches a disk stops until the
        app is restarted.

        So: one scan in flight, ever. A request that arrives while one is out
        is remembered rather than dropped -- the rescan after a send has to see
        the message it sent -- and runs when the scan comes back.

        Unless it came from the poll, which is ``urgent=False``. The poll is
        its own retry: the interval goes on firing on its own clock while a
        sweep is out, so remembering its request only means starting the next
        sweep the instant the last one landed. On a volume that is slow
        *because* something is hammering it, that is a reader asking
        continuously -- the worst thing available -- and it buys nothing the
        next tick would not bring within ``poll_seconds``. A write's request
        is remembered as before: nothing else is going to ask for it.
        """
        if self._closing:
            return
        if self._scanning:
            self._scan_again = self._scan_again or urgent
            return
        self._scanning = True
        self._scan()

    @work(group="scan")
    async def _scan(self) -> None:
        """Read every channel on the volume pool, then hand the UI the result.

        The awaited part is the only part that blocks; everything either side
        of it runs on the UI thread, which is what lets the result be applied
        directly rather than posted back, and what makes cancelling this worker
        at exit enough to stop it reaching a screen that has gone away.
        """
        now = datetime.now().astimezone()
        loop = asyncio.get_running_loop()
        try:
            scanned, failed = await loop.run_in_executor(
                self._volume, self._read_channels, now
            )
        finally:
            # A scan that was cancelled, or that failed, must not leave the
            # door shut behind it. The thread it left may still be blocked --
            # the pool is bounded for exactly that -- but the next poll is
            # allowed to try.
            self._scanning = False
        self._apply(scanned, failed, now)
        if self._scan_again:
            self._scan_again = False
            self.rescan()

    def _read_channels(self, now: datetime) -> tuple[dict[str, Snapshot], dict[str, str]]:
        """Every channel, read on a volume thread. Never on the UI's.

        One channel is allowed to fail without taking the others, or the app,
        with it. ``OSError`` is the expected failure -- a mount that went away
        -- and anything else is a bug, but a bug in one channel's scan is
        still not a reason to lose the session watching six others: this
        worker is a ``@work`` with ``exit_on_error`` left at its default, so
        an exception escaping here closes the app. The convention that a
        session which drifts from the format makes one widget go quiet rests
        on the parsers degrading to ``None``; this is the same promise kept
        one level up, where a parser that does not degrade is caught.
        """
        scanned: dict[str, Snapshot] = {}
        failed: dict[str, str] = {}
        for channel in list(self.channels):
            try:
                scanned[channel.key] = channel.scan(now=now)
            except Exception as exc:  # noqa: BLE001 -- see the docstring
                failed[channel.key] = f"{type(exc).__name__}: {exc}"
        return scanned, failed

    def rediscover(self) -> None:
        """Look for channels that have appeared or gone since the last pass.

        Guarded like the scan above, and for the same reason: the sweep stats
        folders on the volume that has stopped answering.
        """
        if self._closing or self._discovering:
            return
        self._discovering = True
        self._discover()

    @work(group="discover")
    async def _discover(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            config, found, gone = await loop.run_in_executor(
                self._volume, self._read_config
            )
        finally:
            self._discovering = False
        await self._sync_channels(config, found, gone)

    def _read_config(self) -> tuple[Config, list[Channel], set[str]]:
        """Re-read the config and decide what has appeared or gone.

        Believing an absence means stat-ing the channel's own folder -- and a
        channel drops out of discovery precisely when its volume has stopped
        answering, so that is the one call most likely to block. Asked here, on
        a volume thread, for the same reason the scan is here.
        """
        config = self.config.reload()
        found = config.discover()
        present = {channel.key for channel in found}
        gone = {
            channel.key
            for channel in list(self.channels)
            if channel.key not in present and absence_is_real(channel.root)
        }
        return config, found, gone

    async def _sync_channels(
        self, config: Config, found: list[Channel], gone: set[str]
    ) -> None:
        self.config = config
        tabs = self.query_one("#tabs", TabbedContent)

        # An absent channel means "deleted" only when its absence can be
        # believed; an unmounted volume must not take the tabs with it. That
        # judgement is made in the worker above, where it is allowed to block.
        for channel in [c for c in self.channels if c.key in gone]:
            await self._drop_channel(tabs, channel)

        for channel in found:
            existing = next((c for c in self.channels if c.key == channel.key), None)
            if existing is None:
                await self._add_channel(tabs, channel)
            else:
                # Keep the live object -- it holds the document cache -- but let
                # an edited config change what we call it and whether we may write.
                existing.name = channel.name
                existing.read_only = channel.read_only
                existing.automated_writers = channel.automated_writers

        self.prune_receipts(config, gone)
        self.rescan()

    def prune_receipts(self, config: Config, gone: set[str]) -> None:
        """Forget read receipts for channels nobody can use again.

        Two things make a channel's receipts dead weight: this config no longer
        points anywhere near it, or it was deleted from a volume we could see
        at the time. Neither question is put to the channel's own folder -- a
        synced folder is allowed to be absent, half-there or an hour behind,
        and none of that is evidence about anything.
        """
        self._forget_unread()
        for key in gone:
            self.state.forget(key)
        # A config naming nothing would condemn every channel at once. That is
        # a config being written, or one that has not been written yet, not a
        # decision to forget anything.
        if config.roots or config.channels:
            for key in [k for k in self.state.seen if not config.watches(Path(k))]:
                self.state.forget(key)
        self.state.save()

    async def _add_channel(self, tabs: TabbedContent, channel: Channel) -> None:
        self._forget_unread()
        self.channels.append(channel)
        await tabs.add_pane(TabPane(channel.name, ChannelPane(channel), id=self._new_pane_id(channel)))
        self.notify(f"New channel: {channel.name}")

    async def _drop_channel(self, tabs: TabbedContent, channel: Channel) -> None:
        self._forget_unread()
        pane_id = self._pane_ids.pop(channel.key, None)
        self.channels.remove(channel)
        self.snapshots.pop(channel.key, None)
        self._known_events.pop(channel.key, None)
        self._known_health.pop(channel.key, None)
        if pane_id:
            await tabs.remove_pane(pane_id)

    def _apply(
        self, scanned: dict[str, Snapshot], failed: dict[str, str], now: datetime
    ) -> None:
        """Take a finished sweep onto the screen.

        Only for channels that are still here: discovery can drop one while
        the sweep is out, and a snapshot applied after that resurrects a
        channel nobody is watching and keeps it for the life of the process.
        """
        present = {channel.key for channel in self.channels}
        landed = {key: snapshot for key, snapshot in scanned.items() if key in present}
        self._forget_unread()  # new events are unread events
        for key, snapshot in landed.items():
            self._alert(key, snapshot, now)
        self.snapshots.update(landed)
        for key, problem in failed.items():
            if key in present:
                self._scan_failed(key, problem)
        self._refresh_widgets(now)
        self.state.save()

    def _scan_failed(self, key: str, problem: str) -> None:
        """Say so on the channel's own strip, over the last good snapshot.

        A channel whose scan raised keeps what it last showed -- stale is more
        use than empty -- with a line on top saying it is stale and why. The
        note replaces the previous one rather than stacking: a volume that has
        gone away fails every poll, and the count is not the news.
        """
        previous = self.snapshots.get(key)
        if previous is None:
            return  # never scanned successfully; there is nothing to annotate
        kept = [p for p in previous.problems if not p.startswith(SCAN_FAILED)]
        self.snapshots[key] = replace(previous, problems=[*kept, SCAN_FAILED + problem])

    def _forget_unread(self) -> None:
        """Something moved a receipt, a snapshot or a channel; recompute."""
        self._unread = None

    def _unread_paths(self) -> dict[str, set[str]]:
        """Which entries are unread, per channel, computed at most once a poll.

        Read receipts are only ever written here, so nothing outside the app
        can make this answer stale: it is recomputed when a scan lands or when
        something marks a row read, and read from the cache in between. The
        one-second tick asked for it again every time, walking every event in
        every channel to draw a number that had not changed.
        """
        if self._unread is None:
            writers = self.config.automated_writers
            # What a machine wrote is not news for anyone: a delivery receipt
            # per message would keep every badge lit.
            self._unread = {
                channel.key: {
                    str(event.path) for event in self.state.unread(channel.key, snapshot)
                }.difference(origin.automated(snapshot, writers) if writers else ())
                for channel in self.channels
                if (snapshot := self.snapshots.get(channel.key)) is not None
            }
        return self._unread

    def _refresh_widgets(self, now: datetime) -> None:
        unread_paths = self._unread_paths()
        for channel in self.channels:
            snapshot = self.snapshots.get(channel.key)
            if snapshot is None:
                continue
            unread = unread_paths.get(channel.key, set())
            pane = self._pane_for(channel.key)
            if pane is not None:
                pane.update(snapshot, unread, now)
            self._badge(channel, snapshot, len(unread), now)
        if composed(self, OVERVIEW_TABLE):
            self.query_one(OverviewPane).update(self.channels, self.snapshots, unread_paths, now)
        # check_action() results are cached, so the footer would keep offering
        # "K Clean" after the last conflict copy was deleted -- but recomposing
        # the footer is not free, so only when the answer actually changed.
        conflicts = bool(self._conflicts())
        if conflicts != self._had_conflicts:
            self._had_conflicts = conflicts
            self.refresh_bindings()

    def _tick(self) -> None:
        """Cheap per-second refresh: countdowns only, no disk access.

        The first of these fires one second in, which is not always long
        enough for the tabs to have mounted -- see ``ui.mounting``.
        """
        now = datetime.now().astimezone()
        if not composed(self, "#tabs"):
            return  # the first tick can beat the tabs onto the screen
        # Only the pane in front: a Static.update is a relayout of the whole
        # screen, and the three behind it are redrawn when their tab comes up.
        active = self.query_one("#tabs", TabbedContent).active
        for pane in self.query(ChannelPane):
            if pane.parent is not None and pane.parent.id == active:
                pane.update_strip(now)
        if active != OVERVIEW_ID or not composed(self, OVERVIEW_TABLE):
            return
        self.query_one(OverviewPane).update(
            self.channels, self.snapshots, self._unread_paths(), now
        )

    def _badge(self, channel: Channel, snapshot: Snapshot, unread: int, now: datetime) -> None:
        """Put liveness and unread count on the tab itself."""
        pane_id = self._pane_ids.get(channel.key)
        if not pane_id:
            return
        mark, colour = HEALTH_STYLE[snapshot.health(now)]
        label = f"[{colour}]{mark}[/] {channel.name}"
        if snapshot.waiting:
            label += " [bold red]![/]"
        elif unread:
            label += f" [b]{unread}[/]"
        try:
            self.query_one("#tabs", TabbedContent).get_tab(pane_id).label = label
        except Exception:  # a tab can be mid-teardown during a reload
            pass

    # -- alerts -----------------------------------------------------------

    def _alert(self, key: str, snapshot: Snapshot, now: datetime) -> None:
        """Notify on things that appeared since the last scan, never on backlog."""
        seen = self._known_events.get(key)
        paths = {str(event.path) for event in snapshot.events}
        if seen is not None:
            # The first report of an error is news; the tenth is the same
            # news. It stays unread, so the badge still says it is going on.
            writers = self.config.automated_writers
            repeats = origin.repeats(snapshot, writers) if writers else {}
            announced = {newest for path, newest in repeats.items() if path in seen}
            for event in snapshot.events:
                path = str(event.path)
                if path in seen or event.kind not in LOUD_KINDS:
                    continue
                if path in repeats or path in announced:
                    continue
                if getattr(self.config.alerts, event.kind.replace("-", "_"), True):
                    self._shout(f"{snapshot.name}: {event.title}", severity="error")
        self._known_events[key] = paths

        health = snapshot.health(now)
        was = self._known_health.get(key)
        # Only a transition is news. A channel that was already late when
        # Inzaghi opened is backlog, the same as the events above -- it is
        # visible in the overview without a popup demanding attention.
        if was == "fresh" and health in {"late", "stale"} and self.config.alerts.heartbeat_late:
            self._shout(f"{snapshot.name}: no heartbeat since its deadline", severity="warning")
        # A different sentence on purpose. "No heartbeat" would name the wrong
        # culprit and send someone to look at a session that may be fine.
        if was == "fresh" and health == "offline" and self.config.alerts.sync_late:
            age = snapshot.transport.age(now) if snapshot.transport else None
            since = f"for {fmt.duration(age)}" if age else "at all"
            self._shout(
                f"{snapshot.name}: nothing has synced {since} — the channel is not current",
                severity="warning",
            )
        self._known_health[key] = health

    def _shout(self, message: str, severity: str = "information") -> None:
        self.notify(message, severity=severity, timeout=30)
        if self.config.alerts.bell:
            self.bell()
        if self.config.alerts.banner:
            self._raise_banner(message)

    @work(thread=True, group="banner")
    def _raise_banner(self, message: str) -> None:
        """osascript is a process launch, and slow enough to be felt."""
        _banner(message)

    # -- navigation -------------------------------------------------------

    @on(OverviewPane.Open)
    def _open_channel(self, event: OverviewPane.Open) -> None:
        pane_id = self._pane_ids.get(event.channel_key)
        if pane_id:
            self.query_one("#tabs", TabbedContent).active = pane_id
            pane = self._pane_for(event.channel_key)
            if pane is not None:
                pane.focus_timeline()

    @on(TabbedContent.TabActivated)
    def _focus_active_pane(self, event: TabbedContent.TabActivated) -> None:
        """Put the cursor where the keyboard is useful the moment a tab opens."""
        pane = event.pane
        for widget in pane.query(OverviewPane):
            widget.focus_table()
            return
        for widget in pane.query(ChannelPane):
            widget.focus_timeline()
            self.refresh_bindings()
            return

    def action_overview(self) -> None:
        self.query_one("#tabs", TabbedContent).active = OVERVIEW_ID

    # -- vim keys ---------------------------------------------------------

    def action_motion(self, motion: str) -> None:
        """j, k, gg, G: whatever the pane holding the keyboard makes of them."""
        if self.focused is not None:
            move(self.focused, motion)

    def action_half(self, direction: int) -> None:
        if self.focused is not None:
            half_page(self.focused, direction)

    def action_prefix(self, name: str) -> None:
        """Arm a two-key sequence: ``g`` for gg, ``ctrl+w`` for the panes.

        Nothing is drawn to say it is armed, the way vim draws nothing for the
        g in gg. The timer is what keeps that honest: a prefix that is never
        completed goes away instead of waiting all afternoon to swallow a key.
        """
        self._pending = name
        if self._pending_timer is not None:
            self._pending_timer.stop()
        self._pending_timer = self.set_timer(CHORD_SECONDS, self._forget_prefix)

    def _forget_prefix(self) -> None:
        self._pending = None
        self._pending_timer = None

    async def action_chord(self, key: str) -> None:
        """The second key of a sequence, once ``check_action`` has allowed it."""
        pending, self._pending = self._pending, None
        if self._pending_timer is not None:
            self._pending_timer.stop()
            self._pending_timer = None
        action = CHORDS.get(pending or "", {}).get(key)
        if action:
            await self.run_action(action)

    def action_reference(self, step: int) -> None:
        """``]f`` and ``[f``: through the files the entry on screen delivered."""
        pane = self._current_pane()
        if pane is not None:
            pane.step_reference(step)

    def action_open_reference(self) -> None:
        """``gf``: vim's go-to-file, on whichever reference is selected."""
        pane = self._current_pane()
        if pane is not None:
            pane.open_reference()

    def _current_pane(self) -> ChannelPane | None:
        channel = self.current_channel()
        return self._pane_for(channel.key) if channel else None

    def action_split(self, step: int) -> None:
        """``ctrl+w <``, ``>`` and ``=``: move the divider, or put it back."""
        if step == 0:
            self._set_split(split.START_PERCENT)
        else:
            self._set_split(self.split_percent + step * split.STEP_PERCENT)

    def resize_split(self, delta: float) -> None:
        """A drag on the divider, as a share of the width."""
        self._set_split(self.split_percent + delta)

    def _set_split(self, percent: float) -> None:
        """One split for every channel, so changing tab does not move it."""
        clamped = split.clamp(percent)
        if clamped == self.split_percent:
            return
        self.split_percent = clamped
        for pane in self.query(ChannelPane):
            pane.set_split(clamped)

    def action_pane(self, direction: str) -> None:
        """Move the keyboard one pane over, within the channel on screen.

        The overview is a single pane, so there is nowhere to go from it and
        nothing to do -- which is the same answer vim gives for ctrl+w l in a
        window with no split.
        """
        pane = self._current_pane()
        if pane is not None:
            pane.focus_neighbour(direction)

    def action_next_channel(self) -> None:
        self._step(1)

    def action_prev_channel(self) -> None:
        self._step(-1)

    def _step(self, delta: int) -> None:
        tabs = self.query_one("#tabs", TabbedContent)
        order = [OVERVIEW_ID] + [self._pane_ids[c.key] for c in self.channels]
        try:
            index = order.index(tabs.active)
        except ValueError:
            index = 0
        tabs.active = order[(index + delta) % len(order)]

    # -- reading ----------------------------------------------------------

    @on(ChannelPane.Read)
    def _mark_read(self, event: ChannelPane.Read) -> None:
        snapshot = self.snapshots.get(event.channel_key)
        if snapshot is None:
            return
        for item in snapshot.events:
            if str(item.path) == event.path:
                self.state.mark_read(event.channel_key, item)
                self._forget_unread()
                break

    @on(ChannelPane.Open)
    def _open_attachment(self, event: ChannelPane.Open) -> None:
        """Show a delivered file. Reading, so a read-only channel allows it.

        Two ways of showing one, decided by what the file is: a type this
        reader renders is read into the bottom of the pane, and everything
        else is handed to the desktop. Both wait on the channel's volume, so
        both leave the UI thread here.
        """
        if event.attachment.disposition != "read":
            self._launch(event.attachment)
            return
        reading = (event.channel_key, event.attachment.name)
        if event.refresh and reading in self._reading:
            # A poll asking again for a file whose last read has not come
            # back. Dropped rather than remembered: the poll *is* the retry,
            # because the stamp it compares against is only updated by a read
            # that landed. Someone pressing enter is never dropped -- that is
            # a fresh intention, and it moves the keyboard as well.
            return
        self._reading.add(reading)
        self._read_attachment(event.channel_key, event.attachment, event.refresh)

    @work(thread=True, group="open")
    def _read_attachment(self, key: str, attachment: Attachment, refresh: bool) -> None:
        """Read a text delivery off the UI thread.

        Not ``exclusive``, because cancelling a read that is on its way back
        would leave the pane showing text it has been told is stale -- but not
        unbounded either. Bounded by ``_reading`` in the caller above, which is
        the same shape as the scan's ``_scanning``: one read out per open file,
        and the poll asks again. Without that, a read wedged inside a sync
        client takes a new thread every two seconds until the pool is full and
        sending stops -- the failure ``d075d7c`` removed from the scan.
        """
        try:
            text, truncated = attach.read_text(attachment)
        except attach.CannotOpen as exc:
            self.call_from_thread(self.notify, str(exc), severity="error", timeout=20)
        else:
            self.call_from_thread(self._previewed, key, attachment, text, truncated, refresh)
        finally:
            # Last, and in a ``finally``. Last, because the stamp the next poll
            # compares against is written by ``_previewed`` -- clearing the
            # flag first leaves a gap in which a poll asks again for text that
            # has already arrived. In a ``finally``, because a read that failed
            # must not stop the file being read ever again.
            self.call_from_thread(self._finished_reading, key, attachment.name)

    def _finished_reading(self, key: str, name: str) -> None:
        """Let go of the in-flight flag for one open file, on the UI thread.

        A method of our own rather than ``self._reading.discard`` handed over
        directly. Textual counts a callback's parameters before invoking it,
        and it counts them with ``inspect.signature`` -- which a built-in
        bound method has none of. ``set.discard`` raises ``ValueError`` there
        instead of running, so the flag is never cleared and the guard above
        refuses every later poll: the file stops being re-read for the life of
        the process, which is the failure the guard was added to prevent.
        """
        self._reading.discard((key, name))

    def _previewed(
        self, key: str, attachment: Attachment, text: str, truncated: bool, refresh: bool
    ) -> None:
        pane = self._pane_for(key)
        if pane is None:
            return  # the tab went away while the volume was thinking
        pane.show_preview(attachment, text, truncated, focus=not refresh)

    @work(thread=True, group="open")
    def _launch(self, attachment: Attachment) -> None:
        """Hand the file to the desktop off the UI thread.

        The launcher usually returns at once, but it is pointed at a path on a
        synced volume: macOS ``open`` on a file iCloud has evicted waits for
        the download before it hands anything over.
        """
        try:
            command = attach.launch(attachment)
        except attach.CannotOpen as exc:
            self.call_from_thread(self.notify, str(exc), severity="error", timeout=20)
            return
        self.call_from_thread(self._opened, attachment, command)

    def _opened(self, attachment: Attachment, command: list[str]) -> None:
        verb = "Opening" if attachment.disposition == "view" else "Showing"
        where = "" if attachment.disposition == "view" else " in its folder"
        self.notify(f"{verb} {attachment.name}{where}")
        self.log(f"attachment: {' '.join(command)}")

    def action_mark_all_read(self) -> None:
        channel = self.current_channel()
        if channel is None:
            for other in self.channels:
                if (snapshot := self.snapshots.get(other.key)) is not None:
                    self.state.mark_all_read(other.key, snapshot)
                    self._forget_unread()
        elif (snapshot := self.snapshots.get(channel.key)) is not None:
            self.state.mark_all_read(channel.key, snapshot)
            self._forget_unread()
        self.state.save()
        self._refresh_widgets(datetime.now().astimezone())

    # -- sending ----------------------------------------------------------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Hide the cleanup key unless this channel actually has conflicts.

        Textual reads ``False`` as "hide this binding" and ``None`` as "show it
        dimmed"; a key that is nearly always irrelevant should not sit greyed
        out in the footer forever, so this returns ``False``.
        """
        if action == "clean_conflicts":
            return bool(self._conflicts())
        if action == "chord":
            # These are priority bindings, so they are asked about before
            # anything else in the chain can answer -- including a text box,
            # where a letter has to stay a letter. Only the key that actually
            # finishes the armed sequence gets through; every other key is
            # refused here and carries on to whatever it usually does.
            key = str(parameters[0]) if parameters else ""
            return key in CHORDS.get(self._pending or "", {})
        return True

    def _conflicts(self) -> list:
        channel = self.current_channel()
        snapshot = self.snapshots.get(channel.key) if channel else None
        if channel is None or snapshot is None or channel.read_only:
            return []
        return snapshot.conflicts

    def action_clean_conflicts(self) -> None:
        channel = self.current_channel()
        conflicts = self._conflicts()
        if channel is None or not conflicts:
            return
        count = len(conflicts)
        listing = "\n".join(path.name for path in conflicts[:6])
        if count > 6:
            listing += f"\n… and {count - 6} more"
        self.push_screen(
            ConfirmScreen(
                f"Delete {count} sync-conflict {'copy' if count == 1 else 'copies'}"
                f" from {channel.name}?",
                listing,
                confirm_label="Delete",
            ),
            lambda ok: self._clean(channel, conflicts) if ok else None,
        )

    @work(thread=True, group="write")
    def _clean(self, channel: Channel, conflicts: list) -> None:
        try:
            removed, problems = remove_conflicts(channel, conflicts)
        except ReadOnlyChannel as exc:
            self.call_from_thread(self.notify, str(exc), severity="warning")
            return
        self.call_from_thread(self._cleaned, removed, problems)

    def _cleaned(self, removed: list, problems: list[str]) -> None:
        if removed:
            self.notify(f"Deleted {len(removed)} conflict {'copy' if len(removed) == 1 else 'copies'}")
        for problem in problems:
            self.notify(problem, severity="error", timeout=20)
        self.rescan()

    def action_compose(self) -> None:
        """Open the draft box beneath the timeline, leaving the reader visible."""
        channel = self.current_channel()
        if channel is None:
            self.notify("Open a channel tab first.", severity="warning")
            return
        if not self._writable(channel):
            return
        pane = self._pane_for(channel.key)
        if pane is None:
            return
        snapshot = self.snapshots.get(channel.key)
        due = "next wakeup unknown"
        if snapshot and snapshot.heartbeat:
            due = fmt.countdown(snapshot.heartbeat.next_by, datetime.now().astimezone())
        pane.open_composer(due)

    @on(ChannelPane.Send)
    def _send_draft(self, event: ChannelPane.Send) -> None:
        channel = next((c for c in self.channels if c.key == event.channel_key), None)
        pane = self._pane_for(event.channel_key)
        if channel is None or pane is None or not self._writable(channel):
            return
        # The composer closes from the worker's callback, so a failed send
        # still keeps the draft to retry.
        self._write(channel, lambda: composer.send(channel, event.text), sent=pane.close_composer)

    def action_quick(self, keyword: str) -> None:
        channel = self.current_channel()
        if channel is None:
            self.notify("Open a channel tab first.", severity="warning")
            return
        if not self._writable(channel):
            return
        action = QUICK_BY_KEYWORD[keyword]
        if action.destructive:
            self.push_screen(
                ConfirmScreen(
                    f"Send {action.keyword} to {channel.name}?",
                    action.description,
                    confirm_label=f"Send {action.keyword}",
                ),
                lambda ok: self._send_quick(channel, action) if ok else None,
            )
        else:
            self._send_quick(channel, action)

    def _send_quick(self, channel: Channel, action: QuickAction) -> None:
        self._write(channel, lambda: composer.send_quick(channel, action))

    @work(thread=True, group="write")
    def _write(self, channel: Channel, write, sent=None) -> None:
        """Perform a write off the UI thread, reporting either way.

        The target is a folder a sync client owns and ``_atomic_write`` fsyncs
        it, so a send can wait on whatever that client is doing. Not a reason
        for the rest of the app to stop redrawing. Never ``exclusive``: two
        messages sent in quick succession must both arrive.
        """
        try:
            path = write()
        except (ReadOnlyChannel, OSError, ValueError) as exc:
            self.call_from_thread(self.notify, str(exc), severity="error", timeout=20)
            return
        self.call_from_thread(self._wrote, channel, path, sent)

    def _wrote(self, channel: Channel, path, sent) -> None:
        self.notify(f"Sent to {channel.name}: {path.name}")
        if sent is not None:
            sent()
        self.rescan()

    def _writable(self, channel: Channel) -> bool:
        if channel.read_only:
            self.notify(f"{channel.name} is read-only.", severity="warning")
            return False
        return True

    # -- helpers ----------------------------------------------------------

    def current_channel(self) -> Channel | None:
        """The channel whose tab is in front, if there is one yet.

        Guarded rather than trusting the tabs to exist: this is reached from a
        timed refresh as well as from a key, and a poll can land before the
        tabs are mounted or after they have gone.
        """
        if not composed(self, "#tabs"):
            return None
        active = self.query_one("#tabs", TabbedContent).active
        for channel in self.channels:
            if self._pane_ids.get(channel.key) == active:
                return channel
        return None

    def _pane_for(self, channel_key: str) -> ChannelPane | None:
        for pane in self.query(ChannelPane):
            if pane.channel.key == channel_key:
                return pane
        return None


def _banner(message: str) -> None:
    """A macOS notification-centre banner, best effort."""
    try:
        subprocess.run(
            ["osascript", "-e", f'display notification {message!r} with title "Inzaghi"'],
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass
