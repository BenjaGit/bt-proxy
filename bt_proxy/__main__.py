"""Main entry point for the Bluetooth Proxy."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import socket
import subprocess

from zeroconf import IPVersion
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

from . import EMULATED_ESPHOME_VERSION
from .api_server import APIServer
from .ble_manager import (
    CONNECT_TIMEOUT,
    IDLE_DISCONNECT_TIMEOUT,
    UNTRACKED_CHECK_INTERVAL,
    BLEManager,
)

logger = logging.getLogger(__name__)

UNKNOWN_MAC = "00:00:00:00:00:00"
BT_MAC_RETRY_INTERVAL = 5.0
LOOPBACK_IP = "127.0.0.1"
LOCAL_IP_RETRY_INTERVAL = 5.0


def get_local_ip() -> str:
    """Get the primary local IP address."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return LOOPBACK_IP


def get_bt_mac(adapter: str | None = None) -> str:
    """Get the Bluetooth adapter MAC address."""
    try:
        result = subprocess.run(
            ["bluetoothctl", "show"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in result.stdout.splitlines():
            line = line.strip()
            if line.startswith("Controller") and ":" in line:
                parts = line.split()
                if len(parts) >= 2:
                    return parts[1]
    except Exception:
        pass

    # Fall back to reading from sysfs
    try:
        with open("/sys/class/bluetooth/hci0/address") as f:
            return f.read().strip().upper()
    except Exception:
        return UNKNOWN_MAC


async def wait_for_bt_mac(adapter: str | None = None) -> str:
    """Block until the adapter MAC can be read.

    The MAC is the device identity Home Assistant stores, so starting before
    bluetoothd / the adapter is up and advertising 00:00:00:00:00:00 makes HA
    flag the proxy as a conflicting device.
    """
    mac = get_bt_mac(adapter)
    if mac != UNKNOWN_MAC:
        return mac
    logger.warning(
        f"Bluetooth adapter MAC not available yet (is bluetoothd running and "
        f"the adapter powered?); retrying every {int(BT_MAC_RETRY_INTERVAL)}s"
    )
    while mac == UNKNOWN_MAC:
        await asyncio.sleep(BT_MAC_RETRY_INTERVAL)
        mac = get_bt_mac(adapter)
    return mac


async def wait_for_local_ip() -> str:
    """Block until the host has a routable IPv4 address.

    Starting before DHCP has finished would advertise the loopback fallback,
    and Home Assistant could not discover the proxy until a restart.
    """
    ip = get_local_ip()
    if ip != LOOPBACK_IP:
        return ip
    logger.warning(
        f"No network address yet (is DHCP done?); retrying every "
        f"{int(LOCAL_IP_RETRY_INTERVAL)}s"
    )
    while ip == LOOPBACK_IP:
        await asyncio.sleep(LOCAL_IP_RETRY_INTERVAL)
        ip = get_local_ip()
    return ip


async def register_mdns(
    name: str, port: int, mac: str, local_ip: str
) -> tuple[AsyncZeroconf, AsyncServiceInfo]:
    """Register the service via mDNS so Home Assistant can discover it."""
    logger.info("Advertising mDNS on %s:%d", local_ip, port)

    # ESPHome devices advertise as _esphomelib._tcp.local.
    info = AsyncServiceInfo(
        "_esphomelib._tcp.local.",
        f"{name}._esphomelib._tcp.local.",
        addresses=[socket.inet_aton(local_ip)],
        port=port,
        properties={
            "version": EMULATED_ESPHOME_VERSION,
            "mac": mac.replace(":", "").lower(),
            "platform": "linux",
            "network": "wifi",
            "api_encryption": "",
        },
        server=f"{name}.local.",
    )

    zc = AsyncZeroconf(ip_version=IPVersion.V4Only)
    await zc.async_register_service(info)
    return zc, info


async def async_main(args: argparse.Namespace) -> None:
    """Async main entry point."""
    bt_mac = await wait_for_bt_mac(args.adapter)
    logger.info("Bluetooth MAC: %s", bt_mac)

    ble_manager = BLEManager(
        max_connections=args.max_connections,
        adapter=args.adapter,
        pause_scan_on_connect=args.pause_scan_on_connect,
        idle_timeout=args.idle_timeout,
        connect_timeout=args.connect_timeout,
        untracked_interval=args.untracked_check_interval,
    )
    if args.pause_scan_on_connect:
        logger.info("Experiment: the BLE scanner is paused while connecting")

    server = APIServer(
        ble_manager=ble_manager,
        name=args.name,
        friendly_name=args.friendly_name,
        mac_address=bt_mac,
        bt_mac_address=bt_mac,
        port=args.port,
    )

    # Register mDNS
    local_ip = await wait_for_local_ip()
    zc, service_info = await register_mdns(args.name, args.port, bt_mac, local_ip)

    # Start BLE scanning
    await ble_manager.start_scanning()

    # Start API server
    await server.start()

    # Wait for shutdown signal
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    logger.info("Bluetooth Proxy '%s' is running", args.name)
    await stop_event.wait()

    # Cleanup
    logger.info("Shutting down...")
    await server.stop()
    await ble_manager.cleanup()
    await zc.async_unregister_service(service_info)
    await zc.async_close()
    logger.info("Shutdown complete")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="ESPHome-compatible Bluetooth Proxy for Raspberry Pi"
    )
    parser.add_argument(
        "--name",
        default="bt-proxy",
        help="Device name (default: bt-proxy)",
    )
    parser.add_argument(
        "--friendly-name",
        default="Bluetooth Proxy",
        help="Friendly name (default: Bluetooth Proxy)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=6053,
        help="API server port (default: 6053)",
    )
    parser.add_argument(
        "--max-connections",
        type=int,
        default=3,
        help="Max concurrent BLE connections (default: 3)",
    )
    parser.add_argument(
        "--adapter",
        default=None,
        help="Bluetooth adapter (e.g. hci0). Uses default if not specified.",
    )
    parser.add_argument(
        "--pause-scan-on-connect",
        action="store_true",
        default=os.environ.get("BT_PROXY_PAUSE_SCAN_ON_CONNECT", "") == "1",
        help="Experiment: stop the BLE scanner while a connect is in flight "
        "(also BT_PROXY_PAUSE_SCAN_ON_CONNECT=1)",
    )
    parser.add_argument(
        "--connect-timeout",
        type=float,
        default=float(os.environ.get("BT_PROXY_CONNECT_TIMEOUT", CONNECT_TIMEOUT)),
        help="Seconds one connect request may take, retries after a dropped "
        f"link included (default: {CONNECT_TIMEOUT:.0f}; also "
        "BT_PROXY_CONNECT_TIMEOUT). The client must wait longer than this.",
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=float(
            os.environ.get("BT_PROXY_IDLE_TIMEOUT", IDLE_DISCONNECT_TIMEOUT)
        ),
        help="Close a BLE link the client has not used for this many seconds "
        f"(default: {IDLE_DISCONNECT_TIMEOUT:.0f}, 0 = never; also "
        "BT_PROXY_IDLE_TIMEOUT). Links with a notification subscription "
        "are kept.",
    )
    parser.add_argument(
        "--untracked-check-interval",
        type=float,
        default=float(
            os.environ.get("BT_PROXY_UNTRACKED_CHECK_INTERVAL", UNTRACKED_CHECK_INTERVAL)
        ),
        help="Seconds between checks for BLE links BlueZ or the kernel hold "
        "but the proxy does not track; such links are closed (default: "
        f"{UNTRACKED_CHECK_INTERVAL:.0f}; 0 turns this and the check after "
        "a failed connect off; also BT_PROXY_UNTRACKED_CHECK_INTERVAL).",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Log level (default: INFO)",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    asyncio.run(async_main(args))


if __name__ == "__main__":
    main()
