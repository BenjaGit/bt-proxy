# bt-proxy-4 (før slice0-test-device)

## Næste skridt

1. Benjamin tager netværkskablet ud og flytter Pi'en. Indtil da: en genstart med kablet i
   bringer eth0 (192.168.50.x, metric 100) tilbage som standardrute, og HA mister proxyen
   (asymmetrisk routing). eth0 er kun koblet fra i runtime (`nmcli device disconnect eth0`).
2. Evt. i homeassistant-repoet: kort til bt-proxy-4 på `/lovelace/termostat-proxy`.
3. Slet denne fil.

## Gjort 21/11

- Pi 3B+, Trixie. `NAME=bt-proxy-4 FRIENDLY="BT Proxy 4" NET=wifi OVERLAY=1`, tag
  `v1.0.3-benjagit.11`, opdatering torsdag kl. 04. Overlay til, alle tjenester aktive.
- WiFi: `Coldberg_IoT5`, strømsparing fra. WiFi-MAC `b8:27:eb:1d:81:d3`, Bluetooth-MAC
  `B8:27:EB:E2:7E:2C`. Adresse 192.168.41.7 (41 - IoT Cloud): reservation + Network Override
  i UniFi, lavet af homeassistant-agenten, som også tilføjede .41.7 i de to SSH-firewallregler
  og oprettede ESPHome-enheden "BT Proxy 4" i HA. HA er forbundet (set i bt-proxy-loggen).
- `~/.ssh/config`: `bt-proxy-4` = 192.168.41.7 i BT-proxy-blokken.
- WiFi-profil, `/etc/bt-proxy/journal-auth` og `/etc/bt-proxy-update.conf` er kopieret fra
  bt-proxy-1. `/etc/hosts` rettet i hånden fra slice0-test-device til bt-proxy-4 (scriptet gør
  det ikke; `sudo` advarede "unable to resolve host").
- Den gamle WiFi-profil `netplan-wlan0-slice0-test` ligger der stadig (autoconnect yes).
- Temperatur 65 °C også ved 900 MHz; blød temperaturgrænse blev ramt under installationen.
