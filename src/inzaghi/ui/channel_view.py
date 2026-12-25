"""One channel: liveness strip, timeline, reader."""

from __future__ import annotations

from datetime import datetime, timezone

from textual import events
from textual.app import ComposeResult
from textual.content import Content, Span
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.binding import Binding
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Input, Markdown, OptionList, Static
from textual.widgets.markdown import MarkdownBlock
from textual.widgets.option_list import Option, OptionDoesNotExist

from . import find, links
from .. import attach, fmt, origin, parse
from ..channel import CACHE_SECONDS, Channel
from ..model import Attachment, Snapshot
from .composer import Composer
from .markup import escape
from .mounting import composed
from .preview import Preview
from .split import Divider
from .rows import (
    ALL,
    HEALTH_STYLE,
    Filter,
    Row,
    attachment_label,
    build_rows,
    clip_divider,
    labels_change_at,
    divider_label,
    filter_bar,
    kind_cycle,
    older_label,
    unread_divider,
)

#: How many rows of a channel are built at once, and how many more a press at
#: the foot of the window adds. A channel that has been running for a month has
#: thousands of entries and nobody scrolls to the bottom of one; building them
#: all is a second and a half of work per rebuild, per tab switch and per
#: search, for rows nobody was going to look at. Four hundred is deep enough
#: that the fold is somewhere below where reading stops.
WINDOW_ROWS = 400

#: Two option lists live in this pane, and every handler below has to say
#: which one it means.
TIMELINE = "timeline"
ATTACHMENTS = "attachments"

#: The panes the keyboard can reach, as they sit on screen: two columns, each
#: listed top to bottom, naming the widget in each that actually takes focus.
#: This is the map ``ctrl+w`` and a direction walk, so it has to stay in the
#: order the layout puts them in -- and a pane that is not on screen is not
#: somewhere the cursor can go, so hidden ones drop out as they are read.
COLUMNS = (
    (f"#{TIMELINE}", "#compose-text"),
    ("#reader", f"#{ATTACHMENTS}", "#preview-body"),
)

#: The two panes that hold a document rather than a list, and so are the two
#: places ``/`` means "find this in what I am reading".
READING = {"reader": "doc", "preview-body": "file"}

#: How long the channel search waits after a keystroke before it rebuilds the
#: timeline. Long enough that a typed word costs one rebuild rather than one
#: per letter, short enough that a search you have finished typing is already
#: applied by the time you have looked up.
DEBOUNCE_SECONDS = 0.1


def _line(markup: str) -> Content:
    """One row of the timeline, as Textual's own markup rather than Rich's.

    A Rich renderable handed to a widget is converted to a visual on the way
    in, once per row per rebuild; ``Content`` is already one. Clipping is left
    to the stylesheet -- ``text-wrap`` and ``text-overflow`` on the two lists
    say it for every row at once, where a Rich ``Text`` had to carry it itself.
    """
    return Content.from_markup(markup)


_EMPTY = "*Nothing here yet.*\n\nThe session has not written anything to this channel."


class Timeline(OptionList):
    """The channel's own list, which knows that it is only partly built.

    One motion has to: ``G`` asks for the far end of the channel by name, and
    the far end is not in the list until someone says so. Everything else in
    ``ui.vim`` goes on treating this as an ``OptionList``, which is the point
    of naming motions rather than binding keys to widgets.
    """

    def action_last(self) -> None:
        pane = next((node for node in self.ancestors if isinstance(node, ChannelPane)), None)
        if pane is not None:
            pane.reveal_all()
        super().action_last()


class ChannelPane(Vertical):
    """The per-channel view.

    Rebuilding is driven by a poll, so it takes care not to move the cursor or
    the reader's scroll position under someone who is reading: the timeline is
    only rebuilt when the set of rows or their labels actually changed.
    """

    class Send(Message):
        """A finished draft, on its way to the app that owns the write."""

        def __init__(self, channel_key: str, text: str) -> None:
            super().__init__()
            self.channel_key = channel_key
            self.text = text

    class Open(Message):
        """An attachment someone asked to see, on its way to the app.

        The app owns it for the same reason it owns writes: showing a file
        means either launching something or reading it, and both wait on the
        channel's volume.
        """

        def __init__(
            self, channel_key: str, attachment: Attachment, *, refresh: bool = False
        ) -> None:
            super().__init__()
            self.channel_key = channel_key
            self.attachment = attachment
            #: A re-read of something already on screen rather than somebody
            #: asking to see it: it must not take the keyboard or the scroll
            #: position away from whoever is reading.
            self.refresh = refresh

    class Read(Message):
        """A row was displayed long enough to count as read."""

        def __init__(self, channel_key: str, path: str) -> None:
            super().__init__()
            self.channel_key = channel_key
            self.path = path

    BINDINGS = [
        Binding("slash", "search", "Search"),
        Binding("f", "cycle_kind", "Filter"),
        Binding("F", "cycle_kind(-1)", "Filter back", show=False),
        Binding("A", "toggle_automated", "Automated", show=False),
        Binding("escape", "clear_filter", "Clear filter", show=False),
        Binding("v", "attachments", "Files"),
        # Yank, as in vim. Every link in the document on screen, to copy.
        Binding("y", "links", "Links"),
        # Vim's search keys. They work from anywhere in the pane, so a query
        # typed in the reader can still be stepped through after the keyboard
        # has moved on -- which is what hlsearch does.
        Binding("n", "find_next(1)", "Next match", show=False),
        Binding("N", "find_next(-1)", "Prev match", show=False),
    ]

    def __init__(self, channel: Channel, **kwargs) -> None:
        super().__init__(**kwargs)
        self.channel = channel
        self.snapshot: Snapshot | None = None
        self._unread: set[str] = set()
        self.filter = Filter()
        self._all_rows: list[Row] = []
        #: Superseded error -> the newest report of it (``origin.repeats``).
        self._repeats: dict[str, str] = {}
        #: A row the cursor was carried to rather than moved to. Until someone
        #: moves it, being under the cursor is not evidence of having been read.
        self._carried_to: str | None = None
        #: What the rows were built from, and the moment one of their labels
        #: is next due to read differently. Together they answer "would
        #: building these again produce anything new".
        self._built_from: tuple | None = None
        self._built_at = datetime.max.replace(tzinfo=timezone.utc)
        self._labels_at = datetime.min.replace(tzinfo=timezone.utc)
        self._rows: list[Row] = []
        self._labels: list[str] = []
        self._signature: list[tuple] = []
        self._divider: tuple[int, int] | None = None
        #: How many of ``self._rows`` are built, and the filter that number
        #: was chosen under. A window someone opened stays open while they go
        #: on reading the same list -- a message arriving must not shut it --
        #: and a different filter is a different list, which starts again.
        self._window = WINDOW_ROWS
        self._window_for = Filter()
        #: What ``_render_rows`` actually built, which ``_retitle`` may write
        #: into and nothing beyond.
        self._shown = 0
        self._selected: str | None = None
        #: (key, document) of what the reader is showing, so an unchanged
        #: document is never re-rendered and never scrolled back to the top.
        self._showing: tuple | None = None
        #: The in-document search, which is a different question from
        #: ``self.filter``: that one asks which entries mention a word, this
        #: one asks where in the entry on screen it says it.
        self._find = ""
        self._matches: list[find.Match] = []
        self._match: int | None = None
        #: Which pane the query is running in -- ``doc`` for the reader,
        #: ``file`` for an opened attachment.
        self._find_in = "doc"
        #: The block currently tinted, kept so it can be untinted: a rendered
        #: document has no cursor to move, so the highlight *is* the cursor.
        self._lit: Widget | None = None
        #: What the strip beneath the reader is listing, and for which row.
        #: Tracked apart from the document: an attachment arrives long after
        #: the notification that announced it, and only the strip changes.
        self._attachments: tuple[Attachment, ...] = ()
        #: Whether the strip's cursor is where somebody put it, as opposed to
        #: where filling the list left it.
        self._stepped = False
        #: A rebuild the search box has asked for and not yet had. Typing
        #: ``shard`` asks five times for a list nobody sees four of.
        self._filtering: Timer | None = None
        #: The last text ``_has_links`` answered for, and its answer.
        self._links_for: tuple[str, bool] | None = None

    def compose(self) -> ComposeResult:
        yield Static("", id="strip", markup=True)
        yield Static("", id="filterbar", markup=True)
        yield Input(placeholder="search this channel", id="search")
        with Horizontal(id="channel-body"):
            with Vertical(id="left"):
                yield Timeline(id=TIMELINE)
                yield Composer(id="composer")
            yield Divider(id="split")
            with Vertical(id="reader-column"):
                with VerticalScroll(id="reader"):
                    # ``open_links=False``: left on, the widget hands every
                    # href it is clicked on straight to ``app.open_url`` --
                    # the web browser, or xdg-open -- before this pane hears
                    # about it. A channel is written by an unattended session,
                    # so what a link does here is decided below and nowhere
                    # else.
                    yield Markdown(_EMPTY, id="doc", open_links=False)
                # Outside the scroll: what a notification delivered belongs to
                # the notification, not to whatever part of it is on screen.
                yield OptionList(id=ATTACHMENTS)
                # Beneath the list, so that a file the reader can render sits
                # directly under the line that named it.
                yield Preview(id="preview")
                # One row at the bottom of the column being searched, where
                # vim puts it, and hidden until asked for.
                with Horizontal(id="find-bar"):
                    yield Input(placeholder="find in this document", id="find")
                    yield Static("", id="find-count", markup=True)

    # -- updating ---------------------------------------------------------

    def on_mount(self) -> None:
        self.query_one("#search", Input).display = False
        self.query_one("#find-bar").display = False
        self.query_one(f"#{ATTACHMENTS}", OptionList).display = False
        self.set_split(getattr(self.app, "split_percent", None))
        if self.snapshot is not None:  # a scan that landed while mounting
            self.update(self.snapshot, self._unread, self.snapshot.scanned_at)

    def set_split(self, percent: int | None) -> None:
        """Put the divider at ``percent`` of the width, from the left."""
        if percent is not None:
            self.query_one("#left").styles.width = f"{percent}%"

    def on_divider_dragged(self, event: Divider.Dragged) -> None:
        """Turn columns dragged into a share of the width, for the app to apply.

        The app owns the split because every channel shares it; this pane only
        knows how wide it is.
        """
        event.stop()
        width = self.query_one("#channel-body").size.width
        if width <= 0:  # mid-layout; the next drag event will land
            return
        resize = getattr(self.app, "resize_split", None)
        if resize is not None:
            resize(event.columns * 100 / width)

    def update(self, snapshot: Snapshot, unread: set[str], now: datetime) -> None:
        """Take a scan, and rebuild only what the scan actually changed.

        Rows are the expensive part of a poll -- a title parsed, a timestamp
        formatted and a whole document lowercased, for every entry in the
        channel, every two seconds. Almost none of it differs from the poll
        before: the documents are the same objects the cache handed back, and
        a label carrying "4m ago" says "4m ago" for a minute.

        So the rows are rebuilt when the channel changed or when a label is
        due to change, and otherwise left alone. What is *not* skipped is the
        reader: a status file rewritten in place and an attachment that has
        finished syncing both change what the selected entry holds without
        changing any row, and the open file is re-read on a timer of its own.
        """
        self.snapshot = snapshot
        self._unread = unread
        if not composed(self, "#strip"):
            return  # kept, and written out by on_mount above
        config = getattr(self.app, "config", None)
        writers = config.automated_writers if config is not None else frozenset()
        carried = (
            writers,  # an edited config changes which rows are set aside
            snapshot.pinned,
            snapshot.events,
            snapshot.threads,
            snapshot.attachments,
            unread,  # a row read is a label changed, and retires the divider
        )
        # ``_built_at <= now`` as well as the staleness moment: a clock that
        # stepped backwards, or a caller handing over an earlier time, must
        # rebuild rather than sit on labels written for a later one.
        if (
            self._all_rows
            and carried == self._built_from
            and self._built_at <= now < self._labels_at
        ):
            selected = self._row_for(self._selected) if self._selected else None
            if selected is not None:
                self._show(selected)
            self.update_strip(now)
            return
        self._built_from = carried
        self._built_at = now
        self._repeats = origin.repeats(snapshot, writers) if writers else {}
        self._all_rows = build_rows(
            snapshot,
            unread,
            now,
            origin.automated(snapshot, writers) if writers else None,
            self._repeats,
        )
        self._labels_at = labels_change_at(self._all_rows, now)
        self._apply_filter()
        self.update_strip(now)

    def _filter_soon(self) -> None:
        """Rebuild once the typing stops, rather than once per letter.

        Each keystroke pushes the rebuild back; the pane may be gone by the
        time it comes due, so the timer checks rather than queries and hopes.
        """
        if self._filtering is not None:
            self._filtering.stop()

        def fire() -> None:
            self._filtering = None
            if composed(self, f"#{TIMELINE}"):
                self._apply_filter()

        self._filtering = self.set_timer(DEBOUNCE_SECONDS, fire)

    def _apply_filter(self) -> None:
        """Update the timeline without disturbing whoever is reading it.

        Rebuilding the list moves the cursor, so it must happen only when the
        list actually differs -- which is a question about *which rows exist*,
        not about how they currently render. Labels embed relative times
        ("4m ago"), so they change on nearly every poll while the rows behind
        them are identical; those are written into place instead.
        """
        if self._filtering is not None:
            # Whatever asked for this has the current filter in hand already.
            self._filtering.stop()
            self._filtering = None
        if self.filter != self._window_for:
            # A different question about the same channel is a different list.
            self._window_for = self.filter
            self._window = WINDOW_ROWS
        rows = self.filter.apply(self._all_rows)
        labels = [row.label for row in rows]
        signature = [(row.key, row.unread, row.kind, row.pinned) for row in rows]
        divider = unread_divider(rows)

        self._rows = rows
        newest = self._repeats.get(self._selected or "")
        if newest and self._row_for(self._selected) is None and self._row_for(newest):
            # The error under the cursor was reported again, and that report
            # stands for it now. Without this the cursor jumps to the top.
            self._selected = self._carried_to = newest
        if (signature, divider) != (self._signature, self._divider):
            self._signature, self._divider = signature, divider
            self._labels = labels
            self._render_rows()  # ends by showing the row it restored
        else:
            if labels != self._labels:
                self._retitle(labels)
            # Whether or not the list moved, what the *selected* entry holds
            # may have. A rewritten status file and a payload that has just
            # finished syncing both leave the timeline identical. ``_show``
            # compares before it writes, so this costs nothing when nothing
            # changed -- which is most polls.
            selected = self._row_for(self._selected)
            if selected is not None:
                self._show(selected)

        searched = self.filter.with_kind(ALL).apply(self._all_rows)
        hidden = 0
        if not self.filter.automated:
            everything = self.filter.with_kind(ALL).with_automated(True).apply(self._all_rows)
            hidden = len(everything) - len(searched)
        self.query_one("#filterbar", Static).update(filter_bar(searched, self.filter, hidden))

    def _materialised(self) -> int:
        """How many rows to build: the window, stretched to hold the cursor.

        A key can be selected from outside the window -- restored after a
        filter that moved it down, or carried over from a wider list -- and a
        cursor with no option to sit on is a cursor that jumps to the top.
        """
        window = self._window
        index = self._index_of(self._selected)
        if index is not None:
            window = max(window, index + 1)
        return min(window, len(self._rows))

    def reveal_all(self) -> None:
        """Build the whole channel, because something asked for the far end.

        ``G`` is the one motion that names the end out loud, so it is the one
        that pays for it. Everything else grows the window a screenful of
        reading at a time.
        """
        self._grow_to(len(self._rows))

    def _grow_to(self, window: int) -> None:
        if window <= self._shown:
            return
        # The cursor moves to the first row that was not there a moment ago:
        # what was asked for was more of the list, and that is where it starts.
        following = self._rows[self._shown] if self._shown < len(self._rows) else None
        self._window = window
        if following is not None:
            self._selected = following.key
        self._render_rows()

    def _retitle(self, labels: list[str]) -> None:
        """Rewrite changed row labels in place, leaving the cursor alone.

        Only as far as the window goes: a row that was never built has no
        prompt to replace, and asking for one is a full rebuild by way of
        ``OptionDoesNotExist``.
        """
        timeline = self.query_one(f"#{TIMELINE}", OptionList)
        for row, label, previous in zip(self._rows[: self._shown], labels, self._labels):
            if label == previous:
                continue
            try:
                timeline.replace_option_prompt(row.key, _line(label))
            except OptionDoesNotExist:
                self._render_rows()  # the list moved under us; rebuild instead
                return
        self._labels = labels

    def _render_rows(self) -> None:
        timeline = self.query_one(f"#{TIMELINE}", OptionList)
        # Read the selection before clearing: emptying and refilling the list
        # highlights the first row, which fires the handler below and would
        # otherwise overwrite the very thing being restored.
        selected = self._selected
        timeline.clear_options()
        self._shown = self._materialised()
        shown = self._rows[: self._shown]
        divider = clip_divider(self._divider, self._rows, self._shown)
        options: list[Option] = []
        pinned_done = False
        for index, row in enumerate(shown):
            if not row.pinned and not pinned_done and options:
                # A rule between the live panels and the append-only log.
                options.append(Option(Content.styled("─" * 4, "dim"), disabled=True))
            pinned_done = pinned_done or not row.pinned
            options.append(Option(_line(row.label), id=row.key))
            if divider and index == divider[0]:
                options.append(
                    Option(_line(divider_label(divider[1])), disabled=True)
                )
        hidden = len(self._rows) - self._shown
        if hidden:
            # No id: the foot of the window is not a row, and everything that
            # restores a cursor or shows a document goes looking by key.
            options.append(Option(_line(older_label(hidden, WINDOW_ROWS))))
        if not options:
            options.append(Option(Content.styled("no matches", "dim italic"), disabled=True))
        timeline.add_options(options)

        # Restore by key, never by position: the list also holds the pinned/log
        # rule and the unread divider, so a row's index among the rows is not
        # its index among the options.
        row = self._row_for(selected) or (self._rows[0] if self._rows else None)
        if row is None:
            self._selected = None
            return
        try:
            timeline.highlighted = timeline.get_option_index(row.key)
        except OptionDoesNotExist:  # pragma: no cover -- just added it
            return
        self._selected = row.key
        self._show(row)

    def update_strip(self, now: datetime) -> None:
        """Refresh only the liveness line, which changes every second."""
        snapshot = self.snapshot
        if snapshot is None or not composed(self, "#strip"):
            return
        mark, colour = HEALTH_STYLE[snapshot.health(now)]
        heartbeat = snapshot.heartbeat
        parts = [f"[{colour}]{mark}[/]"]
        if heartbeat:
            heard = f"heard {fmt.ago(heartbeat.updated, now)}"
            if heartbeat.writer:
                heard += f" [dim]from {escape(heartbeat.writer)}[/]"
            parts.append(heard)
            if snapshot.health(now) == "paused":
                back = fmt.clock(heartbeat.paused_until, now)
                parts.append(f"[{colour}]paused, back {back}[/]")
            else:
                parts.append(f"[{colour}]{fmt.countdown(heartbeat.next_by, now)}[/]")
            if heartbeat.state:
                parts.append(f"[dim]{escape(heartbeat.state)}[/]")
        else:
            parts.append("[dim]no heartbeat file[/]")
        parts.extend(_link_note(snapshot, now))
        if snapshot.status and snapshot.status.session:
            parts.append(f"[dim]{escape(snapshot.status.session)}[/]")
        if self.channel.read_only:
            parts.append("[dim italic]read-only[/]")

        line = "  ·  ".join(parts)
        if snapshot.waiting:
            line += f"\n[bold red]waiting on you:[/] {escape(snapshot.waiting.splitlines()[0])}"
        if snapshot.next:
            more = len(snapshot.next) - 1
            tail = f" [dim](+{more} more)[/]" if more else ""
            line += f"\n[green]next, not blocked:[/] {escape(snapshot.next[0])}{tail}"
        if snapshot.conflicts:
            count = len(snapshot.conflicts)
            noun = "copy" if count == 1 else "copies"
            hint = "ignored" if self.channel.read_only else "press K to delete"
            line += f"\n[yellow]{count} sync-conflict {noun}[/] [dim]· {hint}[/]"
        for problem in snapshot.problems:
            # What the scan could not read, in the words the scan used. A
            # channel that has gone half-unreadable still shows what it last
            # had; this is the line that stops that being mistaken for calm.
            line += f"\n[bold red]![/] {escape(problem)}"
        self.query_one("#strip", Static).update(line)

    # -- selection --------------------------------------------------------

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id != TIMELINE or event.option.id is None:
            return
        self._selected = event.option.id
        row = self._row_for(event.option.id)
        if self._carried_to is not None and event.option.id != self._carried_to:
            # Refilling the list posts highlights of its own on the way to the
            # row it restores; only where the cursor *is* counts as a move.
            timeline = event.option_list
            at = timeline.highlighted
            if at is not None and timeline.get_option_at_index(at).id != self._carried_to:
                self._carried_to = None
        if row is not None:
            self._show(row)
            if row.unread and row.key != self._carried_to:
                self.post_message(self.Read(self.channel.key, row.key))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Enter, or a click: another screenful of channel, or a delivered file."""
        if event.option_list.id == TIMELINE:
            if event.option.id is None:  # the foot of the window; rows have keys
                event.stop()
                self._grow_to(self._shown + WINDOW_ROWS)
            return
        if event.option_list.id != ATTACHMENTS:
            return
        event.stop()
        self._open(self._attachment_at(event.option_index))

    def on_markdown_link_clicked(self, event: Markdown.LinkClicked) -> None:
        """A click on a link: the file it names, or the web page it names.

        A reference to a delivered file opens the same file the strip would,
        because where the session wrote the link is where someone's eye lands.
        A web address opens in the browser -- a click is somebody choosing to
        go there -- and the toast names the host, because the label they
        clicked need not. Anything else is never launched: the widget is built
        with ``open_links=False`` so that nothing but this decides, and what
        it offers instead is the copy list on ``y``.
        """
        event.stop()
        href = event.href.strip()
        if event.markdown.id == "doc":
            name = attach.link_name(href)
            attachment = next((a for a in self._attachments if a.name == name), None)
            if attachment is not None:
                self._open(attachment)
                return
        if links.is_web(href):
            self.notify(f"Opening {links.host(href)}")
            self.app.open_url(href)
            return
        self.notify(f"Not opened: {href}. Press y to copy it.", severity="warning")

    def on_mouse_move(self, event: events.MouseMove) -> None:
        """Show where a link goes while the mouse is over it.

        As a tooltip on the block under the pointer, which Textual already
        places and times. A link's label can say anything, so this is the
        only place its address is visible before it is clicked.
        """
        widget = event.widget
        if widget is None or not isinstance(widget, MarkdownBlock):
            return
        href = links.href_at(event.style)
        if widget.tooltip != href:
            widget.tooltip = href

    def action_links(self) -> None:
        """``y``: the links in the document on screen, to copy one."""
        found = links.document_links(self._link_source())
        if not found:
            return

        def copied(href: str | None) -> None:
            if href:
                self.app.copy_to_clipboard(href)
                self.notify(f"Copied {href}")

        self.app.push_screen(links.LinkScreen(found), copied)

    def _has_links(self) -> bool:
        """Whether ``y`` has anything to offer, kept per text.

        Asked on every key and every footer refresh, so the answer is held
        against the text it was computed from and compared by identity.
        """
        text = self._link_source()
        if self._links_for is None or self._links_for[0] is not text:
            self._links_for = (text, bool(links.document_links(text)))
        return self._links_for[1]

    def _link_source(self) -> str:
        """The text of the document the keyboard is in, the entry if neither."""
        if self._reading() == "file":
            searchable = self.preview.searchable()
            if searchable is not None and searchable[0] == "markdown":
                return searchable[2]
        return self._showing[1].body if self._showing else ""

    def _open(self, attachment: Attachment | None) -> None:
        """Hand one delivery up to the app, or say why it cannot be shown."""
        if attachment is None:
            return
        if not attachment.openable:
            self.notify(
                attachment.problem or f"{attachment.name} has not arrived yet",
                severity="warning",
            )
            return
        self.post_message(self.Open(self.channel.key, attachment))

    def _show(self, row: Row) -> None:
        """Put a document in the reader, scrolling only when it is a new one.

        A document that was rewritten while being read is re-rendered in place;
        jumping back to the top of a status file every time the session
        refreshes it would make it unreadable.
        """
        # The whole document, not its mtime and size: the same stat that the
        # scan may not believe is no better an answer to "is this the text I
        # already drew" than it was to "is this the file I already read". A
        # comparison of a few kilobytes, once a poll, against redrawing the
        # pane under someone's eyes or leaving them reading a stale panel.
        stamp = (row.key, row.doc)
        if stamp != self._showing:
            is_new_document = self._showing is None or self._showing[0] != row.key
            self._showing = stamp
            self.query_one("#doc", Markdown).update(row.doc.body or _EMPTY)
            if self._find and self._find_in == "doc":
                # The blocks the tint was on have gone, and the text they were
                # rendered from may have changed. Recomputed after the refresh
                # rather than now: the new blocks are not mounted yet.
                self._lit = None
                self.call_after_refresh(
                    self._refind, keep=not is_new_document, jump=not is_new_document
                )
            if is_new_document:
                self.query_one("#reader", VerticalScroll).scroll_home(animate=False)
                # A delivered file belongs to the entry that announced it, so
                # it goes when the entry does rather than sitting under prose
                # that never mentioned it.
                self._close_preview()
                self._stepped = False
        # Checked separately from the document above: a payload lands minutes
        # after the notification that announced it, and re-rendering the prose
        # for that would throw away the reader's place for nothing.
        self._show_attachments(row.attachments)
        # Outside ``_show_attachments``, which returns early when the strip is
        # unchanged: whether an open file needs reading again is a question
        # about the file, and the strip is only what a stat said about it.
        self._follow_preview(row.attachments)

    def _show_attachments(self, attachments: tuple[Attachment, ...]) -> None:
        """Refill the strip beneath the reader, only when it would differ.

        Compared by value, so ``waiting on sync`` becoming a size rewrites the
        line, while a poll that found the same files again leaves the cursor
        where it was.
        """
        if attachments == self._attachments:
            return
        self._attachments = attachments
        listing = self.query_one(f"#{ATTACHMENTS}", OptionList)
        held = self._highlighted_name(listing)
        listing.clear_options()
        listing.display = bool(attachments)
        if not attachments:
            if listing.has_focus:
                self.focus_timeline()
            self.refresh_bindings()
            return
        listing.add_options(
            [Option(_line(attachment_label(a)), id=a.name) for a in attachments]
        )
        # Restored by name, the way the timeline restores by option id: this
        # list is refilled whenever anything about a delivery changes, and a
        # session appending to a log it delivered changes one every poll.
        listing.highlighted = 0
        if held is not None:
            try:
                listing.highlighted = listing.get_option_index(held)
            except OptionDoesNotExist:
                pass  # that file is no longer delivered here
        self.refresh_bindings()

    def _follow_preview(self, attachments: tuple[Attachment, ...]) -> None:
        """Keep an open file in step with what the scan now says about it.

        Asked on every poll rather than only when the strip was rebuilt: the
        strip is built out of what a stat said, and the whole reason the file
        is read again below is that a stat can be wrong for as long as the
        sync client behind it likes. The re-read goes back out through the
        app, because reading the volume is the app's job and not this thread's.

        A file the notification no longer names, or that has stopped being
        readable, closes rather than sitting there as a stale copy of
        something that is no longer being claimed.
        """
        name = self.preview.showing_name
        if name is None:
            return
        current = next((a for a in attachments if a.name == name), None)
        if current is None or not current.readable:
            self._close_preview()
        elif not self.preview.is_current(current) or self.preview.is_stale(CACHE_SECONDS):
            # Only when this file changed, or when what is on screen has been
            # believed for long enough. The strip is rebuilt whenever any of
            # the deliveries changes, and re-reading the open one for a sibling
            # that finished syncing is a read for nothing.
            self.post_message(self.Open(self.channel.key, current, refresh=True))

    @property
    def preview(self) -> Preview:
        return self.query_one(Preview)

    def show_preview(
        self, attachment: Attachment, text: str, truncated: bool, *, focus: bool
    ) -> None:
        """Put a text delivery in the bottom of the reader.  Called by the app.

        Guarded like a timed refresh, and for the same reason: this arrives
        from a worker, so the tab it was read for may have gone since.
        """
        if not composed(self, "#preview"):
            return
        self.preview.show(attachment, text, truncated, focus=focus)
        if self._find and self._find_in == "file":
            # The text was replaced, so the matches and the highlight in it
            # were too.
            self.call_after_refresh(self._refind, keep=True)

    def _close_preview(self) -> None:
        """Close the open file, and forget a search that was running inside it."""
        self.preview.close()
        if self._find and self._find_in == "file":
            self._clear_find()

    def on_preview_closed(self, event: Preview.Closed) -> None:
        """The file had the keyboard; give it back to the list that opened it."""
        event.stop()
        if self._find and self._find_in == "file":
            self._clear_find()  # the text it matched against has gone
        listing = self.query_one(f"#{ATTACHMENTS}", OptionList)
        if listing.display:
            listing.focus()
        else:
            self.focus_timeline()

    @staticmethod
    def _highlighted_name(listing: OptionList) -> str | None:
        """Which delivery the strip's cursor is on, before the list is refilled."""
        index = listing.highlighted
        if index is None or not 0 <= index < listing.option_count:
            return None
        return listing.get_option_at_index(index).id

    # -- the files a document references ----------------------------------

    def step_reference(self, step: int) -> None:
        """``]f`` and ``[f``: the next file this notification points at.

        The strip's cursor is the selection, so it moves there -- lit, and
        already the thing ``gf`` and ``enter`` open -- and the prose scrolls
        to where the reference was written, which is the part of the document
        that the file is about.
        """
        if not self._attachments:
            return
        listing = self.query_one(f"#{ATTACHMENTS}", OptionList)
        if not self._stepped or listing.highlighted is None:
            # The strip lights its first row the moment it is filled, so
            # "where the cursor is" means nothing until somebody has moved it.
            # Until then ]f is the first file and [f is the last.
            self._stepped = True
            listing.highlighted = 0 if step > 0 else len(self._attachments) - 1
        else:
            listing.highlighted = (listing.highlighted + step) % len(self._attachments)
        self._scroll_to_reference(self._attachment_at(listing.highlighted))

    def open_reference(self) -> None:
        """``gf``: show the file the cursor is on, from wherever you are."""
        listing = self.query_one(f"#{ATTACHMENTS}", OptionList)
        self._open(self._attachment_at(listing.highlighted if self._attachments else None))

    def _scroll_to_reference(self, attachment: Attachment | None) -> None:
        """Put the line that names ``attachment`` on screen, if the prose does.

        A file named only in the front matter has no line in the body to scroll
        to, and the reader stays where it is rather than jumping somewhere
        arbitrary to say so.
        """
        row = self._row_for(self._selected) if self._selected else None
        if attachment is None or row is None:
            return
        # The targets that really point at this file, taken from the parse
        # that ignores code fences -- then the first line carrying one of
        # them. Line by line rather than by offset arithmetic, so a name
        # written in angle brackets is found where it was written.
        targets = {
            link.target
            for link in parse.markdown_links(row.doc.body)
            if attach.link_name(link.target) == attachment.name
        }
        if not targets:
            return
        for number, line in enumerate(row.doc.body.splitlines()):
            if not any(target in line for target in targets):
                continue
            block = find.block_for(self.query_one("#doc", Markdown), number)
            if block is not None:
                self.query_one("#reader", VerticalScroll).scroll_to_widget(
                    block, center=True, animate=False
                )
            return

    def _attachment_at(self, index: int | None) -> Attachment | None:
        if index is None or not 0 <= index < len(self._attachments):
            return None
        return self._attachments[index]

    def _row_for(self, key: str) -> Row | None:
        return next((row for row in self._rows if row.key == key), None)

    def _index_of(self, key: str | None) -> int | None:
        if key is None:
            return None
        return next((i for i, row in enumerate(self._rows) if row.key == key), None)

    def action_attachments(self) -> None:
        """Put the cursor on the files this entry delivered."""
        listing = self.query_one(f"#{ATTACHMENTS}", OptionList)
        if listing.display:
            listing.focus()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Hide the files key on an entry that delivered none.

        ``False`` rather than ``None``: most notifications are prose only, so a
        greyed-out key would sit in the footer nearly all the time.
        """
        if action == "attachments":
            return bool(self._attachments)
        if action == "links":
            return self._has_links()
        return True

    # -- filtering --------------------------------------------------------

    def action_cycle_kind(self, step: int = 1) -> None:
        cycle = kind_cycle(self._all_rows)
        try:
            index = cycle.index(self.filter.kind)
        except ValueError:
            index = 0
        self.filter = self.filter.with_kind(cycle[(index + step) % len(cycle)])
        self._apply_filter()

    def action_toggle_automated(self) -> None:
        """``A``: show or set aside the entries a relay or a monitor wrote."""
        self.filter = self.filter.with_automated(not self.filter.automated)
        self._apply_filter()

    def action_search(self) -> None:
        """``/``: the channel, or the document, depending on where you are.

        In a pane holding a document it is the document -- which is what the
        key means in anything that shows one -- and everywhere else it stays
        the channel search it has always been.
        """
        if self._reading() is not None:
            self.action_find()
            return
        search = self.query_one("#search", Input)
        search.display = True
        search.focus()

    def action_clear_filter(self) -> None:
        """One key back: the document search first, then the channel filter.

        Two things ``esc`` can undo, and the nearer one goes first -- the
        search you are in the middle of, before the filter you set earlier.
        """
        if self._find or self.query_one("#find-bar").display:
            self._clear_find()
            return
        search = self.query_one("#search", Input)
        search.value = ""
        search.display = False
        # Showing what machines wrote is a setting, not a search: esc keeps it.
        self.filter = Filter(automated=self.filter.automated)
        self._apply_filter()
        self.focus_timeline()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "find":
            self._find = event.value
            self._refind()
            return
        self.filter = self.filter.with_query(event.value)
        self._filter_soon()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter keeps the search applied but gives the rows their space back.

        The query stays visible -- in the filter bar for the channel search,
        as a lit match for the document one -- and ``n`` and ``N`` go on
        stepping through it after the box has gone.
        """
        if event.input.id == "find":
            self.query_one("#find-bar").display = False
            target = self._pane("#preview-body" if self._find_in == "file" else "#reader")
            (target or self.query_one(f"#{TIMELINE}", OptionList)).focus()
            return
        self.query_one("#search", Input).display = False
        # Enter is the end of the typing: whatever the debounce was still
        # waiting for has arrived.
        self._apply_filter()
        self.focus_timeline()

    def focus_timeline(self) -> None:
        self.query_one(f"#{TIMELINE}", OptionList).focus()

    # -- finding a word in what is on screen ------------------------------

    def _reading(self) -> str | None:
        """Which document pane holds the keyboard, if either does."""
        focused = self.app.focused
        if focused is None or not self.screen or focused not in self.query("*"):
            return None
        return READING.get(focused.id or "")

    def action_find(self) -> None:
        """Open the find box against the pane the keyboard is in."""
        self._find_in = self._reading() or self._find_in
        self.query_one("#find-bar").display = True
        box = self.query_one("#find", Input)
        box.value = self._find
        box.focus()

    def action_find_next(self, step: int) -> None:
        """``n`` and ``N``, which keep working after the box has closed."""
        if not self._matches:
            return
        self._match = find.next_index(self._matches, self._match, step)
        self._paint()

    def _searchable(self) -> tuple[str, Widget, str] | None:
        """The document being searched: ``(kind, widget, text)``, or None."""
        if self._find_in == "file":
            return self.preview.searchable()
        row = self._row_for(self._selected) if self._selected else None
        if row is None:
            return None
        return "markdown", self.query_one("#doc", Markdown), row.doc.body

    def _refind(self, *, keep: bool = False, jump: bool = True) -> None:
        """Recompute the matches, because the query or the text changed.

        Three ways that happens, and each wants something different done with
        the place in the list. A new query goes to the first match, the way
        incsearch does. A document the session rewrote under the search
        ``keep``s its place: the word is usually still there, and being thrown
        back to the first match by a status update nobody asked about is worse
        than being one match out. A *different* document does not ``jump`` at
        all -- the query survives moving through the timeline, as vim's does
        through buffers, but nothing moves until ``n`` asks it to.
        """
        target = self._searchable()
        self.preview.searching = bool(self._find) and self._find_in == "file"
        self._matches = find.find_all(target[2] if target else "", self._find)
        if not self._matches or not jump:
            self._match = None
        elif self._match is None or not keep:
            self._match = 0 if self._find else None
        else:
            self._match = min(self._match, len(self._matches) - 1)
        self._paint()

    def _paint(self) -> None:
        """Write the count, then light the match -- each in its own way."""
        if not composed(self, "#find-bar"):
            return
        count = self.query_one("#find-count", Static)
        if not self._find:
            count.update("")
        elif not self._matches:
            count.update("[yellow]no matches[/]")
        elif self._match is None:
            # Found, but nothing lit: a query carried into a document nobody
            # has stepped through yet. Saying "1/7" here would be a lie about
            # where the highlight is.
            found = len(self._matches)
            count.update(f"[dim]{found} {'match' if found == 1 else 'matches'}[/]")
        else:
            count.update(f"[dim]{self._match + 1}/{len(self._matches)}[/]")

        target = self._searchable()
        if target is None:
            return
        kind, widget, text = target
        at = self._matches[self._match] if self._match is not None and self._matches else None
        if kind == "text":
            self._light_text(widget, text, at)
        else:
            self._light_block(widget, at)

    def _light_text(self, widget: Static, text: str, at: find.Match | None) -> None:
        """A file we rendered ourselves: highlight the matches in the text.

        Every match is underlined and the current one reversed, which is as
        close to hlsearch as a pane gets. Terminal attributes rather than
        colours, so it reads the same in whatever theme is loaded.
        """
        widget.update(
            Content(text).add_spans(
                [
                    Span(found.start, found.end, "reverse" if i == self._match else "underline")
                    for i, found in enumerate(self._matches)
                ]
            )
        )
        if at is None:
            return
        pane = self.query_one("#preview-body", VerticalScroll)
        row = find.wrapped_row(text, at.line, widget.content_size.width)
        pane.scroll_to(y=max(0, row - pane.size.height // 2), animate=False)

    def _light_block(self, document: Markdown, at: find.Match | None) -> None:
        """A rendered document: tint the block the match fell in, and show it."""
        if self._lit is not None:
            self._lit.remove_class("-match")
            self._lit = None
        if at is None:
            return
        block = find.block_for(document, at.line)
        if block is None:
            return
        block.add_class("-match")
        self._lit = block
        pane = "#preview-body" if self._find_in == "file" else "#reader"
        self.query_one(pane, VerticalScroll).scroll_to_widget(
            block, center=True, animate=False
        )

    def _clear_find(self) -> None:
        """Put the document back the way it was, and the keyboard with it."""
        was = self._find_in if self._find else None
        self._find = ""
        self._matches = []
        self._match = None
        if composed(self, "#preview"):
            self.preview.searching = False
        if composed(self, "#find-bar"):
            box = self.query_one("#find", Input)
            held = box.has_focus
            box.value = ""
            self.query_one("#find-bar").display = False
            self._paint()  # untints the block, and re-renders the plain text
            if held:
                pane = "#preview-body" if was == "file" else "#reader"
                target = self._pane(pane)
                (target or self.query_one(f"#{TIMELINE}", OptionList)).focus()

    # -- moving between panes ---------------------------------------------

    def focus_neighbour(self, direction: str) -> None:
        """Move the keyboard one pane over, the way ``ctrl+w`` does in vim.

        Sideways keeps the row where it can: coming out of the files strip and
        back returns to the files strip, not to the top of the column. Neither
        axis wraps -- ``ctrl+w k`` at the top of a column is a no-op, because
        in vim it is one too.
        """
        columns = [[pane for pane in map(self._pane, ids) if pane] for ids in COLUMNS]
        here = self.app.focused
        for x, column in enumerate(columns):
            if here in column:
                y = column.index(here)
                break
        else:
            # The keyboard is somewhere that is not a pane -- the search box,
            # or nowhere at all. Then this is a request to be in a pane.
            x, y = 0, 0
            here = None

        if direction in ("left", "right"):
            x = max(0, min(len(columns) - 1, x + (1 if direction == "right" else -1)))
        elif here is not None:
            y += 1 if direction == "down" else -1

        column = columns[x]
        if not column:
            return  # nothing on screen in that column to move to
        if direction in ("up", "down") and not 0 <= y < len(column):
            return  # off the end: at the top of a column, ctrl+w k does nothing
        column[max(0, min(len(column) - 1, y))].focus()

    def _pane(self, selector: str) -> Widget | None:
        """The widget at ``selector``, if it is actually on screen.

        Its own ``display`` is not enough: the file preview's body is always
        displayed inside a container that is hidden until a file is opened.
        """
        for widget in self.query(selector):
            if all(getattr(node, "display", True) for node in widget.ancestors_with_self):
                return widget
        return None

    # -- composing --------------------------------------------------------

    @property
    def composer(self) -> Composer:
        return self.query_one(Composer)

    def open_composer(self, due: str) -> None:
        self.composer.open(self.channel.name, due)

    def close_composer(self, *, clear: bool = True) -> None:
        self.composer.close(clear=clear)

    def on_composer_send(self, event: Composer.Send) -> None:
        """Hand the draft up; the app owns writes and the read-only guard."""
        event.stop()
        self.post_message(self.Send(self.channel.key, event.text))

    def on_composer_closed(self, event: Composer.Closed) -> None:
        event.stop()
        self.focus_timeline()


def _link_note(snapshot: Snapshot, now: datetime) -> list[str]:
    """What the transport marker is worth saying, if there is one.

    Silent when the link is keeping its cadence -- that is the ordinary case
    and the strip has better things to show. It speaks up when the sync is
    overdue, because then every other figure on this line is older than it
    looks.
    """
    transport = snapshot.transport
    if transport is None:
        return []
    health = snapshot.link_health(now)
    if health == "unknown":
        return ["[dim]never synced[/]"] if transport.synced_at is None else []
    if health == "fresh":
        return [f"[dim]⇅ {fmt.ago(transport.synced_at, now)}[/]"]
    age = transport.age(now)
    colour = "bold red" if health == "stale" else "yellow"
    return [f"[{colour}]⇅ no sync for {fmt.duration(age)}[/]" if age else f"[{colour}]⇅ no sync[/]"]
