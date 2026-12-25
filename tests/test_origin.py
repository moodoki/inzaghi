"""Entries a machine wrote are set aside, and say who wrote them."""

from __future__ import annotations

from datetime import datetime, timedelta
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


def names(found) -> set[str]:
    return {Path(p).name for p in found}


def receipt(root: Path) -> None:
    """A relay's receipt for your message, newer than the session's answer."""
    write(
        root / "notifications" / "2026-09-04_2359_ack_2026-09-04-heartbeat-relay.md",
        "# [ack] re: 2026-09-04-heartbeat.md\n\nDelivered.\n",
    )


def test_the_sessions_answer_outranks_a_later_receipt(channel_root):
    receipt(channel_root)
    (thread,) = Channel(root=channel_root, automated_writers=KNOWN).scan(now=NOW).threads
    assert thread.state == "acked"
    assert not thread.ack.path.name.endswith("-relay.md")


def test_a_receipt_alone_is_not_an_answer(channel_root):
    for path in (channel_root / "notifications").glob("*_ack_*.md"):
        path.unlink()
    receipt(channel_root)
    snap = Channel(root=channel_root, automated_writers=KNOWN).scan(now=NOW)
    (thread,) = snap.threads
    assert thread.ack is None and thread.state == "picked-up"
    assert snap.in_flight == [thread]


def test_an_unanswered_machine_message_is_not_waiting_on_anyone(channel_root):
    write(channel_root / "inbox" / "2026-09-04_233955_monitor-idle-check.md", "Idle?\n")
    snap = Channel(root=channel_root, automated_writers=KNOWN).scan(now=NOW)
    assert "monitor" in {t.writer for t in snap.threads}
    assert snap.in_flight == []


def test_every_ack_to_a_machine_is_set_aside(channel_root):
    busy(channel_root)
    notifications = channel_root / "notifications"
    cited = {
        # A second ack beside the one already there, citing the full path.
        "2026-09-04_2342_ack_quiet.md": "# [ack] re: inbox/done/2026-09-04_2340_2026-09-04_233955_monitor-idle-check.md\n",
        # Named in the text only.
        "2026-09-04_2343_ack_still-quiet.md": "# [ack] still quiet\n\nFor `2026-09-04_233955_monitor-idle-check.md`.\n",
        "2026-09-04_2344_ack_keyed.md": "---\nre: 2026-09-04_233955_monitor-idle-check.md\n---\n# [ack] keyed\n",
    }
    for name, text in cited.items():
        write(notifications / name, text)
    write(notifications / "2026-09-04_2345_ack_uncited.md", "# [ack] job 5430\n")
    snap = Channel(root=channel_root, automated_writers=KNOWN).scan(now=NOW)
    found = names(origin.automated(snap, KNOWN))
    assert set(cited) <= found
    # Nothing says what this one answers, and the time it landed is no evidence.
    assert "2026-09-04_2345_ack_uncited.md" not in found


def test_an_ack_naming_two_messages_is_not_assigned_to_either(channel_root):
    busy(channel_root)
    name = "2026-09-04_2346_ack_both.md"
    write(
        channel_root / "notifications" / name,
        "# [ack] both\n\n2026-09-04_233955_monitor-idle-check.md and 2026-09-04-heartbeat.md\n",
    )
    snap = Channel(root=channel_root, automated_writers=KNOWN).scan(now=NOW)
    assert name not in names(origin.automated(snap, KNOWN))


def test_your_message_about_a_machine_keeps_its_answer(channel_root):
    """The ack echoes the message's name, which is not a signature."""
    for slug in ("why-is-it-slow-monitor", "relay-is-down"):
        write(channel_root / "inbox" / "done" / f"2026-09-04_2350_{slug}.md", "---\nwriter: you\n---\nWhy?\n")
        write(channel_root / "notifications" / f"2026-09-04_2351_ack_{slug}.md", f"# [ack] re: {slug}.md\n")
    snap = Channel(root=channel_root, automated_writers=KNOWN).scan(now=NOW)
    assert all(t.state == "acked" for t in snap.threads)
    assert not names(origin.automated(snap, KNOWN))


async def test_an_edited_config_reaches_a_channel_already_open(channel_root):
    app = make_app(channel_root)
    async with app.run_test(size=(220, 50)) as pilot:
        await settle(app, pilot)
        app.config.automated_writers = origin.normalise(["other"])
        await app._sync_channels(app.config, app.config.discover(), set())
        assert app.channels[0].automated_writers == {"other"}


# -- repeated errors ------------------------------------------------------


def stuck(root: Path, *times: str, slug: str = "agent-waiting-relay", kind: str = "error") -> list[str]:
    """The same report at each of these times, oldest first."""
    made = []
    for time in times:
        name = f"2026-09-04_{time}_{kind}_{slug}.md"
        write(root / "notifications" / name, f"# [{kind}] the agent is waiting at a dialog\n")
        made.append(name)
    return made


def scan(root: Path):
    return Channel(root=root, automated_writers=KNOWN).scan(now=NOW)


def test_a_repeated_error_is_one_row_that_counts_them(channel_root):
    first, second, newest = stuck(channel_root, "2200", "2230", "2300")
    snap = scan(channel_root)
    repeats = origin.repeats(snap, KNOWN)
    assert {Path(k).name: Path(v).name for k, v in repeats.items()} == {first: newest, second: newest}
    rows = build_rows(snap, set(), NOW, origin.automated(snap, KNOWN), repeats)
    (row,) = [r for r in Filter().apply(rows) if r.kind == "error"]
    assert Path(row.key).name == newest and "×3" in row.label
    assert len([r for r in Filter(automated=True).apply(rows) if r.kind == "error"]) == 3


def test_the_same_error_hours_later_is_a_new_one(channel_root):
    assert origin.REPEAT_GAP < timedelta(hours=2)
    early, late = stuck(channel_root, "2000", "2200")
    assert not origin.repeats(scan(channel_root), KNOWN)


def test_different_errors_hard_stops_and_the_sessions_own_never_collapse(channel_root):
    stuck(channel_root, "2200", slug="agent-waiting-relay")
    stuck(channel_root, "2205", slug="agent-limited-relay")
    stuck(channel_root, "2210", "2215", slug="disk-filled")
    stuck(channel_root, "2220", "2225", slug="question-relay", kind="hard-stop")
    snap = scan(channel_root)
    assert not origin.repeats(snap, KNOWN)
    assert not names(origin.automated(snap, KNOWN))


async def test_only_the_first_report_alerts_and_the_newest_is_unread(channel_root, monkeypatch):
    shouted: list[str] = []
    monkeypatch.setattr(InzaghiApp, "_shout", lambda self, msg, severity="information": shouted.append(msg))
    app = make_app(channel_root)
    async with app.run_test(size=(220, 50)) as pilot:
        await settle(app, pilot)
        shouted.clear()
        for time in ("2200", "2210", "2220"):
            (newest,) = stuck(channel_root, time)
            app.rescan()
            await settle(app, pilot)
        assert len(shouted) == 1
        unread = names(app._unread_paths()[app.channels[0].key])
        assert [n for n in unread if "agent-waiting" in n] == [newest]


async def test_the_cursor_follows_a_repeat_without_reading_it(channel_root):
    (first,) = stuck(channel_root, "2300")
    app = make_app(channel_root)
    async with app.run_test(size=(220, 50)) as pilot:
        await settle(app, pilot)
        app.query_one("#tabs", TabbedContent).active = "ch0"
        await settle(app, pilot)
        pane = app.query_one(ChannelPane)
        timeline = pane.query_one(OptionList)
        timeline.focus()
        path = str(channel_root / "notifications" / first)
        timeline.highlighted = timeline.get_option_index(path)
        await settle(app, pilot)

        def unread() -> set[str]:
            return names(app._unread_paths()[app.channels[0].key])

        assert first not in unread()  # moving onto it read it
        for time in ("2310", "2320"):
            (newest,) = stuck(channel_root, time)
            app.rescan()
            await settle(app, pilot)
            await settle(app, pilot)
            assert Path(pane._selected).name == newest
            assert newest in unread()

        # Leaving and coming back is somebody at the keyboard.
        here = timeline.highlighted
        timeline.highlighted = 0
        await settle(app, pilot)
        timeline.highlighted = here
        await settle(app, pilot)
        assert newest not in unread()


def test_the_contract_asks_every_ack_to_name_its_message():
    from inzaghi.protocol import CHANNEL_README

    assert "\nre: 2026-09-05_1130_pause-gpu-jobs.md\n" in CHANNEL_README
    assert "not where a result goes" in CHANNEL_README
