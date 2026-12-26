# host-wake: bt-proxy-2 vækker nuc-pve

Bestilt af Benjamin 26/12-2026, fordi NUC'en slukker brat (homeassistant-memory `nuc-pve-frys`).
Valgt: kun bt-proxy-2 vækker (kabel, eget ben på VLAN 80). Fravalgt: alle fire via UniFi's API, fordi
hver Pi så skulle have en nøgle til hele netværket.

## Næste skridt

Koden er på `main` og i tagget `v1.0.3-benjagit.14`, testet på laptoppen (enhedstest + rigtige
frames i et netværks-namespace). Intet er udrullet. Udrulning, helst når Benjamin er hjemme (Zigbee går
ned undervejs):

1. UniFi: UDM'ens port 2 (bt-proxy-2) skal beholde Native VLAN / Network = 41 - IoT Cloud og have
   VLAN 80 tagget. Profilen "IoT Cloud" deles med Sure Petcare- og Aquarea-porten og blokerer taggede
   net, så lav en egen profil; ret ikke den fælles. Opdatér HA's porttabel (portvagt).
2. bt-proxy-2: overlay fra + genstart, kør `setup-pi.sh` med de samme valg som i
   `bt-proxy-2-kabel-zigbee-qnetd.md` plus `WAKE_MAC=<NUC'ens MAC>`, overlay til + genstart.
3. Test: loggen skal vise `UP`. Luk NUC'en pænt ned, og se `DOWN` → `WAKE 1/6` → `BACK`.
4. De tre andre Pi'er får programmet (slået fra) ved deres næste opdatering til .14.
