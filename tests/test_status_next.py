"""STATUS.md's ``## Next (not blocked)``: the work a session can do without you."""

from __future__ import annotations

from pathlib import Path

from textual.widgets import Static, TabbedContent

from conftest import NOW, write
from inzaghi import parse
from inzaghi.channel import Channel
from inzaghi.model import Doc, Status
from inzaghi.protocol import CHANNEL_README
from inzaghi.ui import overview
from inzaghi.ui.channel_view import ChannelPane
from test_ui import make_app, settle


def status(text: str) -> Status:
    meta, body = parse.split_front_matter(text)
    return Status.from_doc(Doc(Path("STATUS.md"), text, meta, body, 0.0, len(text)))


def test_one_task_per_line_most_important_first():
    s = status(
        "# s\n\n## Waiting on you\nNothing.\n\n"
        "## Next (not blocked)\n\n- rebase the branch\n- write the tests\n\n## Recent\n\n- old\n"
    )
    assert s.next == ("rebase the branch", "write the tests")


def test_numbered_items_and_a_wrapped_line():
    s = status("## Next (not blocked)\n\n1. read the key\n   and show it\n2) second\nthird\n")
    assert s.next == ("read the key and show it", "second", "third")


def test_nothing_is_no_items():
    assert status("## Next (not blocked)\n\nNothing.\n").next == ()
    assert status("## Next (not blocked)\n\n").next == ()


def test_a_plain_next_heading_is_not_the_list():
    """``## Next`` predates the contract and holds whatever a session put
    there, blocked or not. Read as this list it would announce work that is
    waiting on someone."""
    assert status("## Next\n\n- wait for the licence decision\n").next == ()


def test_the_heading_is_matched_loosely_on_case_and_spacing():
    assert status("### next ( Not Blocked )\n\n- go\n").next == ("go",)


def test_the_contract_asks_for_it():
    assert "## Next (not blocked)" in CHANNEL_README


def test_the_overview_flags_a_channel_with_unblocked_work(channel_root):
    channel = Channel(root=channel_root)
    plain = overview._row(channel, channel.scan(now=NOW), set(), NOW)[4].plain
    assert ">" not in plain

    write(
        channel_root / "notifications" / "STATUS.md",
        "# northwind\n\n## Waiting on you\nNothing.\n\n## Next (not blocked)\n\n- tidy up\n",
    )
    flags = overview._row(channel, channel.scan(now=NOW), set(), NOW)[4]
    assert flags.plain.endswith(">")


async def test_the_strip_shows_the_first_task(channel_root):
    write(
        channel_root / "notifications" / "STATUS.md",
        "# northwind\n\n## Waiting on you\nNothing.\n\n"
        "## Next (not blocked)\n\n- rebase the branch\n- write the tests\n",
    )
    app = make_app(channel_root)
    async with app.run_test(size=(220, 50)) as pilot:
        await settle(app, pilot)
        app.query_one("#tabs", TabbedContent).active = "ch0"
        await pilot.pause()
        await settle(app, pilot)
        strip = app.query_one(ChannelPane).query_one("#strip", Static)
        assert "next, not blocked: rebase the branch (+1 more)" in strip.visual.plain
