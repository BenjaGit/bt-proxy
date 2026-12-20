"""Links BlueZ or the kernel hold, but the proxy does not track, are closed.

Seen 19/12-2026 on bt-proxy-1: a connect to a Danfoss eTRV timed out, the
proxy cancelled it, and the controller had already set the link up (dmesg
"hci0: Opcode 0x200e failed: -16", LE Create Connection Cancel refused). Nobody
owned the link, the idle close only covers tracked links, and the thermostat
sat "connected" (constant red light, no advertisements) for 31 hours. Between
19/11 and 19/12 that happened seven times on the four Pis.

Run: uv run --with pytest python -m pytest tests/
"""

import asyncio
import logging
import struct

import pytest

import bt_proxy.ble_manager as ble_manager
from bt_proxy import proto

MAC = "00:04:2F:0F:13:1A"
ADDRESS = proto.mac_to_int(MAC)
# conftest.py swaps this out for every test; keep the real one to test it.
REAL_BLUEZ_CONNECTED = ble_manager.BLEManager._bluez_connected


class FakeClient:
    """Stands in for BleakClient; connect() follows the shared script."""

    script: list[str] = []
    instances: list["FakeClient"] = []

    def __init__(self, target, disconnected_callback=None, timeout=None):
        self._callback = disconnected_callback
        self.is_connected = False
        FakeClient.instances.append(self)

    async def connect(self):
        step = FakeClient.script.pop(0) if FakeClient.script else "ok"
        if step == "hang":
            await asyncio.Event().wait()
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False


class FakeLinks:
    """What BlueZ and the kernel report as connected, and what gets closed."""

    def __init__(self):
        self.bluez: set[str] = set()
        self.kernel: dict[str, int] = {}
        self.bluez_disconnects: list[str] = []
        self.hci_disconnects: list[int] = []
        # Whether a BlueZ disconnect takes the link down in the kernel too.
        self.bluez_disconnect_works = True

    async def bluez_connected(self):
        return set(self.bluez)

    def kernel_links(self):
        return dict(self.kernel)

    async def clear_state(self, mac):
        self.bluez_disconnects.append(mac)
        self.bluez.discard(mac)
        if self.bluez_disconnect_works:
            self.kernel.pop(mac, None)

    def hci_disconnect(self, handle):
        self.hci_disconnects.append(handle)
        for mac, h in list(self.kernel.items()):
            if h == handle:
                del self.kernel[mac]


@pytest.fixture
def links(monkeypatch):
    fake = FakeLinks()
    FakeClient.script = []
    FakeClient.instances = []
    monkeypatch.setattr(ble_manager, "BleakClient", FakeClient)
    monkeypatch.setattr(ble_manager, "UNTRACKED_RECHECK_DELAY", 0.01)
    monkeypatch.setattr(ble_manager, "UNTRACKED_SETTLE", 0.01)
    monkeypatch.setattr(ble_manager.BLEManager, "_bluez_connected", fake.bluez_connected)
    monkeypatch.setattr(ble_manager.BLEManager, "_kernel_links", fake.kernel_links)
    monkeypatch.setattr(ble_manager.BLEManager, "_bluez_clear_state", fake.clear_state)
    monkeypatch.setattr(ble_manager.BLEManager, "_hci_disconnect", fake.hci_disconnect)
    return fake


def make_manager(**kwargs):
    kwargs.setdefault("idle_timeout", 0)
    mgr = ble_manager.BLEManager(**kwargs)
    mgr.told = []
    mgr.set_callbacks(
        on_advertisement=lambda *a: None,
        on_disconnect=mgr.told.append,
        on_notify=lambda *a: None,
    )
    return mgr


def test_link_left_by_a_timed_out_connect_is_closed(links, caplog):
    # The 19/12 case: the connect times out, and the link comes up anyway.
    async def run():
        mgr = make_manager(connect_timeout=0.05, untracked_interval=60)
        FakeClient.script = ["hang"]
        ok, _mtu, _err = await mgr.connect_device(ADDRESS)
        assert not ok
        links.bluez.add(MAC)
        links.kernel[MAC] = 64
        await asyncio.sleep(0.2)
        assert links.bluez_disconnects == [MAC]
        assert links.kernel == {}
        # The client asked for nothing and is told nothing.
        assert mgr.told == []
        await mgr.cleanup()

    with caplog.at_level(logging.WARNING):
        asyncio.run(run())
    assert f"Closing untracked link {MAC}" in caplog.text


def test_failed_connect_with_no_link_left_closes_nothing(links):
    async def run():
        mgr = make_manager(connect_timeout=0.05, untracked_interval=60)
        FakeClient.script = ["hang"]
        assert not (await mgr.connect_device(ADDRESS))[0]
        await asyncio.sleep(0.1)
        assert links.bluez_disconnects == []
        await mgr.cleanup()

    asyncio.run(run())


def test_retry_that_is_connecting_is_left_alone(links):
    # Home Assistant retries a failed connect at once; the new attempt owns
    # the address by the time the check runs.
    async def run():
        mgr = make_manager(connect_timeout=0.05, untracked_interval=60)
        FakeClient.script = ["hang"]
        assert not (await mgr.connect_device(ADDRESS))[0]
        links.bluez.add(MAC)
        mgr._connecting.add(ADDRESS)
        await asyncio.sleep(0.1)
        assert links.bluez_disconnects == []
        mgr._connecting.discard(ADDRESS)
        await mgr.cleanup()

    asyncio.run(run())


def test_sweep_closes_an_untracked_link_after_the_grace_period(links, monkeypatch):
    monkeypatch.setattr(ble_manager, "UNTRACKED_GRACE", 0.1)

    async def run():
        mgr = make_manager(untracked_interval=0.02)
        links.kernel[MAC] = 64
        mgr._ensure_untracked_watchdog()
        await asyncio.sleep(0.05)
        assert links.bluez_disconnects == []  # seen, but not for long enough
        await asyncio.sleep(0.2)
        assert links.bluez_disconnects == [MAC]
        await mgr.cleanup()

    asyncio.run(run())


def test_sweep_leaves_a_link_the_client_uses(links, monkeypatch):
    monkeypatch.setattr(ble_manager, "UNTRACKED_GRACE", 0.02)

    async def run():
        mgr = make_manager(untracked_interval=0.01)
        assert (await mgr.connect_device(ADDRESS))[0]
        links.bluez.add(MAC)
        links.kernel[MAC] = 64
        await asyncio.sleep(0.2)
        assert links.bluez_disconnects == []
        assert mgr.get_connection(ADDRESS) is not None
        await mgr.cleanup()

    asyncio.run(run())


def test_sweep_leaves_a_link_being_connected(links, monkeypatch):
    monkeypatch.setattr(ble_manager, "UNTRACKED_GRACE", 0.02)

    async def run():
        mgr = make_manager(untracked_interval=0.01, connect_timeout=0.3)
        FakeClient.script = ["hang"]
        connecting = asyncio.ensure_future(mgr.connect_device(ADDRESS))
        await asyncio.sleep(0.02)
        links.kernel[MAC] = 64  # the controller has the link, connect() not done
        await asyncio.sleep(0.15)
        assert links.bluez_disconnects == []
        links.kernel.clear()
        await connecting
        await mgr.cleanup()

    asyncio.run(run())


def test_link_bluez_does_not_drop_is_closed_in_the_kernel(links, monkeypatch):
    # BlueZ may not count the link as its own (Connected=false) while the
    # kernel still has it up; then only an HCI Disconnect takes it down.
    monkeypatch.setattr(ble_manager, "UNTRACKED_GRACE", 0)

    async def run():
        mgr = make_manager(untracked_interval=0.01)
        links.bluez_disconnect_works = False
        links.kernel[MAC] = 3840
        mgr._ensure_untracked_watchdog()
        await asyncio.sleep(0.1)
        assert links.bluez_disconnects[:1] == [MAC]
        assert links.hci_disconnects[:1] == [3840]
        assert links.kernel == {}
        await mgr.cleanup()

    asyncio.run(run())


def test_zero_turns_the_sweep_off(links):
    async def run():
        mgr = make_manager(untracked_interval=0)
        links.kernel[MAC] = 64
        mgr._ensure_untracked_watchdog()
        assert mgr._untracked_task is None
        await mgr.cleanup()

    asyncio.run(run())


def test_bluez_connected_reads_bleaks_mirror(monkeypatch):
    class FakeBlueZManager:
        _properties = {
            "/org/bluez/hci0": {"org.bluez.Adapter1": {"Address": "B8:27:EB:00:00:01"}},
            "/org/bluez/hci0/dev_00_04_2F_0F_13_1A": {
                "org.bluez.Device1": {"Address": "00:04:2F:0F:13:1A", "Connected": True}
            },
            "/org/bluez/hci0/dev_00_04_2F_95_32_99": {
                "org.bluez.Device1": {"Address": "00:04:2F:95:32:99", "Connected": False}
            },
            "/org/bluez/hci1/dev_00_04_2F_B2_AB_A2": {
                "org.bluez.Device1": {"Address": "00:04:2F:B2:AB:A2", "Connected": True}
            },
        }

    async def fake_get():
        return FakeBlueZManager()

    monkeypatch.setattr(ble_manager, "get_global_bluez_manager", fake_get)
    mgr = ble_manager.BLEManager(adapter="hci0")
    assert asyncio.run(REAL_BLUEZ_CONNECTED(mgr)) == {"00:04:2F:0F:13:1A"}


def test_kernel_connection_list_is_parsed():
    def info(handle, mac, link_type, state):
        addr = bytes(reversed(bytes.fromhex(mac.replace(":", ""))))
        return struct.pack("=H6sBBHI", handle, addr, link_type, 1, state, 0)

    buf = struct.pack("=HH", 0, 3) + b"".join(
        [
            info(64, "00:04:2F:95:32:99", 0x80, 1),  # LE, connected
            info(3840, "00:04:2F:B2:AB:A2", 0x80, 5),  # LE, still connecting
            info(11, "AA:BB:CC:DD:EE:FF", 0x01, 1),  # BR/EDR
        ]
    )
    assert ble_manager._parse_conn_list(buf) == {"00:04:2F:95:32:99": 64}
