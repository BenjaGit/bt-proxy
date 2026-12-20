"""BLE manager using bleak for scanning and GATT connections."""

from __future__ import annotations

import asyncio
import fcntl
import logging
import socket
import struct
import time
from typing import Any, Callable

from bleak import BleakClient, BleakScanner
from bleak.assigned_numbers import AdvertisementDataType
from bleak.exc import BleakError
from bleak.backends.bluezdbus.manager import get_global_bluez_manager
from bleak.backends.bluezdbus.version import _get_bluetoothctl_version

try:  # bleak >= 2.0: typed "Bluetooth not available" exception + reason enum
    from bleak.exc import (
        BleakBluetoothNotAvailableError,
        BleakBluetoothNotAvailableReason,
    )
except ImportError:  # pragma: no cover - older bleak
    BleakBluetoothNotAvailableError = None  # type: ignore[assignment,misc]
    BleakBluetoothNotAvailableReason = None  # type: ignore[assignment,misc]
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

try:  # bleak >= 1.0 exposes these from bleak.args.bluez
    from bleak.args.bluez import BlueZScannerArgs, OrPattern
except ImportError:  # pragma: no cover - older bleak layout
    from bleak.backends.bluezdbus.scanner import BlueZScannerArgs  # type: ignore
    from bleak.backends.bluezdbus.advertisement_monitor import (  # type: ignore
        OrPattern,
    )

from . import proto

logger = logging.getLogger(__name__)

# Default MTU for BLE connections
DEFAULT_MTU = 23
MTU_ACQUIRE_TIMEOUT = 3.0

# Time budget for one connect request, including the retries after a dropped
# link (below). A successful connect to a Danfoss eTRV takes 9-12 s (median)
# and up to 14 s for nine in ten, so the earlier 15 s cut off attempts that
# were about to succeed and left no room for a second try.
#
# The client must wait longer than this for the answer. aioesphomeapi waits
# 20 s by default; danfoss_eco v1.3.0+benjagit.15 waits 40 s. The worst case
# here is CONNECT_TIMEOUT + CONNECT_CLEANUP_TIMEOUT (a failed attempt) or
# CONNECT_TIMEOUT + MTU_ACQUIRE_TIMEOUT (a success at the last moment). A
# client that gives up earlier asks for a disconnect, which is carried out as
# soon as the connect is done. --connect-timeout / BT_PROXY_CONNECT_TIMEOUT
# overrides it.
CONNECT_TIMEOUT = 30.0
# Tearing down a failed attempt must not stretch the answer much further.
CONNECT_CLEANUP_TIMEOUT = 5.0
CONNECT_RETRY_DELAY = 2.0
CONNECT_MAX_RETRIES = 1

# A link that comes up and drops before connect() returns (HCI 0x3E, "connection
# failed to be established": the peripheral never answered the first connection
# events) would leave connect() waiting out CONNECT_TIMEOUT. Seen with Danfoss
# eTRVs, typically 7 or 11 s into the attempt, and they often answer a fresh
# attempt a few seconds later. Such attempts are retried here at once, within
# the CONNECT_TIMEOUT budget of the one request, instead of failing it. An
# attempt waits for an advertisement to connect on (an eTRV advertises about
# every 4 s, sometimes only every 8 s) and then needs about 5.5 s for service
# discovery, which BleakClient.connect() includes. A retry started with less
# than that left gets cut off mid-discovery: it wakes the valve for nothing and
# answers Home Assistant later than failing at once would.
DROP_RETRY_DELAY = 0.5
DROP_RETRY_MIN_REMAINING = 10.0

# "device ... not found" means BlueZ has no object for the device right now. It
# drops a device it has not had a report from for a while (TemporaryTimeout,
# 30 s by default), and the controller reports a known advertiser only now and
# then, so this also hits devices in good range: seen on a thermostat at
# -60 dBm that connected fine a minute earlier. The next reported advertisement
# brings the device back, so wait for that (within the request's budget)
# instead of failing the request. Covers three advertising intervals and one
# restart of the kernel's scan cycle.
ADVERT_WAIT_MAX = 12.0

# Per-device connect-failure backoff. Home Assistant retries failed connections
# aggressively; without a brake we relay every retry straight to BlueZ and the
# controller, and that churn can tip a flaky single-radio adapter over the edge
# (it's what triggered a bluetoothd wedge in testing). Each consecutive failure
# pushes the next allowed attempt out (linear, capped); a success clears it.
CONNECT_FAIL_BACKOFF_STEP = 5.0
CONNECT_FAIL_BACKOFF_MAX = 60.0
# A connect that "succeeds" instantly but isn't really connected (a phantom
# connection — BlueZ returns success yet the link is dead, MTU acquire reports
# "Not connected"), or D-Bus calls returning NoReply, means bluetoothd itself
# is wedged. The proxy can't fix that (it's a host daemon), so we back off hard
# and log how to recover rather than flapping every reconnect.
DAEMON_WEDGE_BACKOFF = 120.0

# A link nobody talks to is closed after this long. Home Assistant drops a
# connect it has given up on (cancelled on its side) without sending a
# disconnect, so the link the proxy still brings up would otherwise stay up for
# good: the peripheral stops advertising and the slot is never freed. Links
# with a notification subscription are left alone - silence is normal there.
IDLE_DISCONNECT_TIMEOUT = 60.0
IDLE_CHECK_INTERVAL = 5.0
IDLE_DISCONNECT_WAIT = 10.0

# A link BlueZ or the kernel holds, but the proxy does not track, is closed.
# Seen 19/12-2026: a connect timed out, the proxy cancelled it, and the
# controller had set the link up already (dmesg "hci0: Opcode 0x200e failed:
# -16", LE Create Connection Cancel refused). Nobody owned the link, so the
# idle close above never saw it, and a Danfoss eTRV sat "connected" without
# advertising for 31 hours. Two checks:
# - a few seconds after every failed connect, for that address;
# - a sweep every UNTRACKED_CHECK_INTERVAL seconds over every connected
#   device, which closes links that have been untracked for UNTRACKED_GRACE
#   (a link the proxy is releasing itself is untracked for a moment).
# Both read state the proxy already has (bleak's mirror of BlueZ) or one ioctl,
# so they are cheap at one connect a minute per thermostat. Links the proxy is
# connecting or holds for the client are never touched.
UNTRACKED_CHECK_INTERVAL = 30.0
UNTRACKED_GRACE = 10.0
UNTRACKED_RECHECK_DELAY = 3.0
# Time BlueZ gets to take the link down before the kernel is asked directly.
UNTRACKED_SETTLE = 2.0

# Linux HCI ioctl and constants (include/net/bluetooth/hci.h, hci_core.h).
HCIGETCONNLIST = 0x800448D4  # _IOR('H', 212, int)
HCI_MAX_CONN_LIST = 32
HCI_CONN_INFO = struct.Struct("=H6sBBHI")  # handle, bdaddr, type, out, state, link_mode
HCI_LE_LINK = 0x80
HCI_STATE_CONNECTED = 1  # BT_CONNECTED; 5 (BT_CONNECT) is a connect in flight
HCI_DISCONNECT = struct.Struct("<BHBHB")  # packet type, opcode, length, handle, reason
HCI_COMMAND_PKT = 0x01
HCI_OP_DISCONNECT = 0x0406
HCI_REASON_REMOTE_USER_TERMINATED = 0x13

# Scanner start can fail transiently — most commonly BlueZ "InProgress" when a
# previous discovery session hasn't been fully torn down yet. We make a few
# gentle attempts, releasing the stale session between them, rather than either
# crashing (a supervisor restart-loop hammers a flaky adapter) or retrying in a
# tight loop. A persistent failure usually means the controller is wedged at the
# HCI level (dmesg "hci0: Opcode 0x200c failed"), which only an adapter reset
# clears — so we stop and report FAILED instead of flooding it with more scan
# commands.
SCAN_START_MAX_RETRIES = 3
SCAN_START_RETRY_DELAY = 2.0
# While the scanner is down we re-arm it on a slow, single-attempt cadence so it
# self-heals from a transient failure (or a manual adapter reset) without
# hammering the controller.
SCAN_REARM_INTERVAL = 60.0

# Passive scanning via the BlueZ AdvertisementMonitor1 D-Bus interface needs
# BlueZ >= 5.56 (and the daemon started with --experimental). On older BlueZ
# we must not even attempt it. See:
# https://github.com/hbldh/bleak/commit/2d70d1c0727b1319d57effac36c70c1c891e51e9
PASSIVE_MIN_BLUEZ_VERSION = (5, 56)

# BlueZ passive scanning requires "or_patterns"; without them bleak raises.
# Matching the advertising FLAGS field (LE General / Limited Discoverable)
# captures effectively all connectable advertisements, mirroring what Home
# Assistant's own habluetooth passive scanner uses.
PASSIVE_SCAN_OR_PATTERNS = [
    OrPattern(0, AdvertisementDataType.FLAGS, b"\x06"),
    OrPattern(0, AdvertisementDataType.FLAGS, b"\x1a"),
]


def _is_link_dead_error(error: Exception) -> bool:
    """Whether an exception means the BLE link is actually dead.

    Distinguishes a real disconnect / wedged-daemon condition from a benign
    transient: "Not connected" and D-Bus "NoReply" mean the link is gone (or
    bluetoothd is wedged holding stale state), as opposed to e.g. a slow MTU
    negotiation that shouldn't fail an otherwise good connection.
    """
    err = str(error)
    return "Not connected" in err or "NoReply" in err


def _adapter_powered_off_error(error: Exception) -> bool:
    """Whether a scanner-start error means the adapter is powered off.

    Most likely case is that the adapter is rfkill-(soft)blocked, or just
    powered down.

    """
    return (
        BleakBluetoothNotAvailableError is not None
        and isinstance(error, BleakBluetoothNotAvailableError)
        and error.reason == BleakBluetoothNotAvailableReason.POWERED_OFF
    )


def _is_daemon_wedge_error(error: Exception | None) -> bool:
    """Whether a connect failure looks like a wedged bluetoothd daemon.

    The tells are a phantom connection (BlueZ claims success but the link is
    dead) or D-Bus calls timing out with NoReply — neither is fixable from the
    proxy, so we treat them specially (hard backoff + a recovery hint).
    """
    if error is None:
        return False
    err = str(error)
    return "phantom" in err or "NoReply" in err or "Not connected" in err


def _parse_conn_list(buf: bytes) -> dict[str, int]:
    """MAC -> handle of the established LE links in a HCIGETCONNLIST reply."""
    _dev_id, count = struct.unpack_from("=HH", buf)
    links: dict[str, int] = {}
    for i in range(count):
        handle, bdaddr, link_type, _out, state, _mode = HCI_CONN_INFO.unpack_from(
            buf, 4 + i * HCI_CONN_INFO.size
        )
        if link_type == HCI_LE_LINK and state == HCI_STATE_CONNECTED:
            links[":".join(f"{b:02X}" for b in reversed(bdaddr))] = handle
    return links


class LinkDroppedWhileConnecting(BleakError):
    """The link came up and went down again before connect() returned."""


class BLEConnection:
    """Manages a single active BLE GATT connection."""

    def __init__(
        self,
        address: int,
        on_disconnect: Callable[[BLEConnection], None],
        on_notify: Callable[[int, int, bytes], None],
    ):
        self.address = address
        self.mac = proto.int_to_mac(address)
        self.client: BleakClient | None = None
        self._mtu_size = DEFAULT_MTU
        self._on_disconnect = on_disconnect
        self._on_notify = on_notify
        self._notify_handles: set[int] = set()
        self._dropped_while_connecting: asyncio.Event | None = None
        # Last time the client used this link (connect, GATT request, notify).
        self.last_activity = time.monotonic()

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    @property
    def listening(self) -> bool:
        """True while the client holds a notification subscription."""
        return bool(self._notify_handles)

    @property
    def connected(self) -> bool:
        return self.client is not None and self.client.is_connected

    @property
    def mtu_size(self) -> int:
        return self._mtu_size

    def _disconnected_callback(self, client: BleakClient) -> None:
        if client is not self.client:
            # Every attempt shares this callback, so a client from an earlier
            # (failed) attempt can report late, after a retry is already up.
            logger.debug("Ignoring disconnect from a stale client for %s", self.mac)
            return
        if self._dropped_while_connecting is not None:
            # connect() is still waiting; let it give up now.
            self._dropped_while_connecting.set()
        logger.info("Device %s disconnected", self.mac)
        self._notify_handles.clear()
        self._on_disconnect(self)

    async def connect(
        self, ble_device: BLEDevice | None = None, timeout: float | None = None
    ) -> None:
        """Connect to the BLE device.

        If ble_device is provided (from scanner cache), use it directly.
        Otherwise fall back to MAC string. Raises LinkDroppedWhileConnecting as
        soon as the link drops before connect() returns, rather than waiting
        out the timeout.
        """
        timeout = CONNECT_TIMEOUT if timeout is None else timeout
        logger.info("Connecting to %s", self.mac)
        target: BLEDevice | str = ble_device if ble_device else self.mac
        self.client = BleakClient(
            target,
            disconnected_callback=self._disconnected_callback,
            timeout=timeout,
        )
        dropped = self._dropped_while_connecting = asyncio.Event()
        connecting = asyncio.ensure_future(self.client.connect())
        watching = asyncio.ensure_future(dropped.wait())
        try:
            done, _ = await asyncio.wait(
                {connecting, watching},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            self._dropped_while_connecting = None
            watching.cancel()
        if connecting not in done:
            connecting.cancel()
            await asyncio.gather(connecting, return_exceptions=True)
            try:
                await asyncio.wait_for(
                    self.client.disconnect(), CONNECT_CLEANUP_TIMEOUT
                )
            except Exception:  # noqa: BLE001 - best effort, the link is gone
                pass
            if dropped.is_set():
                raise LinkDroppedWhileConnecting(
                    f"{self.mac} dropped the link while connecting"
                )
            raise TimeoutError(f"connect to {self.mac} timed out after {timeout:.0f}s")
        connecting.result()
        await self._acquire_mtu()
        # A genuine connection is actually connected once connect() returns.
        # If BlueZ reports success but the link isn't really up (a phantom
        # connection — typically when bluetoothd is wedged and holding stale
        # state), treat it as a failure so the caller backs off instead of
        # "succeeding" with a dead handle that fails every subsequent GATT op.
        if not self.client.is_connected:
            raise BleakError(
                f"phantom connection to {self.mac}: BlueZ reported success "
                f"but the device is not connected"
            )
        self.touch()
        logger.info("Connected to %s (MTU=%d)", self.mac, self.mtu_size)

    async def _acquire_mtu(self) -> None:
        """Ask Bleak/BlueZ to negotiate and cache the ATT MTU."""
        if not self.client:
            return

        backend = getattr(self.client, "_backend", self.client)
        acquire_mtu = getattr(backend, "_acquire_mtu", None)
        if acquire_mtu is not None:
            try:
                await asyncio.wait_for(acquire_mtu(), timeout=MTU_ACQUIRE_TIMEOUT)
            except Exception as e:
                # MTU acquire is best-effort and a hiccup shouldn't fail a good
                # connection — but "Not connected"/"NoReply" here means the link
                # is actually dead (phantom connection / wedged daemon), so let
                # it propagate to fail the connect rather than report MTU=23.
                if _is_link_dead_error(e):
                    raise
                logger.warning("Failed to acquire MTU for %s: %s", self.mac, e)

        mtu_size = getattr(backend, "_mtu_size", None)
        if isinstance(mtu_size, int) and mtu_size >= DEFAULT_MTU:
            self._mtu_size = mtu_size

    async def disconnect(self) -> None:
        """Disconnect from the BLE device."""
        self._notify_handles.clear()
        if self.client and self.client.is_connected:
            logger.info("Disconnecting from %s", self.mac)
            await self.client.disconnect()

    async def get_services(self) -> list[bytes]:
        """Discover GATT services and return encoded service messages."""
        if not self.client or not self.client.is_connected:
            return []

        services = self.client.services
        encoded_services: list[bytes] = []

        for service in services:
            uuid_ints = proto.uuid_to_128bit_ints(str(service.uuid))
            encoded_chars: list[bytes] = []

            for char in service.characteristics:
                char_uuid_ints = proto.uuid_to_128bit_ints(str(char.uuid))
                encoded_descs: list[bytes] = []

                for desc in char.descriptors:
                    desc_uuid_ints = proto.uuid_to_128bit_ints(str(desc.uuid))
                    encoded_descs.append(
                        proto.encode_ble_gatt_descriptor(
                            desc_uuid_ints, desc.handle
                        )
                    )

                encoded_chars.append(
                    proto.encode_ble_gatt_characteristic(
                        char_uuid_ints,
                        char.handle,
                        _bleak_props_to_int(char.properties),
                        encoded_descs,
                    )
                )

            encoded_services.append(
                proto.encode_ble_gatt_service(
                    uuid_ints, service.handle, encoded_chars
                )
            )

        return encoded_services

    async def read_characteristic(self, handle: int) -> bytes:
        """Read a GATT characteristic by handle."""
        if not self.client:
            raise RuntimeError("Not connected")
        char = _find_char_by_handle(self.client, handle)
        return bytes(await self.client.read_gatt_char(char))

    async def write_characteristic(
        self, handle: int, data: bytes, response: bool
    ) -> None:
        """Write to a GATT characteristic by handle."""
        if not self.client:
            raise RuntimeError("Not connected")
        char = _find_char_by_handle(self.client, handle)
        await self.client.write_gatt_char(char, data, response=response)

    async def read_descriptor(self, handle: int) -> bytes:
        """Read a GATT descriptor by handle."""
        if not self.client:
            raise RuntimeError("Not connected")
        return bytes(await self.client.read_gatt_descriptor(handle))

    async def write_descriptor(self, handle: int, data: bytes) -> None:
        """Write to a GATT descriptor by handle.

        On BlueZ, CCCD (0x2902) descriptor writes must be converted to
        start_notify/stop_notify calls since BlueZ manages the CCCD
        internally and rejects direct writes.
        """
        if not self.client:
            raise RuntimeError("Not connected")

        # Check if this is a CCCD descriptor write
        cccd_char = self._find_cccd_parent(handle)
        if cccd_char is not None:
            if data in (b"\x01\x00", b"\x02\x00"):
                # Enable notifications/indications
                logger.debug(
                    "Converting CCCD write on handle %d to start_notify "
                    "on char handle %d",
                    handle,
                    cccd_char.handle,
                )
                await self.start_notify(cccd_char.handle)
                return
            elif data == b"\x00\x00":
                # Disable notifications
                logger.debug(
                    "Converting CCCD write on handle %d to stop_notify "
                    "on char handle %d",
                    handle,
                    cccd_char.handle,
                )
                await self.stop_notify(cccd_char.handle)
                return

        await self.client.write_gatt_descriptor(handle, data)

    def _find_cccd_parent(self, desc_handle: int) -> BleakGATTCharacteristic | None:
        """If desc_handle points to a CCCD (UUID 2902), return the parent char."""
        if not self.client or not self.client.services:
            return None
        for service in self.client.services:
            for char in service.characteristics:
                for desc in char.descriptors:
                    if desc.handle == desc_handle and "2902" in str(desc.uuid):
                        return char
        return None

    async def start_notify(self, handle: int) -> None:
        """Enable notifications for a characteristic."""
        if handle in self._notify_handles:
            logger.debug("Notifications already active for handle %d", handle)
            return
        if not self.client:
            raise RuntimeError("Not connected")
        char = _find_char_by_handle(self.client, handle)

        def callback(sender: BleakGATTCharacteristic, data: bytearray) -> None:
            self._on_notify(self.address, handle, bytes(data))

        await self.client.start_notify(char, callback)
        self._notify_handles.add(handle)

    async def stop_notify(self, handle: int) -> None:
        """Disable notifications for a characteristic."""
        if not self.client:
            raise RuntimeError("Not connected")
        char = _find_char_by_handle(self.client, handle)
        await self.client.stop_notify(char)
        self._notify_handles.discard(handle)


def _find_char_by_handle(
    client: BleakClient, handle: int
) -> BleakGATTCharacteristic | int:
    """Find a characteristic by its handle. Falls back to handle int."""
    if client.services:
        for service in client.services:
            for char in service.characteristics:
                if char.handle == handle:
                    return char
    return handle


def _bleak_props_to_int(properties: list[str]) -> int:
    """Convert bleak property strings to the ESPHome property bitmask."""
    prop_map = {
        "broadcast": 0x01,
        "read": 0x02,
        "write-without-response": 0x04,
        "write": 0x08,
        "notify": 0x10,
        "indicate": 0x20,
        "authenticated-signed-writes": 0x40,
        "extended-properties": 0x80,
    }
    result = 0
    for prop in properties:
        result |= prop_map.get(prop.lower(), 0)
    return result


class BLEManager:
    """Manages BLE scanning and active connections."""

    def __init__(
        self,
        max_connections: int = 3,
        adapter: str | None = None,
        pause_scan_on_connect: bool = False,
        idle_timeout: float = IDLE_DISCONNECT_TIMEOUT,
        connect_timeout: float | None = None,
        untracked_interval: float = UNTRACKED_CHECK_INTERVAL,
    ):
        self.max_connections = max_connections
        # Time budget for one connect request; None follows CONNECT_TIMEOUT.
        self._connect_timeout = connect_timeout
        # Seconds a link may sit unused before it is closed; 0 turns it off.
        self._idle_timeout = idle_timeout
        self._idle_task: asyncio.Task | None = None
        # Seconds between sweeps for untracked links; 0 turns both checks off.
        self._untracked_interval = untracked_interval
        self._untracked_task: asyncio.Task | None = None
        # Untracked connected MAC -> when the sweep first saw it.
        self._untracked_since: dict[str, float] = {}
        # MACs being closed right now, so the two checks don't both close one.
        self._closing_untracked: set[str] = set()
        self._recheck_tasks: set[asyncio.Task] = set()
        self._link_read_failed: set[str] = set()
        self._adapter = adapter
        # Experiment (off by default): stop the scanner while a connect is in
        # flight. On a single-radio controller active scanning resumes the
        # moment a link is established, just when the first connection events
        # decide whether the link survives (HCI 0x3E), and it competes with
        # service discovery for the radio afterwards.
        self._pause_scan_on_connect = pause_scan_on_connect
        # Connects currently holding the scanner paused.
        self._scan_pauses = 0
        self._connections: dict[int, BLEConnection] = {}
        self._connecting: set[int] = set()
        # Connects waiting for their device to advertise: MAC -> event.
        self._advert_waiters: dict[str, asyncio.Event] = {}
        # Per-device connect-failure backoff: address -> (fail_count, next_ts).
        # Throttles reconnect storms so we don't hammer a flaky controller.
        self._connect_backoff: dict[int, tuple[int, float]] = {}
        # Latch so the "bluetoothd is wedged" recovery hint is logged once per
        # episode, not on every flapping reconnect.
        self._daemon_wedge_logged = False
        self._scanner: BleakScanner | None = None
        # Mode requested by the client (Home Assistant).
        self._scan_active = True
        # Mode actually in use; falls back to active when passive scanning
        # is requested but unavailable on this BlueZ stack.
        self._effective_scan_active = True
        # Passive-scan capability is probed once and cached for the process
        # lifetime: once ruled out (old BlueZ, or a runtime failure such as
        # the daemon not running with --experimental) we stop attempting it.
        self._passive_checked = False
        self._passive_unavailable = False
        self._scanning = False
        # Background task that slowly re-arms the scanner after a failed start.
        self._scan_rearm_task: asyncio.Task | None = None
        self._adv_callback: Callable[
            [int, int, int, bytes], None
        ] | None = None
        self._disconnect_callback: Callable[[int], None] | None = None
        self._notify_callback: Callable[[int, int, bytes], None] | None = None
        self._scanner_state_callback: Callable[[int], None] | None = None
        # Cache BLEDevice objects from scanner for use in connections
        self._device_cache: dict[str, BLEDevice] = {}

    def set_callbacks(
        self,
        on_advertisement: Callable[[int, int, int, bytes], None],
        on_disconnect: Callable[[int], None],
        on_notify: Callable[[int, int, bytes], None],
        on_scanner_state: Callable[[int], None] | None = None,
    ) -> None:
        self._adv_callback = on_advertisement
        self._disconnect_callback = on_disconnect
        self._notify_callback = on_notify
        self._scanner_state_callback = on_scanner_state

    @property
    def free_connections(self) -> int:
        return self.max_connections - len(self._connections)

    @property
    def allocated_addresses(self) -> list[int]:
        return list(self._connections.keys())

    def _detection_callback(
        self, device: BLEDevice, advertisement_data: AdvertisementData
    ) -> None:
        """Called by BleakScanner for each advertisement."""
        # Cache the BLEDevice object for use in connections
        self._device_cache[device.address.upper()] = device
        waiter = self._advert_waiters.get(device.address.upper())
        if waiter is not None:
            waiter.set()

        if self._adv_callback is None:
            return

        address_int = proto.mac_to_int(device.address)

        # Build raw advertisement data from the advertisement_data
        raw_data = _build_raw_adv_data(advertisement_data)

        # Determine address type (public=0, random=1)
        details = getattr(device, "details", None)
        address_type = 0
        if details:
            if isinstance(details, dict):
                address_type = details.get("address_type", 0)
            elif hasattr(details, "address_type"):
                address_type = getattr(details, "address_type", 0)

        rssi = advertisement_data.rssi if advertisement_data.rssi else -127

        self._adv_callback(address_int, rssi, address_type, raw_data)

    async def start_scanning(self) -> None:
        """Start BLE scanning.

        Honours the client-requested mode, but only runs passive scanning if
        BlueZ supports it. If a requested passive scan can't be started it
        falls back to active scanning for the rest of the process.

        The scanner is long-lived: it keeps running across GATT connections
        (BlueZ time-slices discovery and connections on a single radio just
        fine — that's the normal proxy behaviour). Start is retried a few times
        for transient BlueZ errors but never hammered — see the constants.
        """
        self._ensure_untracked_watchdog()
        if self._scanning:
            return

        use_passive = (
            not self._scan_active and await self._passive_scan_available()
        )
        self._effective_scan_active = not use_passive

        configured = "active" if self._scan_active else "passive"
        effective = "active" if self._effective_scan_active else "passive"
        logger.info(
            f"Starting BLE scanner (configured={configured}, mode={effective})"
        )
        if self._scanner_state_callback:
            self._scanner_state_callback(proto.SCANNER_STATE_STARTING)

        try:
            if use_passive:
                try:
                    await self._start_scanner_with_retry(passive=True)
                except Exception as e:
                    # Passive failed at runtime (e.g. BlueZ not started with
                    # --experimental). Fall back to active scanning. If active
                    # also fails the problem isn't passive-specific (e.g. the
                    # adapter is powered off), so leave passive enabled for a
                    # later retry rather than permanently disabling it.
                    logger.warning(
                        f"Passive scanning failed to start ({e}); "
                        f"falling back to active scanning"
                    )
                    await self._start_scanner_with_retry(passive=False)
                    # Active works but passive doesn't: don't attempt passive
                    # again for the rest of the process.
                    self._passive_unavailable = True
                    self._effective_scan_active = True
            else:
                await self._start_scanner_with_retry(passive=False)
        except Exception as e:
            # Couldn't start even after a few gentle retries. Don't crash (a
            # supervisor restart-loop just hammers the adapter) and don't retry
            # in a tight loop. Report FAILED and re-arm slowly in the background
            # so we self-heal from a transient fault (or a manual reset).
            adapter = self._adapter or "hci0"
            if _adapter_powered_off_error(e):
                # The adapter isn't powered — most often soft-blocked by rfkill
                # on a fresh install, not a controller wedge. Point at the real
                # fix (a host action; even a privileged container can't power on
                # an rfkill-blocked host adapter).
                logger.error(
                    f"Could not start BLE scanner: the Bluetooth adapter is "
                    f"powered off or blocked ({e}). On a fresh install it's "
                    f"usually soft-blocked by rfkill — on the host run "
                    f"'sudo rfkill unblock bluetooth', then 'sudo hciconfig "
                    f"{adapter} up' (or 'bluetoothctl power on') if it's still "
                    f"down. Will re-try every {int(SCAN_REARM_INTERVAL)}s."
                )
            else:
                logger.error(
                    f"Could not start BLE scanner after {SCAN_START_MAX_RETRIES} "
                    f"attempts: {e}. The Bluetooth controller may be wedged at "
                    f"the HCI level (look for 'hci0: Opcode 0x200c failed' in "
                    f"dmesg); if so only an adapter reset clears it, e.g. 'sudo "
                    f"hciconfig {adapter} reset' (or 'sudo hciconfig {adapter} "
                    f"down && sudo hciconfig {adapter} up', or reboot) — "
                    f"restarting bluetoothd is not enough. Will re-try every "
                    f"{int(SCAN_REARM_INTERVAL)}s."
                )
            await self._teardown_scanner()
            self._scanning = False
            if self._scanner_state_callback:
                self._scanner_state_callback(proto.SCANNER_STATE_FAILED)
            self._schedule_scan_rearm()
            return

        self._scanning = True
        if self._scanner_state_callback:
            self._scanner_state_callback(proto.SCANNER_STATE_RUNNING)

    async def _start_scanner(self, passive: bool) -> None:
        """Create and start a BleakScanner in the given mode."""
        kwargs: dict[str, Any] = {
            "detection_callback": self._detection_callback,
            "scanning_mode": "passive" if passive else "active",
        }
        if passive:
            kwargs["bluez"] = BlueZScannerArgs(
                or_patterns=PASSIVE_SCAN_OR_PATTERNS
            )
        if self._adapter:
            kwargs["adapter"] = self._adapter

        self._scanner = BleakScanner(**kwargs)
        await self._scanner.start()

    async def _start_scanner_with_retry(self, passive: bool) -> None:
        """Start the scanner, making a few gentle attempts on transient errors.

        Before each retry the previous (failed) scanner is torn down so its
        discovery session is released — that, not another raw scan command, is
        what clears a BlueZ "InProgress". Raises the last error if it still
        can't start after the retry budget.
        """
        last_error: Exception | None = None
        for attempt in range(1, SCAN_START_MAX_RETRIES + 1):
            try:
                await self._start_scanner(passive=passive)
                return
            except Exception as e:
                last_error = e
                if attempt >= SCAN_START_MAX_RETRIES:
                    break
                logger.warning(
                    f"BLE scanner start attempt "
                    f"{attempt}/{SCAN_START_MAX_RETRIES} failed ({e}); "
                    f"releasing session and retrying"
                )
                await self._teardown_scanner()
                await asyncio.sleep(SCAN_START_RETRY_DELAY)
        assert last_error is not None
        raise last_error

    async def _teardown_scanner(self) -> None:
        """Best-effort stop of the current scanner to release its session.

        A half-started or stale BleakScanner keeps a BlueZ discovery session
        registered on our D-Bus connection; until it's released, fresh starts
        return "InProgress". Stopping the scanner object is the correct way to
        release it (a `bluetoothctl scan off` from another client cannot).
        """
        scanner = self._scanner
        self._scanner = None
        if scanner is None:
            return
        try:
            await scanner.stop()
        except Exception:
            pass

    def _schedule_scan_rearm(self) -> None:
        """Ensure a single background task is slowly re-arming the scanner."""
        if self._scan_rearm_task is None or self._scan_rearm_task.done():
            self._scan_rearm_task = asyncio.ensure_future(
                self._scan_rearm_loop()
            )

    async def _scan_rearm_loop(self) -> None:
        """Slowly retry scanner start until it succeeds (gentle self-heal).

        One attempt per interval — deliberately not a tight loop: if the
        controller is wedged only an adapter reset will help, and hammering it
        just floods the logs and keeps it busy. This does mean recovery from a
        manual `hciconfig reset` happens within one interval.
        """
        try:
            while not self._scanning:
                await asyncio.sleep(SCAN_REARM_INTERVAL)
                if self._scanning:
                    break
                logger.info("Re-arming BLE scanner after earlier failure")
                await self.start_scanning()
        finally:
            self._scan_rearm_task = None

    async def _passive_scan_available(self) -> bool:
        """Whether a passive scan may be attempted on this BlueZ stack.

        The BlueZ version is probed only once per process; a negative result
        (old BlueZ, or a previous runtime failure) is cached so we don't keep
        retrying something that can't work.
        """
        if self._passive_unavailable:
            return False
        if not self._passive_checked:
            self._passive_checked = True
            if not await self._bluez_supports_passive():
                self._passive_unavailable = True
                return False
        return True

    async def _bluez_supports_passive(self) -> bool:
        """Check bluetoothd/BlueZ is new enough for passive scanning."""
        version = await _get_bluetoothctl_version()
        if version is None:
            # bluetoothctl unavailable (e.g. a container with only the D-Bus
            # API). Optimistically attempt passive and rely on the runtime
            # failover if it turns out not to work.
            logger.warning(
                "Could not determine BlueZ version; "
                "will attempt passive scanning"
            )
            return True
        major, minor = (int(g) for g in version.groups())
        if (major, minor) < PASSIVE_MIN_BLUEZ_VERSION:
            need_major, need_minor = PASSIVE_MIN_BLUEZ_VERSION
            logger.info(
                f"BlueZ {major}.{minor} does not support passive scanning "
                f"(need >= {need_major}.{need_minor}); using active scanning"
            )
            return False
        return True

    async def _pause_scanner(self) -> bool:
        """Stop the scanner for the duration of a connect, if enabled.

        Returns whether the caller holds a pause and owes _resume_scanner().
        Home Assistant is not told: the scanner is back within one connect
        timeout, far below the time it takes an advertisement to go stale.
        """
        if not self._pause_scan_on_connect or not self._scanning:
            return False
        self._scan_pauses += 1
        if self._scan_pauses == 1:
            logger.debug("Pausing BLE scanner for a connect")
            await self._teardown_scanner()
        return True

    async def _resume_scanner(self) -> None:
        """Release a pause; the last one out starts the scanner again."""
        self._scan_pauses -= 1
        if self._scan_pauses > 0 or not self._scanning:
            # Still paused by another connect, or stopped on request meanwhile.
            return
        logger.debug("Resuming BLE scanner after a connect")
        try:
            await self._start_scanner_with_retry(
                passive=not self._effective_scan_active
            )
        except Exception as e:
            # Hand over to the normal start path: it reports FAILED and
            # re-arms the scanner slowly instead of leaving it down.
            logger.warning("BLE scanner did not resume after a connect: %s", e)
            await self._teardown_scanner()
            self._scanning = False
            await self.start_scanning()

    async def stop_scanning(self) -> None:
        """Stop BLE scanning."""
        if not self._scanning:
            return
        if not self._scanner and self._scan_pauses == 0:
            return

        logger.info("Stopping BLE scanner")
        if self._scanner_state_callback:
            self._scanner_state_callback(proto.SCANNER_STATE_STOPPING)

        await self._teardown_scanner()
        self._scanning = False

        if self._scanner_state_callback:
            self._scanner_state_callback(proto.SCANNER_STATE_STOPPED)

    async def set_scan_mode(self, active: bool) -> None:
        """Change scan mode, restarting the scanner if needed."""
        if self._scan_active == active:
            return
        self._scan_active = active
        if self._scanning:
            await self.stop_scanning()
            await self.start_scanning()

    async def _wait_for_advertisement(self, mac: str, timeout: float) -> bool:
        """Wait until the scanner reports the device; False if it stays silent."""
        waiter = self._advert_waiters[mac.upper()] = asyncio.Event()
        try:
            await asyncio.wait_for(waiter.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            self._advert_waiters.pop(mac.upper(), None)

    def _handle_disconnect(self, conn: BLEConnection) -> None:
        """A link went down (reported by BlueZ)."""
        address = conn.address
        if address in self._connecting:
            # connect_device() still owns this connection and reports the
            # outcome itself; untracking it here orphans a later retry's link.
            logger.debug(
                "Disconnect during connect attempt for %s; retry loop handles it",
                proto.int_to_mac(address),
            )
            return
        if self._connections.get(address) is not conn:
            # Already released (the client asked for the disconnect and gets
            # its answer from that request) or a leftover from an earlier
            # link. Telling the client again would hit whatever it does next:
            # Home Assistant reads a second "disconnected" as the failure of
            # the connect it has just sent, and walks away from it.
            logger.debug("Disconnect of %s was already handled", conn.mac)
            return
        del self._connections[address]
        # Schedule BlueZ cleanup in background
        asyncio.ensure_future(self._bluez_clear_state(conn.mac))
        if self._disconnect_callback:
            self._disconnect_callback(address)

    def _handle_notify(self, address: int, handle: int, data: bytes) -> None:
        """Internal notification handler."""
        conn = self._connections.get(address)
        if conn:
            conn.touch()
        if self._notify_callback:
            self._notify_callback(address, handle, data)

    def _connect_backoff_remaining(self, address: int) -> float:
        """Seconds left before another connect to this device is allowed."""
        _, next_ts = self._connect_backoff.get(address, (0, 0.0))
        return max(0.0, next_ts - time.monotonic())

    def _note_connect_failure(
        self,
        address: int,
        mac: str,
        error: Exception | None,
        attempts: int = CONNECT_MAX_RETRIES,
    ) -> None:
        """Log a failed connect and extend this device's backoff window."""
        fails = self._connect_backoff.get(address, (0, 0.0))[0] + 1

        if _is_daemon_wedge_error(error):
            # Not fixable from here — bluetoothd needs restarting on the host.
            # Back off hard and say so once, instead of flapping every retry.
            delay = DAEMON_WEDGE_BACKOFF
            if not self._daemon_wedge_logged:
                self._daemon_wedge_logged = True
                adapter = self._adapter or "hci0"
                logger.error(
                    f"Connect to {mac} is failing like bluetoothd is wedged "
                    f"(phantom connection / no D-Bus reply). This usually needs "
                    f"the daemon restarted on the host: 'sudo systemctl restart "
                    f"bluetooth' (if that doesn't help, also reset the adapter: "
                    f"'sudo hciconfig {adapter} reset'). Backing off "
                    f"{int(delay)}s between attempts until it recovers."
                )
        else:
            # The first failure is not throttled: Home Assistant retries it
            # right away, and refusing that retry only wastes the poll.
            delay = min(
                CONNECT_FAIL_BACKOFF_MAX, CONNECT_FAIL_BACKOFF_STEP * (fails - 1)
            )

        self._connect_backoff[address] = (fails, time.monotonic() + delay)
        logger.error(
            f"Failed to connect to {mac} after {attempts} attempt(s): "
            f"{error} (next attempt blocked for {int(delay)}s)"
        )

    async def connect_device(self, address: int) -> tuple[bool, int, int]:
        """Connect to a BLE device.

        Returns (success, mtu, error_code).

        Scanning is left running throughout — BlueZ interleaves discovery and
        connection establishment itself, so there's no need to stop the scanner
        (and toggling it per connect just churns the adapter).
        """
        self._ensure_untracked_watchdog()
        if len(self._connections) >= self.max_connections:
            logger.warning("No free connection slots")
            return False, 0, -1

        if address in self._connections:
            conn = self._connections[address]
            if conn.connected:
                return True, conn.mtu_size, 0

        if address in self._connecting:
            logger.debug(
                "Connection already in progress for %s",
                proto.int_to_mac(address),
            )
            return False, 0, -1

        mac = proto.int_to_mac(address)

        # Honour the per-device backoff: if recent connects keep failing, don't
        # relay Home Assistant's retries to the controller — that churn is what
        # tips a flaky adapter into a wedge. Fail fast until the window expires.
        remaining = self._connect_backoff_remaining(address)
        if remaining > 0:
            logger.debug(
                "Backing off connect to %s (%.0fs remaining)", mac, remaining
            )
            return False, 0, -1

        self._connecting.add(address)
        scan_paused = False

        try:
            scan_paused = await self._pause_scanner()
            # Look up cached BLEDevice from scanner
            ble_device = self._device_cache.get(mac.upper())

            conn = BLEConnection(
                address, self._handle_disconnect, self._handle_notify
            )
            self._connections[address] = conn

            last_error: Exception | None = None
            deadline = time.monotonic() + (self._connect_timeout or CONNECT_TIMEOUT)
            dropped = False
            attempt = 0
            while True:
                attempt += 1
                try:
                    await conn.connect(
                        ble_device, timeout=max(0.0, deadline - time.monotonic())
                    )
                    # Re-assert tracking: whatever happened to earlier attempts,
                    # this link must be findable by disconnect_device().
                    self._connections[address] = conn
                    # Success clears any backoff and the wedge latch.
                    self._connect_backoff.pop(address, None)
                    self._daemon_wedge_logged = False
                    self._ensure_idle_watchdog()
                    return True, conn.mtu_size, 0
                except Exception as e:
                    last_error = e
                    err_str = str(e)
                    logger.warning(
                        "Connect attempt %d to %s failed: %s", attempt, mac, err_str
                    )
                    # A dropped link, and BlueZ forgetting the device right
                    # after one, are retried within this request's budget.
                    dropped = dropped or isinstance(e, LinkDroppedWhileConnecting)
                    if "not found" in err_str and self._scanning:
                        # BlueZ has dropped the device; the next advertisement
                        # brings it back.
                        wait = min(
                            ADVERT_WAIT_MAX,
                            deadline - time.monotonic() - DROP_RETRY_MIN_REMAINING,
                        )
                        if wait <= 0:
                            break
                        if scan_paused:
                            # Nothing is heard with the scanner stopped.
                            await self._resume_scanner()
                            scan_paused = False
                        started = time.monotonic()
                        if not await self._wait_for_advertisement(mac, wait):
                            logger.info(
                                "%s did not advertise within %.0f s", mac, wait
                            )
                            break
                        logger.info(
                            "%s advertised after %.1f s, connecting",
                            mac,
                            time.monotonic() - started,
                        )
                        scan_paused = await self._pause_scanner()
                        ble_device = self._device_cache.get(mac.upper())
                        continue
                    if dropped and (
                        isinstance(e, LinkDroppedWhileConnecting)
                        or "not found" in err_str
                    ):
                        left = deadline - time.monotonic() - DROP_RETRY_DELAY
                        if left < DROP_RETRY_MIN_REMAINING:
                            break
                        await asyncio.sleep(DROP_RETRY_DELAY)
                        ble_device = self._device_cache.get(mac.upper())
                        continue
                    if _is_daemon_wedge_error(e):
                        # Retrying a wedged daemon just churns (and bluetoothctl
                        # cleanup would hang on NoReply); stop and let the hard
                        # backoff in _note_connect_failure take over.
                        break
                    if "InProgress" in err_str:
                        # BlueZ still has stale state for this device — clear it
                        # and let the always-on scanner re-populate the cache.
                        # Also on the last attempt, so the next request starts
                        # clean.
                        await self._bluez_remove_device(mac)
                        self._device_cache.pop(mac.upper(), None)
                        ble_device = None
                    if attempt >= CONNECT_MAX_RETRIES:
                        break
                    await asyncio.sleep(CONNECT_RETRY_DELAY)
                    # The scanner stays running, so re-check the cache in case it
                    # (re)discovered the device while we waited.
                    if ble_device is None:
                        ble_device = self._device_cache.get(mac.upper())

            # All retries exhausted — record the failure and arm the backoff.
            self._note_connect_failure(address, mac, last_error, attempt)
            self._connections.pop(address, None)
            # A cancelled connect can still bring the link up (19/12-2026);
            # look for one once the controller has settled.
            self._schedule_untracked_recheck(mac)
            return False, 0, -1
        finally:
            self._connecting.discard(address)
            if scan_paused:
                await self._resume_scanner()

    async def _bluez_clear_state(self, mac: str) -> None:
        """Disconnect a device in BlueZ to clear stale connection state."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "bluetoothctl", "disconnect", mac,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except Exception:
            pass

    async def _bluez_remove_device(self, mac: str) -> None:
        """Remove a device from BlueZ to completely reset its state."""
        await self._bluez_clear_state(mac)
        try:
            proc = await asyncio.create_subprocess_exec(
                "bluetoothctl", "remove", mac,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except Exception:
            pass

    async def disconnect_device(self, address: int, clear_state: bool = True) -> str | None:
        """Disconnect from a BLE device; returns its MAC if a link was tracked.

        The client is not told from here: whoever asked answers it. With
        clear_state=False the caller runs clear_bluez_state() itself, after
        it has answered.
        """
        conn = self._connections.pop(address, None)
        if not conn:
            return None
        await conn.disconnect()
        if clear_state:
            await self.clear_bluez_state(conn.mac)
        return conn.mac

    async def clear_bluez_state(self, mac: str) -> None:
        """Clear BlueZ state for a released link (prevents InProgress next time)."""
        await self._bluez_clear_state(mac)

    def get_connection(self, address: int) -> BLEConnection | None:
        """Get an active connection by address (counts as the client using it)."""
        conn = self._connections.get(address)
        if conn and conn.connected:
            conn.touch()
            return conn
        return None

    def _ensure_idle_watchdog(self) -> None:
        if self._idle_timeout <= 0:
            return
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = asyncio.ensure_future(self._idle_watchdog_loop())

    async def _idle_watchdog_loop(self) -> None:
        """Close unused links for as long as any link is tracked."""
        while self._connections:
            await asyncio.sleep(IDLE_CHECK_INTERVAL)
            try:
                await self._close_idle_connections()
            except Exception:  # noqa: BLE001 - the watchdog must keep running
                logger.exception("Idle check failed")

    async def _close_idle_connections(self) -> None:
        now = time.monotonic()
        for address, conn in list(self._connections.items()):
            if address in self._connecting or conn.listening:
                continue
            idle = now - conn.last_activity
            if idle < self._idle_timeout:
                continue
            logger.warning(
                "Closing %s: connected but unused for %.0f s "
                "(the client never used or released it)",
                conn.mac,
                idle,
            )
            try:
                await asyncio.wait_for(conn.disconnect(), IDLE_DISCONNECT_WAIT)
            except Exception as e:  # noqa: BLE001 - BlueZ cleanup follows anyway
                logger.warning("Disconnect of idle %s failed: %s", conn.mac, e)
            await self._bluez_clear_state(conn.mac)
            # BlueZ normally reports the disconnect, which untracks the link
            # and tells the client. Do both here if that report never came.
            if self._connections.get(address) is conn:
                del self._connections[address]
                if self._disconnect_callback:
                    self._disconnect_callback(address)

    # --- Links nobody tracks -------------------------------------------------

    @property
    def _dev_id(self) -> int:
        adapter = self._adapter or "hci0"
        return int(adapter[3:]) if adapter[3:].isdigit() else 0

    def _is_ours(self, mac: str) -> bool:
        """Whether the proxy is connecting to or holding a link to this MAC."""
        address = proto.mac_to_int(mac)
        return address in self._connections or address in self._connecting

    def _link_read_failure(self, source: str, error: Exception) -> None:
        # Say it once per source; the checks then carry on with the other one.
        if source not in self._link_read_failed:
            self._link_read_failed.add(source)
            logger.warning("Cannot read connected devices from %s: %s", source, error)

    async def _bluez_connected(self) -> set[str]:
        """MACs BlueZ reports as Connected on our adapter.

        Read from bleak's mirror of the BlueZ object tree, which the scanner
        keeps current from D-Bus signals: no D-Bus call, so it costs nothing
        and cannot hang on a wedged bluetoothd.
        """
        try:
            bluez = await get_global_bluez_manager()
            objects = list(bluez._properties.items())
        except Exception as e:  # noqa: BLE001 - the kernel view still works
            self._link_read_failure("BlueZ", e)
            return set()
        prefix = f"/org/bluez/{self._adapter}/" if self._adapter else "/org/bluez/"
        connected = set()
        for path, interfaces in objects:
            device = interfaces.get("org.bluez.Device1")
            if path.startswith(prefix) and device and device.get("Connected"):
                connected.add(str(device.get("Address", "")).upper())
        return connected

    def _kernel_links(self) -> dict[str, int]:
        """MAC -> handle of the LE links the kernel has up (as `hcitool con`)."""
        req = bytearray(
            struct.pack("=HH", self._dev_id, HCI_MAX_CONN_LIST)
            + bytes(HCI_CONN_INFO.size * HCI_MAX_CONN_LIST)
        )
        try:
            with socket.socket(
                socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI
            ) as sock:
                fcntl.ioctl(sock.fileno(), HCIGETCONNLIST, req)
        except Exception as e:  # noqa: BLE001 - BlueZ's view still works
            self._link_read_failure("the kernel", e)
            return {}
        return _parse_conn_list(bytes(req))

    def _hci_disconnect(self, handle: int) -> None:
        """Send HCI Disconnect for a link handle, past BlueZ."""
        with socket.socket(
            socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI
        ) as sock:
            sock.bind((self._dev_id,))
            sock.send(
                HCI_DISCONNECT.pack(
                    HCI_COMMAND_PKT,
                    HCI_OP_DISCONNECT,
                    3,
                    handle,
                    HCI_REASON_REMOTE_USER_TERMINATED,
                )
            )

    async def _live_links(self) -> dict[str, int | None]:
        """Connected MAC -> kernel handle (None when only BlueZ reports it)."""
        links: dict[str, int | None] = dict.fromkeys(await self._bluez_connected())
        links.update(self._kernel_links())
        return links

    async def _close_untracked_link(
        self, mac: str, handle: int | None, why: str
    ) -> None:
        """Take down a link nobody owns: through BlueZ, then in the kernel."""
        if mac in self._closing_untracked or self._is_ours(mac):
            return
        self._closing_untracked.add(mac)
        try:
            where = "BlueZ" if handle is None else f"handle {handle}"
            # Fixed text, counted in the observability hub.
            logger.warning("Closing untracked link %s (%s, %s)", mac, why, where)
            await self._bluez_clear_state(mac)  # Device1.Disconnect
            await asyncio.sleep(UNTRACKED_SETTLE)
            handle = self._kernel_links().get(mac)
            if handle is None or self._is_ours(mac):
                return
            # BlueZ did not count the link as its own; ask the controller.
            logger.warning(
                "Untracked link %s still up after the BlueZ disconnect; "
                "sending HCI Disconnect for handle %d",
                mac,
                handle,
            )
            try:
                self._hci_disconnect(handle)
            except Exception as e:  # noqa: BLE001 - the next sweep tries again
                logger.warning("HCI Disconnect of %s failed: %s", mac, e)
        finally:
            self._closing_untracked.discard(mac)

    def _schedule_untracked_recheck(self, mac: str) -> None:
        if self._untracked_interval <= 0:
            return
        task = asyncio.ensure_future(self._recheck_after_failed_connect(mac))
        self._recheck_tasks.add(task)
        task.add_done_callback(self._recheck_tasks.discard)

    async def _recheck_after_failed_connect(self, mac: str) -> None:
        await asyncio.sleep(UNTRACKED_RECHECK_DELAY)
        try:
            if self._is_ours(mac):
                return  # the client's retry owns the address now
            links = await self._live_links()
            if mac in links:
                await self._close_untracked_link(
                    mac, links[mac], "left up by a failed connect"
                )
        except Exception:  # noqa: BLE001 - the sweep is the backstop
            logger.exception("Check after a failed connect to %s failed", mac)

    def _ensure_untracked_watchdog(self) -> None:
        if self._untracked_interval <= 0:
            return
        if self._untracked_task is None or self._untracked_task.done():
            self._untracked_task = asyncio.ensure_future(
                self._untracked_watchdog_loop()
            )

    async def _untracked_watchdog_loop(self) -> None:
        while True:
            try:
                await self._sweep_untracked_links()
            except Exception:  # noqa: BLE001 - the sweep must keep running
                logger.exception("Untracked link check failed")
            await asyncio.sleep(self._untracked_interval)

    async def _sweep_untracked_links(self) -> None:
        now = time.monotonic()
        links = await self._live_links()
        for mac in list(self._untracked_since):
            if mac not in links or self._is_ours(mac):
                del self._untracked_since[mac]
        for mac, handle in links.items():
            if self._is_ours(mac):
                continue
            since = self._untracked_since.setdefault(mac, now)
            if now - since < UNTRACKED_GRACE:
                continue
            del self._untracked_since[mac]
            await self._close_untracked_link(
                mac, handle, f"connected but untracked for {now - since:.0f} s"
            )

    async def cleanup(self) -> None:
        """Clean up all connections and stop scanning."""
        if self._scan_rearm_task is not None:
            self._scan_rearm_task.cancel()
            self._scan_rearm_task = None
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None
        if self._untracked_task is not None:
            self._untracked_task.cancel()
            self._untracked_task = None
        for task in list(self._recheck_tasks):
            task.cancel()
        for conn in list(self._connections.values()):
            try:
                await conn.disconnect()
            except Exception:
                pass
        self._connections.clear()
        await self.stop_scanning()


def _build_raw_adv_data(adv_data: AdvertisementData) -> bytes:
    """Build raw BLE advertisement data bytes from bleak AdvertisementData.

    Constructs AD structures (length + type + data) for the available data.
    """
    result = bytearray()

    # Flags (AD type 0x01)
    # Most BLE devices advertise flags, but bleak doesn't always expose them.
    # We include a generic flags byte.
    result.extend(bytes([2, 0x01, 0x06]))

    # Complete local name (AD type 0x09)
    if adv_data.local_name:
        name_bytes = adv_data.local_name.encode("utf-8")
        if len(name_bytes) + 2 <= 31:
            result.extend(bytes([len(name_bytes) + 1, 0x09]) + name_bytes)

    # Service UUIDs
    if adv_data.service_uuids:
        for uuid_str in adv_data.service_uuids:
            uuid_clean = uuid_str.replace("-", "").lower()
            if len(uuid_clean) == 4:
                # 16-bit UUID (AD type 0x03)
                uuid_bytes = bytes.fromhex(uuid_clean)
                result.extend(
                    bytes([len(uuid_bytes) + 1, 0x03])
                    + uuid_bytes[::-1]
                )
            elif len(uuid_clean) == 32:
                # 128-bit UUID (AD type 0x07)
                uuid_bytes = bytes.fromhex(uuid_clean)
                result.extend(
                    bytes([len(uuid_bytes) + 1, 0x07])
                    + uuid_bytes[::-1]
                )

    # Service data (AD type 0x16 for 16-bit, 0x21 for 128-bit)
    if adv_data.service_data:
        for uuid_str, data in adv_data.service_data.items():
            uuid_clean = uuid_str.replace("-", "").lower()
            if len(uuid_clean) == 8:
                uuid_bytes = bytes.fromhex(uuid_clean)[::-1]
                ad_data_bytes = uuid_bytes + (
                    data if isinstance(data, bytes) else bytes(data)
                )
                result.extend(
                    bytes([len(ad_data_bytes) + 1, 0x16]) + ad_data_bytes
                )
            elif len(uuid_clean) == 32:
                uuid_bytes = bytes.fromhex(uuid_clean)[::-1]
                ad_data_bytes = uuid_bytes + (
                    data if isinstance(data, bytes) else bytes(data)
                )
                result.extend(
                    bytes([len(ad_data_bytes) + 1, 0x21]) + ad_data_bytes
                )

    # Manufacturer data (AD type 0xFF)
    if adv_data.manufacturer_data:
        for company_id, data in adv_data.manufacturer_data.items():
            mfr_bytes = (
                company_id.to_bytes(2, "little")
                + (data if isinstance(data, bytes) else bytes(data))
            )
            result.extend(bytes([len(mfr_bytes) + 1, 0xFF]) + mfr_bytes)

    return bytes(result)
