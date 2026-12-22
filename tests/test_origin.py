"""Entries a machine wrote are set aside, and say who wrote them."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from textual.widgets import OptionList, Static, TabbedContent

from conftest import NOW, TZ, write
from inzaghi import origin, parse
from inzaghi.channel import Channel
from inzaghi.config import Config, ChannelSpec
from inzaghi.model import Doc
from inzaghi.ui.app import InzaghiApp
from inzaghi.ui.channel_view import ChannelPane
from inzaghi.ui.rows import Filter, build_rows, filter_bar
from test_ui import settle

KNOWN = origin.normalise(["relay", "monitor"])


def doc(text: str, name: str = "x.md") -> Doc:
    meta, body = parse.split_front_matter(text)
    return Doc(Path(name), text, meta, body, 0.0, len(text))


def test_front_matter_names_the_writer():
    assert origin.writer(doc("---\nwriter: watchdog\n---\n# hi\n"), "anything", KNOWN) == "watchdog"


def test_the_agent_is_not_a_machine():
    assert origin.writer(doc("---\nwriter: agent\n---\n"), "relay-x", KNOWN) is None


def test_a_known_name_at_either_end_of_the_slug():
    assert origin.writer(doc("# x"), "message-relay", KNOWN) == "relay"
    assert origin.writer(doc("# x"), "monitor-idle-check", KNOWN) == "monitor"
    # A stamp with seconds is left on the slug; its digits are nobody's name.
    assert origin.writer(doc("# x"), "161618_monitor-idle-check", KNOWN) == "monitor"


def test_a_name_in_the_middle_is_a_mention_not_a_writer():
    assert origin.writer(doc("# x"), "ask-the-monitor-about-it", KNOWN) is None


def test_nothing_configured_sets_nothing_aside():
    assert origin.writer(doc("# x"), "message-relay", frozenset()) is None


def busy(root: Path) -> Path:
    """The fixture channel, plus what a relay and a monitor leave behind."""
    notifications = root / "notifications"
    write(
        notifications / "2026-09-04_2305_ack_2026-09-04-heartbeat-relay.md",
        "# [ack] re: 2026-09-04-heartbeat.md\n\nDelivered.\n",
    )
    write(
        notifications / "2026-09-04_2330_error_agent-waiting-relay.md",
        "# [error] the agent is waiting at a dialog\n",
    )
    write(
        root / "inbox" / "done" / "2026-09-04_2340_2026-09-04_233955_monitor-idle-check.md",
        "From the monitor: this session looks idle.\n",
        mtime=datetime(2026, 9, 4, 23, 39, tzinfo=TZ),
    )
    write(
        notifications / "2026-09-04_2341_ack_2026-09-04-233955-monitor-idle-check.md",
        "# [ack] re: 2026-09-04_233955_monitor-idle-check.md\n\nNothing to do.\n",
    )
    return root


def test_receipts_messages_and_their_acks_are_set_aside_but_errors_are_not(channel_root):
    snap = Channel(root=busy(channel_root)).scan(now=NOW)
    found = {Path(p).name: w for p, w in origin.automated(snap, KNOWN).items()}
    assert found["2026-09-04_2305_ack_2026-09-04-heartbeat-relay.md"] == "relay"
    assert found["2026-09-04_2340_2026-09-04_233955_monitor-idle-check.md"] == "monitor"
    assert found["2026-09-04_2341_ack_2026-09-04-233955-monitor-idle-check.md"] == "monitor"
    assert "2026-09-04_2330_error_agent-waiting-relay.md" not in found
    # What the session and you said to each other stays.
    assert "2026-09-04_2325_milestone_shard-2-reindexed.md" not in found
    assert "2026-09-04_2304_2026-09-04-heartbeat.md" not in found


def test_the_filter_hides_them_until_asked_and_says_how_many(channel_root):
    snap = Channel(root=busy(channel_root)).scan(now=NOW)
    rows = build_rows(snap, set(), NOW, origin.automated(snap, KNOWN))
    shown = Filter().apply(rows)
    every = Filter(automated=True).apply(rows)
    assert len(every) - len(shown) == 3
    assert not any(row.automated for row in shown)
    assert "3 automated hidden" in filter_bar(shown, Filter(), 3)
    # The monitor's message says it came from the monitor, not from you.
    message = next(row for row in every if row.automated == "monitor" and row.kind == "message")
    assert "monitor" in message.label and "you" not in message.label


def make_app(root: Path) -> InzaghiApp:
    config = Config(channels=[ChannelSpec(path=root, name=root.name)])
    config.automated_writers = KNOWN
    return InzaghiApp(config)


async def test_A_shows_them_and_esc_does_not_hide_them_again(channel_root):
    app = make_app(busy(channel_root))
    async with app.run_test(size=(220, 50)) as pilot:
        await settle(app, pilot)
        app.query_one("#tabs", TabbedContent).active = "ch0"
        await pilot.pause()
        await settle(app, pilot)
        pane = app.query_one(ChannelPane)
        timeline = pane.query_one(OptionList)
        before = timeline.option_count
        assert "automated hidden" in pane.query_one("#filterbar", Static).visual.plain

        timeline.focus()
        await pilot.press("A")
        await pilot.pause()
        assert timeline.option_count == before + 3
        assert "+automated" in pane.query_one("#filterbar", Static).visual.plain

        await pilot.press("escape")
        await pilot.pause()
        assert timeline.option_count == before + 3


async def test_they_are_never_unread(channel_root):
    app = make_app(busy(channel_root))
    async with app.run_test(size=(220, 50)) as pilot:
        await settle(app, pilot)
        unread = {Path(p).name for p in app._unread_paths()[app.channels[0].key]}
        assert "2026-09-04_2305_ack_2026-09-04-heartbeat-relay.md" not in unread
        assert "2026-09-04_2330_error_agent-waiting-relay.md" in unread
