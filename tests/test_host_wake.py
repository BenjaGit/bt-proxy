"""host-wake must wake a silent host, and only when the silence is the host's own.

Run: uv run --with pytest python -m pytest tests/
"""

import importlib.util
import pathlib

import pytest

SPEC = importlib.util.spec_from_file_location(
    "host_wake", pathlib.Path(__file__).parent.parent / "deploy" / "host-wake.py")
hw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hw)

HOST, GW, MAC = "192.0.2.2", "192.0.2.1", "02:00:00:00:00:01"


class FakeLink:
    def __init__(self):
        self.up = {HOST, GW}
        self.broken = False
        self.woken = []

    def answers(self, ip):
        if self.broken:
            raise OSError("Network is down")
        return ip in self.up

    def wake(self, mac):
        self.woken.append(mac)


class Rig:
    def __init__(self):
        self.link, self.now, self.pause = FakeLink(), 0, 0
        self.w = hw.Watcher(self.link, HOST, MAC, GW, clock=lambda: self.now, paused=lambda: self.pause)

    def minutes(self, n):
        for _ in range(n):
            self.w.check()
            self.now += 60


@pytest.fixture
def rig():
    return Rig()


def test_a_host_that_answers_is_left_alone(rig):
    rig.minutes(60)
    assert rig.link.woken == []


def test_a_short_silence_such_as_a_reboot_does_not_wake(rig):
    rig.link.up.discard(HOST)
    rig.minutes(5)
    rig.link.up.add(HOST)
    rig.minutes(10)
    assert rig.link.woken == []


def test_wakes_after_five_minutes_and_then_every_five(rig):
    rig.link.up.discard(HOST)
    rig.minutes(6)
    assert rig.link.woken == [MAC]
    rig.minutes(4)
    assert len(rig.link.woken) == 1
    rig.minutes(1)
    assert len(rig.link.woken) == 2


def test_gives_up_after_six_and_starts_over_once_the_host_was_back(rig, capsys):
    rig.link.up.discard(HOST)
    rig.minutes(240)
    assert len(rig.link.woken) == 6
    assert capsys.readouterr().out.count("GAVE UP") == 1
    rig.link.up.add(HOST)
    rig.minutes(1)
    rig.link.up.discard(HOST)
    rig.minutes(6)
    assert len(rig.link.woken) == 7


@pytest.mark.parametrize("fault", ["gateway", "interface"])
def test_a_fault_on_our_own_side_never_wakes(rig, fault):
    rig.link.up.clear()
    rig.link.broken = fault == "interface"
    rig.minutes(30)
    assert rig.link.woken == []
    # The host's silence is counted from when we could see again.
    rig.link.broken = False
    rig.link.up.add(GW)
    rig.minutes(5)
    assert rig.link.woken == []
    rig.minutes(1)
    assert rig.link.woken == [MAC]


def test_pause_holds_the_wake_until_it_ends(rig):
    rig.link.up.discard(HOST)
    rig.pause = 1
    rig.minutes(30)
    assert rig.link.woken == []
    rig.pause = 0
    rig.minutes(1)
    assert rig.link.woken == [MAC]


def test_pause_file_expires(tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "PAUSE_FILE", str(tmp_path / "pause"))
    assert hw.paused_until() == 0
    assert hw.main(["pause", "10"]) == 0
    until = hw.paused_until()
    assert until and hw.paused_until(now=until + 1) == 0
    assert hw.main(["resume"]) == 0
    assert hw.paused_until() == 0


def test_frames():
    own = hw.mac_bytes("02:00:00:00:00:aa")
    magic = hw.magic_frame(own, hw.mac_bytes(MAC))
    assert magic[:14] == b"\xff" * 6 + own + b"\x08\x42"
    assert magic[14:] == b"\xff" * 6 + hw.mac_bytes(MAC) * 16
    probe = hw.arp_probe(own, HOST)
    assert len(probe) == 42 and probe[28:32] == bytes(4)
    assert not hw.is_reply_from(probe, HOST)
    with pytest.raises(ValueError):
        hw.mac_bytes("02:00")
