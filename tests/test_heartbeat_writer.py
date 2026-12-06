"""HEARTBEAT.md says what wrote it, and the channel's top line says so too."""

from __future__ import annotations

from pathlib import Path

from textual.widgets import Static, TabbedContent

from conftest import write
from inzaghi import parse
from inzaghi.model import Doc, Heartbeat
from inzaghi.protocol import CHANNEL_README
from inzaghi.ui.channel_view import ChannelPane
from test_ui import make_app, settle


def heartbeat(text: str) -> Heartbeat:
    meta, body = parse.split_front_matter(text)
    return Heartbeat.from_doc(Doc(Path("HEARTBEAT.md"), text, meta, body, 0.0, len(text)))


def test_front_matter_names_the_writer():
    assert heartbeat("---\nts: 2026-09-05T06:00:00+08:00\nwriter: watchdog\n---\n").writer == "watchdog"


def test_a_bullet_says_the_same_thing():
    assert heartbeat("# h\n\n- **writer:** `systemd timer`\n").writer == "systemd timer"


def test_no_writer_is_none():
    assert heartbeat("# h\n\n- **updated:** 2026-09-05T06:00:00+08:00\n").writer is None


def test_the_contract_advertises_it():
    assert "`writer:`" in CHANNEL_README


async def test_the_strip_says_who_wrote_the_heartbeat(channel_root):
    path = channel_root / "notifications" / "HEARTBEAT.md"
    write(path, path.read_text() + "- **writer:** watchdog\n")
    app = make_app(channel_root)
    async with app.run_test(size=(220, 50)) as pilot:
        await settle(app, pilot)
        app.query_one("#tabs", TabbedContent).active = "ch0"
        await pilot.pause()
        await settle(app, pilot)
        strip = app.query_one(ChannelPane).query_one("#strip", Static)
        assert "ago from watchdog" in strip.visual.plain
