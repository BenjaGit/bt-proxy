#!/bin/bash
# Opsætning af en Raspberry Pi som bt-proxy (BenjaGit-forken) til Home Assistant.
#
# Brug (på Pi'en, som brugeren benjamin med sudo):
#   NAME=bt-proxy-2 FRIENDLY="BT Proxy 2" NET=eth bash setup-pi.sh
#   NAME=bt-proxy-2 FRIENDLY="BT Proxy 2" NET=vlan KEEPWIFI=1 bash setup-pi.sh
#   NAME=bt-proxy-3 FRIENDLY="BT Proxy 3" NET=wifi USBWIFI=1 bash setup-pi.sh
#
# Køres via systemd-run, så det overlever, at SSH-sessionen lukker. Kopiér scriptet
# over med scp.
#
# NET:
#   eth     kabel med IoT som utagget netværk (switchportens Native VLAN / Network =
#           40 - IoT). Kun på en port, Pi'en har for sig selv. WiFi slås fra.
#   vlan    kabel, hvor Pi'en selv tagger VLAN $VLAN (standard 40) på eth0.$VLAN med
#           DHCP, og det utaggede eth0 får ingen IPv4. Brug det bag en AP-port: AP'ens
#           port skal beholde Native VLAN / Network = Default (1) og Tagged VLAN
#           Management = Allow All. Med IoT som native mister AP'ens WiFi-klienter på
#           IoT forbindelsen, og UniFi's client network override virker ikke bag en
#           AP-bro. Det utaggede eth0 slås fra til sidst; står porten stadig på IoT som
#           native, er Pi'en væk, indtil porten er rettet. WiFi slås fra.
#   wifi    WiFi skal allerede være forbundet, f.eks. via Raspberry Pi Imager: til
#           Coldberg_IoT5 (5 GHz) med den indbyggede WiFi, eller til Coldberg_IoT
#           (2,4 GHz) med USBWIFI=1. Strømsparing slås fra.
# USBWIFI=1 WiFi via en USB-adapter (f.eks. RTL8192EU, driver rtl8xxxu), så den
#           indbyggede chip kun laver Bluetooth. Den indbyggede WiFi slås fra
#           (dtoverlay=disable-wifi), og forbindelsen bindes til adapterens MAC, fordi
#           adapteren skifter navn fra wlan1 til wlan0 ved genstarten. Kræver genstart,
#           og DHCP-reservationen skal laves på den MAC, scriptet skriver ud.
# DONGLE=1  brug en USB-Bluetooth-dongle og slå den indbyggede Bluetooth fra
#           (dtoverlay=disable-bt), så dongle'en bliver hci0. Kræver genstart.
# KEEPWIFI=1 (eth/vlan) lad den indbyggede WiFi blive tændt som reserveadgang. Den
#           skal allerede være forbundet til Coldberg_IoT; kablet vinder på rute-metric.
# ARM_FREQ  max CPU-frekvens i MHz (standard 900). Proxyen bruger lidt CPU; lavere
#           frekvens holder Pi'en køligere. Strømmen falder kun ~0,06 W (målt 24/10), da
#           den alligevel står på 600 MHz i tomgang. ARM_FREQ= (tom) = Pi'ens standard.
# UPDATE_DAY  ugedag for den automatiske opdatering (bt-proxy-update, kl. 04:00), 1 = mandag
#           til 7 = søndag. Standard er tallet i NAME (bt-proxy-2 → tirsdag), så kun én proxy
#           er nede ad gangen, og en dårlig opdatering melder sig, før den næste kører.
# UPDATE_WEBHOOK  HA-webhook, der får besked, når en opdatering fejler. Tom = ingen besked.
# LOG_URL   hvor journalen sendes hen. Standard er observability-hubbens vmauth (bruger
#           LOG_USER, standard 'home'). journal-upload sender til en lokal videresender
#           (bt-proxy-journal-forward på 127.0.0.1:19533), som sætter login på og sender
#           videre over HTTP/1.1. LOG_URL= (tom) slår det fra.
# LOG_PASSWORD  adgangskoden til LOG_URL (basic auth). Kommer aldrig i git; giv den med
#           ved kørslen, f.eks. hentet på desktoppen med
#           op read 'op://Private/Observability hub/INGEST_PASSWORD_HOME'.
#           Lægges i /etc/bt-proxy/journal-auth (600 root) og gives til videresenderen som
#           systemd-credential. Tom = behold den, der allerede ligger der.
# ZIGBEE=1  del en Zigbee-dongle over nettet med ser2net: rå TCP (ingen telnet/RFC2217) på
#           ZIGBEE_PORT (standard 6638) til ZIGBEE_DEV (by-id-stien), ZIGBEE_BAUD 8N1 uden
#           flowkontrol. Kun HA_IP må forbinde. ser2net åbner først porten, når en klient
#           forbinder, så tjenesten kører også, når donglen ikke sidder i.
# QNETD=1   corosync-qnetd (tredje stemme, QDevice, til en Proxmox-cluster) på TCP 5403,
#           kun fra QNETD_PEERS (cluster-knudernes adresser, adskilt af mellemrum).
#           'pvecm qdevice setup' skriver clusterens certifikat i /etc/corosync/qnetd/nssdb.
#           Gør det med overlay slået fra; ellers er certifikatet væk efter en genstart.
# WAKE_MAC  væk en maskine med Wake-on-LAN, når den er tavs (host-wake). Tom = slået fra;
#           programmet installeres på alle Pi'er, men kører kun, hvor WAKE_MAC er sat. Kræver
#           NET=eth og, at switchporten tillader VLAN $WAKE_VLAN (standard 80) tagget ved
#           siden af det utaggede net. Pi'en får ingen IP-adresse på det VLAN.
#           WAKE_HOST og WAKE_GATEWAY er maskinens og gatewayens adresser på VLAN'et.
#           Pause under service: 'sudo host-wake pause 120' (minutter), 'sudo host-wake resume'.
# OVERLAY=1 skrivebeskyttet rod (overlayfs, raspi-config) til sidst, så USB-nøglen/
#           SD-kortet ikke slides. Alt skrevet efter genstarten ligger i RAM. Opdatering:
#           'sudo bt-proxy-overlay off' + genstart, opdatér, 'sudo bt-proxy-overlay on' +
#           genstart. Kør altid scriptet igen med overlay slået fra.
set -u
if grep -q ' / overlay ' /proc/mounts; then
  echo "Roden er skrivebeskyttet (overlay): kør 'sudo bt-proxy-overlay off', genstart og prøv igen."
  exit 1
fi
# Overlay sætter boot-partitionen ro i fstab, og den forbliver ro, når overlay slås fra.
sudo mount -o remount,rw /boot/firmware
: "${NAME:?NAME mangler, f.eks. bt-proxy-2}"
: "${FRIENDLY:?FRIENDLY mangler, f.eks. \"BT Proxy 2\"}"
: "${NET:?NET mangler: eth, vlan eller wifi}"
DONGLE="${DONGLE:-0}"
USBWIFI="${USBWIFI:-0}"
KEEPWIFI="${KEEPWIFI:-0}"
OVERLAY="${OVERLAY:-0}"
ZIGBEE="${ZIGBEE:-0}"
ZIGBEE_DEV="${ZIGBEE_DEV:-/dev/serial/by-id/usb-ITEAD_SONOFF_Zigbee_3.0_USB_Dongle_Plus_V2_20240420152910-if00}"
ZIGBEE_PORT="${ZIGBEE_PORT:-6638}"
ZIGBEE_BAUD="${ZIGBEE_BAUD:-115200}"
QNETD="${QNETD:-0}"
QNETD_PEERS="${QNETD_PEERS:-192.168.80.2 192.168.90.20}"
WAKE_MAC="${WAKE_MAC-}"
WAKE_HOST="${WAKE_HOST:-192.168.80.2}"
WAKE_GATEWAY="${WAKE_GATEWAY:-192.168.80.1}"
WAKE_VLAN="${WAKE_VLAN:-80}"
LOG_URL="${LOG_URL-https://obs-ingest.coldberg.dk:443/insert/journald}"
LOG_USER="${LOG_USER:-home}"
LOG_PASSWORD="${LOG_PASSWORD-}"
VLAN="${VLAN:-40}"
ARM_FREQ="${ARM_FREQ-900}"
UPDATE_DAY="${UPDATE_DAY:-$(echo "$NAME" | grep -o '[0-9]*$')}"
UPDATE_WEBHOOK="${UPDATE_WEBHOOK-}"
case "$UPDATE_DAY" in [1-7]) ;; *) echo "UPDATE_DAY skal være 1-7 (fik '$UPDATE_DAY')"; exit 1 ;; esac
UPDATE_WEEKDAY=$(echo Mon Tue Wed Thu Fri Sat Sun | cut -d' ' -f"$UPDATE_DAY")
[ "$USBWIFI" = 1 ] && [ "$NET" != wifi ] && { echo "USBWIFI=1 kræver NET=wifi"; exit 1; }
[ "$KEEPWIFI" = 1 ] && [ "$NET" = wifi ] && { echo "KEEPWIFI=1 giver kun mening med NET=eth eller vlan"; exit 1; }
[ "$USBWIFI" = 1 ] && [ "$DONGLE" = 1 ] && { echo "Vælg enten USBWIFI=1 eller DONGLE=1"; exit 1; }
[ -n "$WAKE_MAC" ] && [ "$NET" != eth ] && { echo "WAKE_MAC kræver NET=eth"; exit 1; }
MAC_IF=eth0
TAG="${TAG:-v1.0.3-benjagit.14}"
HA_IP="${HA_IP:-192.168.80.40}"
CFG=/boot/firmware/config.txt
REBOOT=0
UNTAGGED_CON=""
step() { echo; echo "=== $*"; }
wifi_off() {
  if [ "$KEEPWIFI" = 1 ]; then
    grep -q '^dtoverlay=disable-wifi' "$CFG" && { sudo sed -i 's/^dtoverlay=disable-wifi/#dtoverlay=disable-wifi/' "$CFG"; REBOOT=1; }
    sudo nmcli radio wifi on && echo "nmcli: wifi on (reserve)"
    nmcli -t -f NAME,DEVICE con show --active | grep wlan0 || echo "ADVARSEL: wlan0 er ikke forbundet"
    return
  fi
  # Frigiv WiFi'ens DHCP-lease først, så dens adresse kan gå til kablet med det samme.
  for c in $(nmcli -t -f UUID,TYPE con show --active | awk -F: '$2=="802-11-wireless"{print $1}'); do
    sudo nmcli con modify "$c" ipv4.dhcp-send-release yes 2>/dev/null \
      && sudo nmcli device reapply wlan0 >/dev/null 2>&1 && sleep 5
    sudo nmcli con down "$c" >/dev/null 2>&1 && echo "WiFi-forbindelsen er taget ned (lease frigivet)"
  done
  sudo nmcli radio wifi off && echo "nmcli: wifi off"
  grep -q '^dtoverlay=disable-wifi' "$CFG" || { echo 'dtoverlay=disable-wifi' | sudo tee -a "$CFG"; REBOOT=1; }
}

step "System"
# Subshell: os-release definerer selv NAME og ville overskrive vores.
(. /etc/os-release; echo "$PRETTY_NAME / $(uname -m) / kernel $(uname -r)")
vcgencmd get_throttled || true
# /etc/hosts følger ikke med hostnamectl; uden linjen advarer hvert sudo-kald med "unable to
# resolve host". Begge dele i ét sudo-kald, så sudo slår det gamle navn op, mens det findes.
# shellcheck disable=SC2016
sudo sh -c 'if grep -q "^127\.0\.1\.1" /etc/hosts; then sed -i "s/^127\.0\.1\.1.*/127.0.1.1 $1/" /etc/hosts
  else echo "127.0.1.1 $1" >> /etc/hosts; fi; hostnamectl set-hostname "$1"' sh "$NAME" \
  && echo "hostname: $NAME" && grep '^127\.0\.1\.1' /etc/hosts
CUR_FREQ=$(grep -E '^arm_freq=' "$CFG" | cut -d= -f2)
if [ "$CUR_FREQ" != "$ARM_FREQ" ]; then
  sudo sed -i '/^arm_freq=/d' "$CFG"
  [ -n "$ARM_FREQ" ] && echo "arm_freq=$ARM_FREQ" | sudo tee -a "$CFG" >/dev/null
  REBOOT=1
fi
echo "arm_freq: ${ARM_FREQ:-standard}"

step "Netværk ($NET)"
case "$NET" in
  eth)
    # Kablet skal have en adresse, før WiFi slås fra; ellers er Pi'en væk fra nettet.
    ETH_CON=$(nmcli -t -f NAME,TYPE con show | awk -F: '$2=="802-3-ethernet"{print $1; exit}')
    [ -n "$ETH_CON" ] || { echo "Ingen kabelprofil i NetworkManager"; exit 1; }
    sudo nmcli con modify "$ETH_CON" connection.autoconnect yes connection.autoconnect-retries 0 ipv4.method auto
    ip -4 addr show eth0 | grep -q inet || sudo nmcli con up "$ETH_CON" >/dev/null
    for _ in $(seq 30); do ip -4 addr show eth0 | grep -q inet && break; sleep 2; done
    ip -4 addr show eth0 | grep -q inet \
      || { echo "eth0 fik ingen IPv4; WiFi er urørt. Tjek kabel og switchport."; exit 1; }
    ip -4 -br addr show eth0
    wifi_off
    ;;
  vlan)
    wifi_off
    UNTAGGED_CON=$(nmcli -t -f NAME,TYPE,DEVICE con show | awk -F: '$2=="802-3-ethernet" && $3=="eth0"{print $1; exit}')
    [ -n "$UNTAGGED_CON" ] || { echo "Ingen aktiv kabelforbindelse på eth0"; exit 1; }
    # Uendelig DHCP-ventetid: porten kan stå forkert lige nu og blive rettet bagefter.
    VLAN_OPTS=(ipv4.method auto ipv6.method ignore connection.autoconnect yes
      connection.autoconnect-retries 0 ipv4.dhcp-timeout infinity)
    if nmcli -t -f NAME con show | grep -qx "vlan$VLAN"; then
      sudo nmcli con modify "vlan$VLAN" "${VLAN_OPTS[@]}"
    else
      sudo nmcli con add type vlan con-name "vlan$VLAN" ifname "eth0.$VLAN" dev eth0 id "$VLAN" "${VLAN_OPTS[@]}"
    fi
    echo "vlan$VLAN: eth0.$VLAN med DHCP. '$UNTAGGED_CON' mister sin IPv4 til sidst."
    ;;
  wifi)
    CON=$(nmcli -t -f NAME,TYPE con show --active | awk -F: '$2=="802-11-wireless"{print $1; exit}')
    [ -n "$CON" ] || { echo "Ingen aktiv WiFi-forbindelse. Forbind til Coldberg_IoT(5) først."; exit 1; }
    SSID=$(nmcli -g 802-11-wireless.ssid con show "$CON")
    MAC_IF=wlan0
    if [ "$USBWIFI" = 1 ]; then
      # USB-adapteren er det trådløse interface, hvis driver ikke er Pi'ens brcmfmac.
      USB_IF=""
      for d in /sys/class/net/*/wireless; do
        IF=$(basename "$(dirname "$d")")
        DRV=$(basename "$(readlink "/sys/class/net/$IF/device/driver")")
        [ "$DRV" != brcmfmac ] && { USB_IF=$IF; echo "USB-WiFi: $IF ($DRV)"; }
      done
      [ -n "$USB_IF" ] || { echo "Ingen USB-WiFi-adapter fundet (lsusb):"; lsusb; exit 1; }
      [ "$SSID" = Coldberg_IoT5 ] && { echo "Adapteren kan kun 2,4 GHz: forbind til Coldberg_IoT, ikke Coldberg_IoT5."; exit 1; }
      USB_MAC=$(cat "/sys/class/net/$USB_IF/address")
      # Bind til MAC'en, ikke navnet: adapteren hedder wlan0 efter genstarten.
      sudo nmcli con modify "$CON" connection.autoconnect-retries 0 connection.interface-name "" \
        802-11-wireless.mac-address "$USB_MAC" 802-11-wireless.cloned-mac-address permanent \
        802-11-wireless.band bg 802-11-wireless.powersave 2
      grep -q '^dtoverlay=disable-wifi' "$CFG" || { echo 'dtoverlay=disable-wifi' | sudo tee -a "$CFG"; REBOOT=1; }
      MAC_IF=$USB_IF
      echo "Forbindelsen '$CON' ($SSID) tager over på $USB_IF ved genstarten."
    else
      sudo nmcli con modify "$CON" connection.autoconnect-retries 0 802-11-wireless.band a 802-11-wireless.powersave 2
      sudo nmcli con up "$CON" >/dev/null
      iw dev wlan0 link | grep -E 'SSID|freq|signal'
      iw dev wlan0 link | awk '/freq/{exit !($2 >= 5000)}' || { echo "ADVARSEL: ikke på 5 GHz"; }
    fi
    ;;
  *) echo "Ukendt NET=$NET"; exit 1 ;;
esac

if [ "$DONGLE" = 1 ]; then
  step "USB-dongle: indbygget Bluetooth fra"
  grep -q '^dtoverlay=disable-bt' "$CFG" || { echo 'dtoverlay=disable-bt' | sudo tee -a "$CFG"; REBOOT=1; }
  sudo systemctl disable --now hciuart 2>/dev/null || true
  lsusb | grep -iE 'bluetooth|0bda:|8087:|0a12:' || echo "ADVARSEL: ingen USB-dongle fundet"
fi

step "Pakker"
sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git rfkill nftables iw curl >/dev/null && echo "git rfkill nftables iw curl ok"
sudo rfkill unblock bluetooth
bluetoothctl --version

step "BlueZ: GATT-cache kun for bundne enheder, ingen --experimental"
# Cache=always gav HA en gammel GATT-tabel uden nøglekarakteristikken under parring.
# --experimental (passiv scanning) får eTRV'er med konstant advert til at gå stale.
[ -f /etc/bluetooth/main.conf.orig ] || sudo cp /etc/bluetooth/main.conf /etc/bluetooth/main.conf.orig
if grep -qE '^#?\s*Cache\s*=' /etc/bluetooth/main.conf; then
  sudo sed -i -E 's/^#?\s*Cache\s*=.*/Cache = yes/' /etc/bluetooth/main.conf
else
  printf '\n[GATT]\nCache = yes\n' | sudo tee -a /etc/bluetooth/main.conf >/dev/null
fi
grep -E '^Cache' /etc/bluetooth/main.conf
sudo rm -f /etc/systemd/system/bluetooth.service.d/experimental.conf

step "uv"
command -v uv >/dev/null || [ -x ~/.local/bin/uv ] || curl -LsSf https://astral.sh/uv/install.sh | sh -s -- -q
~/.local/bin/uv --version

step "bt-proxy ($TAG)"
[ -d /opt/bt-proxy/.git ] || sudo git clone -q https://github.com/BenjaGit/bt-proxy.git /opt/bt-proxy
sudo chown -R "$USER": /opt/bt-proxy
# uv.lock ligger i repoet fra .13. En ældre installation har sin egen, uversionerede
# uv.lock, som checkout ellers nægter at overskrive.
git -C /opt/bt-proxy ls-files --error-unmatch uv.lock >/dev/null 2>&1 || rm -f /opt/bt-proxy/uv.lock
git -C /opt/bt-proxy fetch -q --tags && git -C /opt/bt-proxy checkout -q "$TAG"
git -C /opt/bt-proxy log -1 --format='commit %h %cd %s' --date=short
cd /opt/bt-proxy && timeout 900 ~/.local/bin/uv sync --locked -q && echo "uv sync ok"

step "systemd: bt-proxy + watchdog"
sed "s|-m bt_proxy|-m bt_proxy --name $NAME --friendly-name \"$FRIENDLY\" --adapter hci0|" /opt/bt-proxy/bt-proxy.service \
  | sudo tee /etc/systemd/system/bt-proxy.service >/dev/null
sudo tee /etc/systemd/system/bt-proxy-watchdog.service >/dev/null <<'EOF'
[Unit]
Description=Restart bluetoothd if unresponsive

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'journalctl -u bt-proxy --since "-3min" | grep -q "bluetoothd is wedged" && systemctl restart bluetooth || true'
EOF
sudo tee /etc/systemd/system/bt-proxy-watchdog.timer >/dev/null <<'EOF'
[Unit]
Description=Periodically check whether bluetoothd needs restarting

[Timer]
OnBootSec=2min
OnUnitActiveSec=2min
AccuracySec=30s

[Install]
WantedBy=timers.target
EOF

step "Netværks-watchdog: genstart efter 10 min uden gateway"
# NetworkManager kan give op på WiFi'en, og så hænger Pi'en uden net, mens dens
# BLE-forbindelser bliver holdt. En genstart redder begge dele. Tælleren ligger i /run.
sudo tee /usr/local/sbin/net-watchdog >/dev/null <<'EOF'
#!/bin/sh
F=/run/net-watchdog.fails
GW=$(ip -4 route show default | awk '{print $3; exit}')
if [ -n "$GW" ] && ping -c 3 -W 2 "$GW" >/dev/null 2>&1; then
  rm -f "$F"; exit 0
fi
N=$(( $(cat "$F" 2>/dev/null || echo 0) + 1 )); echo "$N" > "$F"
echo "ingen svar fra gateway '${GW:-ingen rute}' ($N/10)"
[ "$N" -ge 10 ] && { echo "genstarter"; systemctl reboot; }
exit 0
EOF
sudo chmod 755 /usr/local/sbin/net-watchdog
sudo tee /etc/systemd/system/net-watchdog.service >/dev/null <<'EOF'
[Unit]
Description=Reboot when the default gateway has been unreachable for 10 minutes

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/net-watchdog
EOF
sudo tee /etc/systemd/system/net-watchdog.timer >/dev/null <<'EOF'
[Unit]
Description=Check the default gateway every minute

[Timer]
OnBootSec=5min
OnUnitActiveSec=1min
AccuracySec=10s

[Install]
WantedBy=timers.target
EOF

step "Journal: i RAM, sendes til ${LOG_URL:-(slået fra)}"
sudo install -d /etc/systemd/journald.conf.d
# Plads nok i RAM til at holde et længere netværksudfald, indtil det kan sendes.
printf '[Journal]\nStorage=volatile\nRuntimeMaxUse=40M\n' | sudo tee /etc/systemd/journald.conf.d/10-volatile.conf >/dev/null
if [ -n "$LOG_URL" ]; then
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends systemd-journal-remote >/dev/null
  # Kun uploaderen; modtageren skal ikke køre her.
  sudo systemctl disable --now systemd-journal-remote.socket systemd-journal-remote.service 2>/dev/null || true
  sudo install -d /etc/systemd/journal-upload.conf.d /etc/systemd/system/systemd-journal-upload.service.d
  # Rester fra tidligere opsætninger (login i URL'en, https direkte fra journal-upload).
  sudo rm -f /etc/systemd/journal-upload.conf.d/10-victorialogs.conf \
    /etc/systemd/journal-upload.conf.d/20-tls.conf /etc/sysusers.d/bt-proxy-journal-upload.conf
  # Videresenderen: journal-upload kan kun give login i URL'en (og skriver den i journalen
  # ved fejl), og over HTTP/2 afbryder den med "Buffer space is too small to write entry".
  sudo tee /usr/local/sbin/bt-proxy-journal-forward >/dev/null <<'EOF'
#!/usr/bin/python3 -I
# Lokal videresender: systemd-journal-upload -> observability-hubben.
# - journal-upload kan kun give login som bruger:kode i URL'en og skriver URL'en i
#   journalen, når en upload fejler. Her kommer login fra en systemd-credential.
# - journal-upload (systemd 257) afbryder over HTTP/2, når curl giver en buffer, der er
#   mindre end næste posts første linje ("Buffer space is too small to write entry").
#   Her taler begge led HTTP/1.1.
# - Adgangskoden maskeres med '*' i samme længde, hvis den står i selve journalen.
import base64
import http.client
import os
import ssl
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = urllib.parse.urlsplit(os.environ["UPSTREAM"])
LISTEN = int(os.environ.get("LISTEN_PORT", "19533"))
with open(os.path.join(os.environ["CREDENTIALS_DIRECTORY"], "auth"), "rb") as f:
    CRED = f.read().strip()  # bruger:kode
AUTH = "Basic " + base64.b64encode(CRED).decode()
PW = CRED.split(b":", 1)[1]
SECRETS = sorted({PW, urllib.parse.quote(PW, safe="").encode(), AUTH.split()[1].encode()},
                 key=len, reverse=True)
KEEP = max(len(s) for s in SECRETS) - 1
CTX = ssl.create_default_context()


def redact(chunks):
    tail = b""
    for chunk in chunks:
        data = tail + chunk
        for s in SECRETS:
            data = data.replace(s, b"*" * len(s))
        if len(data) <= KEEP:
            tail = data
            continue
        out, tail = data[:len(data) - KEEP], data[len(data) - KEEP:]
        yield out
    if tail:
        yield tail


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Kun fejl logges (log_error); en linje pr. upload ville selv blive uploadet.
        pass

    def log_error(self, fmt, *args):
        print(fmt % args, file=sys.stderr, flush=True)

    def body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip(), 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return
                data = self.rfile.read(size)
                self.rfile.readline()
                yield data
        else:
            left = int(self.headers.get("Content-Length", "0"))
            while left > 0:
                data = self.rfile.read(min(left, 65536))
                if not data:
                    return
                left -= len(data)
                yield data

    def do_POST(self):
        # Kun journal-uploads eget endpoint; alt andet afvises uden at røre hubben.
        if self.path != "/upload":
            self.send_error(404)
            return
        path = UPSTREAM.path.rstrip("/") + "/upload"
        try:
            conn = http.client.HTTPSConnection(UPSTREAM.hostname, UPSTREAM.port or 443,
                                               context=CTX, timeout=120)
            conn.request("POST", path, body=redact(self.body()), encode_chunked=True, headers={
                "Authorization": AUTH,
                "Content-Type": self.headers.get("Content-Type", "application/vnd.fdo.journal"),
                "Accept": "text/plain",
                "Transfer-Encoding": "chunked",
                "User-Agent": "bt-proxy-journal-forward (" + self.headers.get("User-Agent", "") + ")",
            })
            resp = conn.getresponse()
            status, answer = resp.status, resp.read()
            conn.close()
        except Exception as e:  # noqa: BLE001 - journal-upload prøver selv igen
            self.log_error("upstream %s: %s", UPSTREAM.hostname, e)
            status, answer = 502, b"upstream error\n"
        if status >= 300:
            self.log_error("upstream svarede %d: %s", status, answer[:200].decode(errors="replace"))
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)


ThreadingHTTPServer(("127.0.0.1", LISTEN), Handler).serve_forever()
EOF
  sudo chmod 755 /usr/local/sbin/bt-proxy-journal-forward
  sudo install -d -m 700 /etc/bt-proxy
  if [ -n "$LOG_PASSWORD" ]; then
    # Via stdin, så adgangskoden aldrig står på en kommandolinje (ps).
    printf '%s:%s' "$LOG_USER" "$LOG_PASSWORD" | sudo install -m 600 /dev/stdin /etc/bt-proxy/journal-auth
    echo "login til $LOG_USER lagt i /etc/bt-proxy/journal-auth"
  elif sudo test -s /etc/bt-proxy/journal-auth; then
    echo "LOG_PASSWORD ikke givet: beholder /etc/bt-proxy/journal-auth"
  else
    echo "ADVARSEL: ingen LOG_PASSWORD og ingen /etc/bt-proxy/journal-auth; journalen sendes ikke"
  fi
  sudo tee /etc/systemd/system/bt-proxy-journal-forward.service >/dev/null <<EOF
[Unit]
Description=Videresender journalen til $LOG_URL
Wants=network-online.target
After=network-online.target

[Service]
Environment=UPSTREAM=$LOG_URL LISTEN_PORT=19533
ExecStart=/usr/local/sbin/bt-proxy-journal-forward
# Færdig først, når porten lytter, så journal-upload (After=) ikke kommer for tidligt.
ExecStartPost=/usr/bin/timeout 15 sh -c 'until ss -Hltn "sport = :19533" | grep -q .; do sleep 0.2; done'
LoadCredential=auth:/etc/bt-proxy/journal-auth
DynamicUser=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
NoNewPrivileges=yes
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
  printf '[Upload]\nURL=http://127.0.0.1:19533\n' | sudo tee /etc/systemd/journal-upload.conf.d/10-upload.conf >/dev/null
  printf '[Unit]\nWants=bt-proxy-journal-forward.service\nAfter=bt-proxy-journal-forward.service\n' \
    | sudo tee /etc/systemd/system/systemd-journal-upload.service.d/20-forward.conf >/dev/null
  printf '[Unit]\nStartLimitIntervalSec=0\n[Service]\nRestart=always\nRestartSec=30\n' \
    | sudo tee /etc/systemd/system/systemd-journal-upload.service.d/10-restart.conf >/dev/null
fi

step "Overlay-venlige systemtjenester"
# Under overlay kan roden ikke genmonteres, så systemd-remount-fs fejler, hver gang en
# tjeneste med standardafhængigheder starter (net-watchdog hvert minut). Fejlen trækker
# zram-swap med ned. Med overlay slået fra kører den som normalt.
sudo install -d /etc/systemd/system/systemd-remount-fs.service.d
printf '[Unit]\nConditionPathIsMountPoint=!/media/root-ro\n' \
  | sudo tee /etc/systemd/system/systemd-remount-fs.service.d/10-skip-on-overlay.conf >/dev/null
# Kun komprimeret swap i RAM. rpi-swaps standard (zram + /var/swap) kopierer under overlay
# swapfilen op i RAM-overlayet og fylder det.
sudo install -d /etc/rpi/swap.conf.d
printf '[Main]\nMechanism=zram\n' | sudo tee /etc/rpi/swap.conf.d/10-zram-only.conf >/dev/null
sudo swapoff /var/swap 2>/dev/null; sudo rm -f /var/swap
# Disse skriver kun til RAM under overlay og er væk ved næste genstart.
for t in apt-daily apt-daily-upgrade man-db e2scrub_all fstrim; do
  sudo systemctl disable --now "$t.timer" 2>/dev/null || true
done
echo "remount-fs springes over under overlay; swap kun zram; apt-daily, apt-daily-upgrade, man-db, e2scrub_all og fstrim er slået fra"

step "Automatisk opdatering: hver $UPDATE_WEEKDAY kl. 04:00"
# Under overlay kræver en opdatering to genstarte: overlay fra, opdatér, overlay til.
# Markøren ligger på boot-partitionen, som overlever genstarten. Den tæller forsøg, så
# en opdatering, der hænger eller afbrydes, opgives efter to forsøg, og overlay altid
# slås til igen.
printf 'WEBHOOK_URL=%s\n' "$UPDATE_WEBHOOK" | sudo tee /etc/bt-proxy-update.conf >/dev/null
sudo tee /usr/local/sbin/bt-proxy-update >/dev/null <<'EOF'
#!/bin/sh
# check: under overlay, slå overlay fra og genstart, hvis der er opdateringer.
# resume: efter genstarten, opdatér, slå overlay til og genstart.
set -u
MARK=/boot/firmware/bt-proxy-update.pending
WEBHOOK_URL=""
[ -f /etc/bt-proxy-update.conf ] && . /etc/bt-proxy-update.conf
overlay() { grep -q ' / overlay ' /proc/mounts; }
fail() {
  echo "FEJL: $1"
  [ -n "$WEBHOOK_URL" ] && curl -s -m 15 -X POST -H 'Content-Type: application/json' \
    -d "{\"host\":\"$(hostname)\",\"result\":\"fejl\",\"detail\":\"$1\"}" "$WEBHOOK_URL" >/dev/null
  return 0
}
case "${1:-}" in
  check)
    overlay || { echo "roden er skrivbar (manuel vedligeholdelse?); springer over"; exit 0; }
    [ -e "$MARK" ] && { echo "markør findes allerede; springer over"; exit 0; }
    timeout 600 apt-get update -qq || { fail "apt-get update fejlede"; exit 1; }
    N=$(apt-get -s full-upgrade | grep -c '^Inst ')
    [ "$N" -eq 0 ] && { echo "ingen opdateringer"; exit 0; }
    echo "$N pakker kan opdateres; slår overlay fra og genstarter"
    mount -o remount,rw /boot/firmware && echo 0 > "$MARK" && sync
    mount -o remount,ro /boot/firmware 2>/dev/null
    bt-proxy-overlay off || { fail "overlay kunne ikke slås fra"; exit 1; }
    systemctl reboot
    ;;
  resume)
    [ -e "$MARK" ] || exit 0
    if overlay; then
      mount -o remount,rw /boot/firmware; rm -f "$MARK"; sync
      fail "overlay blev ikke slået fra; opdatering opgivet"; exit 1
    fi
    # fstab monterer boot-partitionen ro, også med overlay slået fra; kerne-,
    # firmware- og initramfs-opdateringer skriver dertil.
    mount -o remount,rw /boot/firmware
    A=$(( $(cat "$MARK" 2>/dev/null || echo 0) + 1 )); echo "$A" > "$MARK"; sync
    if [ "$A" -gt 2 ]; then
      fail "opdatering opgivet efter 2 afbrudte forsøg"
    else
      export DEBIAN_FRONTEND=noninteractive
      OPTS="-y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"
      # shellcheck disable=SC2086
      if timeout 600 dpkg --configure -a && timeout 600 apt-get update -qq \
        && timeout 3600 apt-get $OPTS full-upgrade; then
        # shellcheck disable=SC2086
        apt-get $OPTS autoremove; apt-get clean
        echo "opdatering ok"
      else
        fail "apt full-upgrade fejlede (forsøg $A)"
      fi
    fi
    rm -f "$MARK"; sync
    bt-proxy-overlay on
    systemctl reboot
    ;;
  *) echo "brug: bt-proxy-update check|resume"; exit 2 ;;
esac
EOF
sudo chmod 755 /usr/local/sbin/bt-proxy-update
sudo tee /etc/systemd/system/bt-proxy-update.service >/dev/null <<'EOF'
[Unit]
Description=Weekly apt upgrade under overlay (turns overlay off and reboots if needed)
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/bt-proxy-update check
EOF
sudo tee /etc/systemd/system/bt-proxy-update.timer >/dev/null <<EOF
[Unit]
Description=Weekly bt-proxy update check

[Timer]
OnCalendar=$UPDATE_WEEKDAY *-*-* 04:00:00
Persistent=false

[Install]
WantedBy=timers.target
EOF
sudo tee /etc/systemd/system/bt-proxy-update-resume.service >/dev/null <<'EOF'
[Unit]
Description=Finish a pending bt-proxy update after the reboot
ConditionPathExists=/boot/firmware/bt-proxy-update.pending
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
TimeoutStartSec=90min
ExecStart=/usr/local/sbin/bt-proxy-update resume
# Dræbt eller fejlet: genstart, så næste forsøg (eller opgivelsen) slår overlay til igen.
ExecStopPost=/bin/sh -c '[ "$SERVICE_RESULT" = success ] || systemctl reboot'

[Install]
WantedBy=multi-user.target
EOF
echo "bt-proxy-update.timer: hver $UPDATE_WEEKDAY kl. 04:00; besked ved fejl: ${UPDATE_WEBHOOK:-(ingen)}"

if [ "$ZIGBEE" = 1 ]; then
  step "ser2net: Zigbee-dongle på TCP $ZIGBEE_PORT"
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ser2net >/dev/null && echo "ser2net ok"
  [ -f /etc/ser2net.yaml.orig ] || sudo cp /etc/ser2net.yaml /etc/ser2net.yaml.orig 2>/dev/null || true
  sudo tee /etc/ser2net.yaml >/dev/null <<EOF
%YAML 1.1
---
# Skrevet af bt-proxy's setup-pi.sh (ZIGBEE=1).
# Rå TCP til Zigbee-donglen. Porten åbnes, når en klient forbinder, og lukkes igen
# bagefter, så ser2net kører også, når donglen ikke sidder i. 'local' = ingen
# modemstyrelinjer; ingen rtscts/xonxoff = ingen flowkontrol.
connection: &zigbee
  accepter: tcp,$ZIGBEE_PORT
  connector: serialdev,$ZIGBEE_DEV,${ZIGBEE_BAUD}n81,local
  enable: on
  options:
    kickolduser: true
EOF
fi

if [ "$QNETD" = 1 ]; then
  step "corosync-qnetd: QDevice på TCP 5403"
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq corosync-qnetd >/dev/null && echo "corosync-qnetd ok"
fi

step "host-wake: $([ -n "$WAKE_MAC" ] && echo "væk $WAKE_HOST på VLAN $WAKE_VLAN" || echo "installeret, slået fra")"
if [ -f /opt/bt-proxy/deploy/host-wake.py ]; then
  sudo install -m 755 /opt/bt-proxy/deploy/host-wake.py /usr/local/sbin/host-wake
  sudo tee /etc/systemd/system/host-wake.service >/dev/null <<EOF
[Unit]
Description=Wake $WAKE_HOST with Wake-on-LAN when it goes silent
Wants=network-online.target
After=network-online.target

[Service]
Environment=WAKE_INTERFACE=eth0.$WAKE_VLAN WAKE_HOST=$WAKE_HOST WAKE_GATEWAY=$WAKE_GATEWAY WAKE_MAC=$WAKE_MAC
ExecStart=/usr/local/sbin/host-wake run
DynamicUser=yes
AmbientCapabilities=CAP_NET_RAW
CapabilityBoundingSet=CAP_NET_RAW
RestrictAddressFamilies=AF_PACKET AF_UNIX
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
NoNewPrivileges=yes
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF
elif [ -n "$WAKE_MAC" ]; then
  echo "$TAG har ikke deploy/host-wake.py; vælg et nyere TAG"; exit 1
fi
if [ -n "$WAKE_MAC" ]; then
  # Kun lag 2: ingen adresse på VLAN'et, så Pi'en kan ikke nås eller selv nå noget dér.
  WAKE_OPTS=(ipv4.method disabled ipv6.method disabled connection.autoconnect yes connection.autoconnect-retries 0)
  if nmcli -t -f NAME con show | grep -qx host-wake; then
    sudo nmcli con modify host-wake vlan.id "$WAKE_VLAN" connection.interface-name "eth0.$WAKE_VLAN" "${WAKE_OPTS[@]}"
  else
    sudo nmcli con add type vlan con-name host-wake ifname "eth0.$WAKE_VLAN" dev eth0 id "$WAKE_VLAN" "${WAKE_OPTS[@]}"
  fi
  sudo nmcli con up host-wake >/dev/null && ip -br addr show "eth0.$WAKE_VLAN"
else
  sudo systemctl disable --now host-wake 2>/dev/null || true
  nmcli -t -f NAME con show | grep -qx host-wake && sudo nmcli con delete host-wake
fi

step "nftables: 6053 kun fra HA ($HA_IP)$([ "$ZIGBEE" = 1 ] && echo ", $ZIGBEE_PORT kun fra HA")$([ "$QNETD" = 1 ] && echo ", 5403 kun fra $QNETD_PEERS")"
# accept + drop pr. port, så også IPv6 til porten afvises.
{
  echo '#!/usr/sbin/nft -f'
  echo 'flush ruleset'
  echo 'table inet filter {'
  echo '  chain input {'
  echo '    type filter hook input priority 0; policy accept;'
  echo '    iif "lo" accept'
  [ -n "$WAKE_MAC" ] && echo "    iifname \"eth0.$WAKE_VLAN\" drop"
  echo "    tcp dport 6053 ip saddr $HA_IP accept"
  echo '    tcp dport 6053 drop'
  if [ "$ZIGBEE" = 1 ]; then
    echo "    tcp dport $ZIGBEE_PORT ip saddr $HA_IP accept"
    echo "    tcp dport $ZIGBEE_PORT drop"
  fi
  if [ "$QNETD" = 1 ]; then
    echo "    tcp dport 5403 ip saddr { $(echo $QNETD_PEERS | sed 's/  */, /g') } accept"
    echo '    tcp dport 5403 drop'
  fi
  echo '  }'
  echo '}'
} | sudo tee /etc/nftables.conf >/dev/null
sudo nft -c -f /etc/nftables.conf || { echo "nftables.conf er ugyldig"; exit 1; }

step "Start"
sudo systemctl daemon-reload
sudo systemctl restart systemd-journald bluetooth
UNITS="nftables bt-proxy bt-proxy-watchdog.timer net-watchdog.timer bt-proxy-update.timer"
sudo systemctl enable bt-proxy-update-resume.service 2>&1 | grep -v '^Created symlink' || true
[ -n "$LOG_URL" ] && UNITS="$UNITS bt-proxy-journal-forward systemd-journal-upload"
[ "$ZIGBEE" = 1 ] && UNITS="$UNITS ser2net"
[ "$QNETD" = 1 ] && UNITS="$UNITS corosync-qnetd"
[ -n "$WAKE_MAC" ] && UNITS="$UNITS host-wake"
# shellcheck disable=SC2086
sudo systemctl enable --now $UNITS 2>&1 | grep -v '^Created symlink' || true
[ -n "$LOG_URL" ] && sudo systemctl restart bt-proxy-journal-forward systemd-journal-upload
# enable --now genindlæser ikke en tjeneste, der allerede kører.
sudo nft -f /etc/nftables.conf
[ "$ZIGBEE" = 1 ] && sudo systemctl restart ser2net
[ -n "$WAKE_MAC" ] && sudo systemctl restart host-wake
sleep 15
# shellcheck disable=SC2086
systemctl is-active bluetooth $UNITS
sudo nft list ruleset | grep dport
[ "$ZIGBEE" = 1 ] && { ss -Hltn "sport = :$ZIGBEE_PORT" | grep -q . && echo "ser2net lytter på $ZIGBEE_PORT" || echo "ADVARSEL: intet lytter på $ZIGBEE_PORT"; ls -l "$ZIGBEE_DEV" 2>/dev/null || echo "Zigbee-donglen sidder ikke i ($ZIGBEE_DEV findes ikke)"; }
[ "$QNETD" = 1 ] && { ss -Hltn "sport = :5403" | grep -q . && echo "qnetd lytter på 5403" || echo "ADVARSEL: intet lytter på 5403"; }
journalctl -u bt-proxy -n 15 --no-pager
[ -n "$WAKE_MAC" ] && journalctl -u host-wake -n 5 --no-pager
ip -4 -br addr | grep -v '^lo'
ip link show "$MAC_IF" | awk -v i="$MAC_IF" '/ether/{print i, "MAC (til DHCP-reservation):", $2}'
[ "$USBWIFI" = 1 ] && echo "Bluetooth bliver på den indbyggede chip (hci0); tjek efter genstarten: ls /sys/class/bluetooth"
if [ -n "$UNTAGGED_CON" ]; then
  # Til sidst, så alt ovenfor er skrevet ud, før en forkert sat port tager Pi'en af nettet.
  step "Utagget eth0 ('$UNTAGGED_CON'): ingen IPv4"
  sudo nmcli con modify "$UNTAGGED_CON" ipv4.method disabled ipv6.method ignore
  sudo nmcli con up "$UNTAGGED_CON" >/dev/null
  sleep 10
  ip -4 -br addr | grep -v '^lo'
  ip -4 addr show "eth0.$VLAN" | grep -q inet \
    || echo "ADVARSEL: eth0.$VLAN har ingen IP endnu. AP-/switchporten skal have Native VLAN / Network = Default (1) og Tagged VLAN Management = Allow All."
fi
step "bt-proxy-overlay (skrivebeskyttet rod)"
sudo tee /usr/local/sbin/bt-proxy-overlay >/dev/null <<'EOF'
#!/bin/sh
# on|off|status: skrivebeskyttet rod via raspi-config. Virker ved næste genstart.
case "$1" in
  on)  raspi-config nonint do_overlayfs 0 && echo "overlay slås TIL ved næste genstart" ;;
  off) raspi-config nonint do_overlayfs 1 && echo "overlay slås FRA ved næste genstart" ;;
  status) grep -q ' / overlay ' /proc/mounts && echo "nu: overlay (skrivebeskyttet)" || echo "nu: skrivbar" ;;
  *) echo "brug: bt-proxy-overlay on|off|status"; exit 2 ;;
esac
EOF
sudo chmod 755 /usr/local/sbin/bt-proxy-overlay
if [ "$OVERLAY" = 1 ]; then
  sudo bt-proxy-overlay on
  REBOOT=1
fi
[ "$REBOOT" = 1 ] && echo && echo ">>> Kræver genstart: kør 'sudo reboot'."
exit 0
