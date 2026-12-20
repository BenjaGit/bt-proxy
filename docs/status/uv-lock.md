# uv.lock i repoet, samme afhængigheder på alle fire Pi'er

## Næste skridt

Udrul `v1.0.3-benjagit.13` til bt-proxy-1, verificér, derefter -2, -3 og -4.
Slet filen, når alle fire kører de låste versioner.

## Hvorfor

`pyproject.toml` har kun minimumsversioner. Hver Pi havde sin egen uversionerede
`uv.lock` fra den dag, den blev sat op, så versionerne drev fra hinanden
(20/12-2026: -1/-2/-3 bleak 3.0.2 + zeroconf 0.151.5, -4 bleak 3.1.0 + zeroconf 0.154.0).

## Låst (Python 3.13 på Pi'erne)

bleak 3.1.0, dbus-fast 5.2.0, zeroconf 0.154.1, ifaddr 0.2.0. 54 tests grønne mod dem.

## Udrulning uden genstart (overlay)

Repoets egen vej for afhængigheder er overlay fra, genstart, `setup-pi.sh`, overlay
til, genstart. I stedet: `uv sync` i det levende lag, og `.venv` spejles ned i det
nederste lag (samme sti `/opt/bt-proxy/.venv` efter genstart).

```
cd /opt/bt-proxy
mv uv.lock ~/uv.lock.pre13          # den gamle, uversionerede (rollback)
git fetch -q --tags && git checkout -q v1.0.3-benjagit.13
~/.local/bin/uv sync --locked -q
sudo mount -o remount,rw /media/root-ro
L=/media/root-ro/opt/bt-proxy
mv $L/uv.lock /media/root-ro/home/benjamin/uv.lock.pre13   # overlever genstart
git -C $L fetch -q --tags && git -C $L checkout -q v1.0.3-benjagit.13
rsync -a --delete /opt/bt-proxy/.venv/ $L/.venv/
diff -rq --exclude=__pycache__ /opt/bt-proxy/.venv $L/.venv   # skal være tom
sudo mount -o remount,ro /media/root-ro
sudo systemctl restart bt-proxy
```

## Rollback

Koden i `.13` er den samme som i `.12`; kun låsefilen er ny. Ved problemer med de
nye versioner: læg den gamle `uv.lock` tilbage (gemt som `~/uv.lock.pre13` på hver
Pi, også i det nederste lag), `uv sync --frozen`, spejl `.venv` ned som ovenfor, og
genstart bt-proxy.

## I drift

| Pi | Tag | Tid (UTC) | bleak / zeroconf |
|---|---|---|---|
