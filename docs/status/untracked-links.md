# Links som BlueZ holder, men bt-proxy ikke sporer

Bestilt af homeassistant (danfoss-trv-roed) 20/12-2026. Analysen:
`homeassistant/docs/research/2026-12-20-danfoss-trv-roed.md`.

## Næste skridt

1. Opfølgning omkring 3/1-2027: tæl `Opcode 0x200e`, `Closing untracked link` og hængninger over 1 t i
   hubben. Hver "Closing untracked link" kort efter en 0x200e er et udfald, der ikke skete.
2. Samme dag: tjek afhængighederne. `uv lock --upgrade --dry-run` (eller sammenlign `uv.lock`
   med PyPI) for bleak, dbus-fast og zeroconf. Er der nyt: læs bleak's release notes for
   BlueZ/connect-ændringer, kør testene, nyt tag, udrul efter README ("Updating a Pi with the
   read-only overlay") én Pi ad gangen. Derefter kvartalsvis (README, "Running as a Service").

## Rettelsen (`v1.0.3-benjagit.12`)

- **Efter et mislykket connect** (alle slags, ikke kun timeout/tabt link) ser proxyen efter 3 s på
  adressen. Står der et link i BlueZ eller kernen, og hverken et nyt forsøg eller et sporet link ejer
  adressen, lukkes det.
- **Oprydning hvert 30. s** over alle enheder, som BlueZ (`Device1.Connected`) eller kernen
  (`HCIGETCONNLIST`, LE-links i tilstand forbundet) melder forbundet. Et link, der har stået usporet
  i mindst 10 s, lukkes. Links, som proxyen forbinder til (`_connecting`) eller holder for HA
  (`_connections`), røres aldrig.
- **Lukning:** `bluetoothctl disconnect` (Device1.Disconnect). Er linket stadig i kernen 2 s efter,
  sendes HCI Disconnect (0x0406) direkte på håndtaget. Det dækker det tilfælde, hvor BlueZ ikke regner
  linket for sit eget.
- Logtekst (fast, til tælling i hubben): `Closing untracked link <MAC> (<hvorfor>, <handle N | BlueZ>)`.
  Ved HCI-vejen også: `Untracked link <MAC> still up after the BlueZ disconnect; sending HCI Disconnect`.
- Pris: BlueZ-tilstanden læses fra bleak's spejl (intet D-Bus-kald), kernen med én ioctl. Ingen
  subprocess, medmindre der faktisk skal lukkes noget.
- Slå fra: `BT_PROXY_UNTRACKED_CHECK_INTERVAL=0` i en drop-in (slår begge tjek fra).
- Kode: `bt_proxy/ble_manager.py` (`_sweep_untracked_links`, `_recheck_after_failed_connect`,
  `_close_untracked_link`). Test: `tests/test_untracked_links.py`.

## I drift

`v1.0.3-benjagit.12` på alle fire Pi'er 20/12, i både det levende og det nedre lag (overlay), uden
genstart af Pi'erne; kun `systemctl restart bt-proxy`:

| Pi | Genstart (UTC) |
|---|---|
| bt-proxy-1 | 14:41:54 |
| bt-proxy-2 | 15:13:51 |
| bt-proxy-3 | 15:15:15 |
| bt-proxy-4 | 15:16:37 |

bt-proxy-1 før/efter (connects lykkedes / forsøgt i alt): 14:05–14:41 45/86 (52 %), 14:45–15:13 36/68
(53 %). Første 12 min efter genstarten lå på 38 %; det var genstarten, ikke rettelsen (ingen lukninger, samme
fejltyper: tabt link og timeout). Alle 8 termostater på -1 blev aflæst.

Genstarten på -2 gav to tracebacks fra den gamle proces under nedlukning (BrokenPipe på D-Bus midt i et
connect). Harmløst og ikke nyt.

## Verificeret

- 20/12 15:39 lokal tid, bt-proxy-1 (bleak 3.0.2, BlueZ 5.82, kerne 6.18): `_kernel_links()` og
  `_bluez_connected()` gav i 15 målinger det samme som `hcitool con`. Proxyens egne igangværende
  forsøg (tilstand 5) blev korrekt ikke talt med.
- HCI Disconnect-vejen er ikke set mod et rigtigt forældreløst link endnu.

## Rul tilbage

`git -C /opt/bt-proxy checkout -q v1.0.3-benjagit.11` (også i `/media/root-ro/opt/bt-proxy`, se
nedenfor) og `sudo systemctl restart bt-proxy`, eller sæt `BT_PROXY_UNTRACKED_CHECK_INTERVAL=0`.

## Udrulning uden genstart af Pi'en (overlay)

```
git -C /opt/bt-proxy fetch -q --tags && git -C /opt/bt-proxy checkout -q v1.0.3-benjagit.12
sudo mount -o remount,rw /media/root-ro
git -C /media/root-ro/opt/bt-proxy fetch -q --tags && git -C /media/root-ro/opt/bt-proxy checkout -q v1.0.3-benjagit.12
sudo mount -o remount,ro /media/root-ro
sudo systemctl restart bt-proxy
```

Ingen nye afhængigheder, så `uv sync` er ikke nødvendig.
