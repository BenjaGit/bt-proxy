#!/usr/bin/python3 -I
"""Wake a host with Wake-on-LAN when it has gone silent on its own VLAN.

The watcher needs an interface in the host's VLAN, but no IP address there: it asks
with ARP probes and wakes with a raw Wake-on-LAN frame. The gateway is probed too. When
it is silent as well, the fault is on our own side (cable, switch port, VLAN), and the
host is not counted as down.

  host-wake run             the service; settings come from the environment
  host-wake pause [MIN]     do not wake for MIN minutes (default 120), e.g. for service
  host-wake resume          end the pause
  host-wake status          is the watcher paused?
"""

import os
import socket
import struct
import sys
import time

PAUSE_FILE = "/run/host-wake.pause"
ETH_P_ARP = 0x0806
ETH_P_WOL = 0x0842
BROADCAST = b"\xff" * 6


def log(msg):
    print(msg, flush=True)


def mac_bytes(text):
    raw = bytes.fromhex(text.replace(":", "").replace("-", ""))
    if len(raw) != 6:
        raise ValueError(f"not a MAC address: {text!r}")
    return raw


def arp_probe(own_mac, ip):
    """An RFC 5227 probe: sender IP 0.0.0.0, so nobody learns an address from us."""
    return (BROADCAST + own_mac + struct.pack("!HHHBBH", ETH_P_ARP, 1, 0x0800, 6, 4, 1)
            + own_mac + bytes(4) + bytes(6) + socket.inet_aton(ip))


def is_reply_from(frame, ip):
    return (len(frame) >= 42 and frame[12:14] == b"\x08\x06"
            and frame[20:22] == b"\x00\x02" and frame[28:32] == socket.inet_aton(ip))


def magic_frame(own_mac, target_mac):
    return BROADCAST + own_mac + struct.pack("!H", ETH_P_WOL) + BROADCAST + target_mac * 16


class Link:
    """Raw frames on one interface. Raises OSError when the interface is missing or down."""

    def __init__(self, interface):
        self.interface = interface

    def answers(self, ip, tries=3, timeout=1.0):
        with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ARP)) as s:
            s.bind((self.interface, ETH_P_ARP))
            probe = arp_probe(s.getsockname()[4], ip)
            for _ in range(tries):
                s.send(probe)
                deadline = time.monotonic() + timeout
                while (left := deadline - time.monotonic()) > 0:
                    s.settimeout(left)
                    try:
                        if is_reply_from(s.recv(2048), ip):
                            return True
                    except socket.timeout:
                        break
        return False

    def wake(self, mac):
        with socket.socket(socket.AF_PACKET, socket.SOCK_RAW) as s:
            s.bind((self.interface, 0))
            frame = magic_frame(s.getsockname()[4], mac_bytes(mac))
            for _ in range(3):
                s.send(frame)


def paused_until(now=None):
    """Epoch seconds the pause ends at, or 0 when there is no active pause."""
    try:
        with open(PAUSE_FILE) as f:
            until = float(f.read())
    except (OSError, ValueError):
        return 0
    return until if until > (time.time() if now is None else now) else 0


class Watcher:
    def __init__(self, link, host, mac, gateway, after=300, every=300, max_wakes=6,
                 clock=time.monotonic, paused=paused_until):
        self.link, self.host, self.mac, self.gateway = link, host, mac, gateway
        self.after, self.every, self.max_wakes = after, every, max_wakes
        self.clock, self.paused = clock, paused
        self.down_since = self.last_wake = None
        self.wakes = 0
        self.gave_up = False
        self.state = None

    def _enter(self, state, msg):
        if state != self.state:
            self.state = state
            log(msg)

    def check(self):
        try:
            up = self.link.answers(self.host)
            own_side_ok = up or self.link.answers(self.gateway)
        except OSError as e:
            up, own_side_ok, reason = False, False, str(e)
        else:
            reason = f"gateway {self.gateway} is silent too"
        now = self.clock()

        if up:
            if self.down_since is not None:
                log(f"BACK: {self.host} answers again after {round((now - self.down_since) / 60)} min, "
                    f"{self.wakes} wake attempt(s)")
            self.down_since = self.last_wake = None
            self.wakes, self.gave_up = 0, False
            self._enter("up", f"UP: {self.host} answers")
            return
        if not own_side_ok:
            # Start over: time without a working link of our own says nothing about the host.
            self.down_since = None
            self._enter("blind", f"BLIND: cannot judge {self.host}: {reason}")
            return
        if self.down_since is None:
            self.down_since = now
        self._enter("down", f"DOWN: {self.host} is silent, {self.gateway} answers; "
                            f"waking after {round(self.after / 60)} min")
        if now - self.down_since < self.after or self.gave_up:
            return
        if self.last_wake is not None and now - self.last_wake < self.every:
            return
        if self.paused():
            return
        if self.wakes >= self.max_wakes:
            self.gave_up = True
            log(f"GAVE UP: {self.host} did not come back after {self.wakes} wake attempts")
            return
        try:
            self.link.wake(self.mac)
        except OSError as e:
            log(f"could not send the wake frame: {e}")
            return
        self.wakes += 1
        self.last_wake = now
        log(f"WAKE {self.wakes}/{self.max_wakes}: sent Wake-on-LAN to {self.mac}")


def run():
    env = os.environ
    watcher = Watcher(Link(env["WAKE_INTERFACE"]), env["WAKE_HOST"], env["WAKE_MAC"], env["WAKE_GATEWAY"],
                      after=int(env.get("WAKE_AFTER", "300")), every=int(env.get("WAKE_EVERY", "300")),
                      max_wakes=int(env.get("WAKE_MAX", "6")))
    mac_bytes(watcher.mac)
    socket.inet_aton(watcher.host), socket.inet_aton(watcher.gateway)
    interval = int(env.get("WAKE_INTERVAL", "60"))
    while True:
        watcher.check()
        time.sleep(interval)


def main(argv):
    cmd = argv[0] if argv else ""
    if cmd == "run" and len(argv) == 1:
        run()
    elif cmd == "pause" and len(argv) <= 2:
        minutes = int(argv[1]) if len(argv) == 2 else 120
        with open(PAUSE_FILE, "w") as f:
            f.write(str(time.time() + minutes * 60))
        os.chmod(PAUSE_FILE, 0o644)
        log(f"paused for {minutes} min (a reboot of this Pi ends the pause)")
    elif cmd == "resume" and len(argv) == 1:
        if os.path.exists(PAUSE_FILE):
            os.remove(PAUSE_FILE)
        log("not paused")
    elif cmd == "status" and len(argv) == 1:
        until = paused_until()
        log(f"paused until {time.strftime('%F %T', time.localtime(until))}" if until else "not paused")
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
