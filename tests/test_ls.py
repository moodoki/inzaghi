"""`inz ls` lists every channel, whatever state its heartbeat is in."""

from __future__ import annotations

from datetime import datetime
from typing import get_args

from conftest import TZ, write
from inzaghi import cli
from inzaghi.config import ChannelSpec, Config
from inzaghi.model import Health


def test_every_health_has_a_mark():
    assert set(cli.HEALTH_MARK) == set(get_args(Health))


def test_a_paused_channel_does_not_end_the_listing(channel_root, tmp_path, monkeypatch, capsys):
    paused = tmp_path / "paused"
    write(
        paused / "notifications" / "HEARTBEAT.md",
        "---\npaused_until: 2099-01-01T00:00:00+08:00\n---\n# heartbeat\n\n"
        "- **updated:** 2026-09-05T05:57:46+08:00\n"
        "- **next update expected by:** 2026-09-05T06:27:46+08:00\n"
        "- **state:** usage limit reached\n",
    )
    (paused / "inbox" / "done").mkdir(parents=True)
    config = Config(
        channels=[
            ChannelSpec(path=paused, name="first-paused"),
            ChannelSpec(path=channel_root, name="second"),
        ]
    )
    monkeypatch.setattr(cli, "datetime", _Clock)
    assert cli._cmd_ls(None, config) == 0
    out = capsys.readouterr().out
    assert "first-paused" in out and "second" in out
    assert out.splitlines()[0].startswith(cli.HEALTH_MARK["paused"])


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 9, 5, 6, 0, tzinfo=TZ)
