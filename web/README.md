# whereplane.xyz web

The whereplane.xyz website: home, coverage map, feeder list, a page per feeder, staff page.
Django + Postgres behind Caddy, plus a collector that reads the live readsb. Its own compose project (`whereplane-web`), deployed separately from the `globe` stack in
the repository root. Same shape as PantsForBirds/adsbee-aero.

| URL | Contents |
|---|---|
| `/` | What whereplane is, live numbers, coverage preview, "feed with your ADSBee" |
| `/coverage/` | Coverage by altitude band, 3D slabs or flat, click a cell → its feeders |
| `/feeders/` | Every feeder: ● online / ○ offline, msgs/s, aircraft now, range, last seen |
| `/feeder/<uuid>/` | Status, uptime, rates, aircraft, range per band, 24h/7d/30d charts, its coverage, globe link |
| `/staff/` | Superusers: allow/deny lists, what readsbee rejected or flagged, rename/hide feeders |
| `/admin/` | Django admin (sign-in for `/staff/` too) |
| `/api/live.json`, `/api/coverage.json`, `/api/cell.json`, `/api/network.json`, `/api/feeder/<uuid>/series.json` | What the pages draw |

## Architecture

```
browser -> birdbox nginx :443 (TLS) -> whereplane.server:8190 -> caddy (web)
             caddy  -> site (Django, gunicorn, whitenoise) -> db (Postgres)
collector (same image) -> http://host.docker.internal:80 (globe: tar1090 nginx -> readsb), read-only
site -> ${WHEREPLANE_FEEDERS_DIR}/allow.txt, deny.txt  (read by readsbee)
```

## Data: how per-feeder numbers are measured

readsb (wiedehopf, built `WITH_UUIDS=yes`) keeps, per aircraft, the receiver UUIDs that sent it a
position in the last minute (for aircraft without an ADS-B position: any message). Its API answers
`/re-api/?all&filter_uuid=<uuid>` with the aircraft that receiver fed in the last 2 × json_interval
(2 s). Nothing else in stock readsb maps aircraft to receivers: aircraft.json has no receiver IDs
unless built with `PRINT_UUIDS`, and `TRACKS_UUID` only keeps the last one.

So the collector (`feeders/collector.py`, `python manage.py collect`), every 10 s:

1. `GET /data/clients.json`: one row per connection; summed per UUID (msgs/s, positions/s,
   kbit/s, connection time). The address column is never stored.
2. `GET /data/stats.json`: network aircraft, messages/s, positions/s.
3. Per connected feeder, `GET /re-api/?all&filter_uuid=<uuid>`: its aircraft. Each aircraft with
   a direct ADS-B position (`adsb_icao`, `adsb_icao_nt`, `adsb_other`; not TIS-B/ADS-R, which
   ground stations rebroadcast, nor MLAT) less than 5 s old adds a hit to its 0.1° cell in its
   altitude band (ground, <1k, 1–3k, 3–10k, 10–20k, 20–30k, 30k+ ft, barometric). Left out: aircraft with failing GPS
   (geometric altitude 3,100 ft or more off the barometric one), and for 10 minutes one whose position jumped.

Every minute: feeders' live state and coverage cells (upsert: last seen, hits). Every 5 min:
samples for the charts and distinct aircraft per day. Hourly: pruning (cells 31 d, samples 35 d)
and, some feeders a minute, each feeder's rough location, used only to measure range and never shown.

**Range** (`readsb.band_ranges`): typical is the median distance of the hits in the picked window, farthest their 98th
percentile. No feeder tells us where it is, so distances start at an estimate: the middle of the cells heard in each
band, each cell counted once, low bands weighing more, with a likely error from how well the bands agree (median 8 km).
A distance under twice that error shows as `?`. Hits beyond radio line of sight for their altitude don't count.
Hits per window are in `RangeHits`: a feeder's cells packed per 10 minutes, joined into hours after 2 h and days after
8 d, kept 31 d. Days before that table existed are an estimate: each cell's total spread over the days it was heard.

It is a sample: a feeder's coverage fills in over minutes, which is what the map needs. With 69
feeders a round is 71 requests and about 0.25 s; the load on whereplane.server is in the PR.

**What readsbee could export instead** (cheaper and exact): a per-receiver coverage file, e.g.
`/run/readsb/coverage.json` rewritten every 60 s:

```json
{"now": 1793919125, "cell_deg": 0.1,
 "bands_ft": [null, 1000, 3000, 10000, 20000, 30000],
 "receivers": {"bee0003c-a8bd-5d38-bee0-003ca8bd5d38": {
     "cells": [[lat_i, lon_i, band, positions], ...],
     "aircraft": 34, "positions": 2312, "messages": 12904}}}
```

counting every accepted direct ADS-B position (after CPR/speed checks) per receiver since the last
write, `lat_i = floor((lat + 90) / cell_deg)`, `lon_i = floor((lon + 180) / cell_deg)`, band 0 =
on the ground. The collector would then read one file per minute instead of 70 API calls per 10 s.
Later: ADS-L, Remote ID and UAT counts per receiver in the same file (the feeder page has slots).

## Allow / deny lists

`/staff/` and the admin write `allow.txt` and `deny.txt` in `WHEREPLANE_FEEDERS_DIR` (compose
default `../feeders`, the repository root's `feeders/`): a comment header, then one UUID per line
with an optional `# note`. Each change rewrites both files by temp file + rename, so readsbee never
reads half a file; mount the folder into `globe`, not the single files. The database is the source:
hand edits to the files are overwritten. They are not in git (`.gitignore`); `feeders/*.txt.example` hold the headers.

**Unset IDs** (`WHEREPLANE_UNSET_IDS`, default `bee00000-0000-0000-bee0-000000000000`): one ID several bees share
because their device ID was never set. Accepted and collected, left off public lists and maps, tagged on `/staff/`; its
`/feeder/<uuid>/` page shows only a notice asking the owner to contact support (`WHEREPLANE_SUPPORT_EMAIL`).

Which feeders are accepted is readsbee's decision; this site doesn't judge IDs. readsbee writes `readsbee.json`
to its `--net-uuid-status-dir` every 10 s (rejected UUIDs with reason and connections, per-receiver state and reuse
flags; no addresses). Bind that folder into the web stack read-only (`WHEREPLANE_READSBEE_STATUS_DIR`, default
`/opt/readsbee-status`, mounted at `/readsbee-status`). `/staff/` shows rejected and flagged feeders from it, with allow /
deny buttons; public pages never show it. A missing file shows as "no readsbee status".

## Run it

```sh
cp .env.whereplane.sample .env.whereplane     # fill in the secret key and DB password
ln -s .env.whereplane .env                    # compose reads .env for the ${...} in compose.yml
docker compose up -d --build
docker compose exec site python manage.py createsuperuser
docker compose --profile test run --rm --build site-test     # tests, against Postgres
```

Tests without docker: `cd python/whereplane_web && pip install -r ../requirements.txt -r ../requirements-dev.txt && pytest` (SQLite).

Settings (`.env.whereplane`): `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`,
`DJANGO_CSRF_TRUSTED_ORIGINS`, `WHEREPLANE_HTTPS_ONLY` (0 for a plain-http preview),
`POSTGRES_*`, `WHEREPLANE_HTTP_BIND` / `WHEREPLANE_HTTP_PORT` (default 127.0.0.1:8190), `WHEREPLANE_TRUSTED_PROXIES`
(whose X-Forwarded-For Caddy believes),
`WHEREPLANE_READSB_URL`, `WHEREPLANE_POLL_SECONDS`, `WHEREPLANE_FEEDERS_DIR`,
`WHEREPLANE_READSBEE_STATUS_DIR` (host folder mounted read-only at /readsbee-status).

## Deployment

Live since 2026-11-06 on whereplane.server, `~/git-checkouts/whereplane-xyz/web` (compose project
`whereplane-web`), bound to 10.42.1.104:8190. birdbox nginx (`birdbox-docker/nginx/whereplane.xyz.conf`)
proxies whereplane.xyz to it; `WHEREPLANE_TRUSTED_PROXIES=10.42.1.225/32`, `WHEREPLANE_HTTPS_ONLY=1`.
Staff password: `web/secret/ADMIN_PASSWORD` on the server (not in git).
Update: `git pull && docker compose up -d --build`.
Rollback: in that nginx block, `proxy_pass http://whereplane-wordpress-site;` and reload (WordPress still runs).

## Look

pantsforbirds.com's (PantsForBirds/wordPRess, `pfb-storefront`): its tokens, forest header and footer with the green
band, yellow links, the dark hero with the yellow stats bar, Source Sans. Behind the header, the home hero and the
footer runs the theme's live traffic map, `static/feeders/js/site-traffic.js`, ported from the theme's
`assets/js/site-traffic.js` (aircraft from globe.whereplane.xyz's `/re-api/` over the faint pfb-tiles v2 map; still frame
for reduced motion, pauses offscreen). The coverage map draws the same pfb-tiles v2 vector tiles (z0-z9; z10 near the
stations is not used, so every zoom overzooms z9).

Vendored, no CDN: MapLibre GL 6.14 (BSD-3), uPlot 1.6.32 (MIT) copied from adsbee-aero, Source Sans 3 (OFL,
@fontsource-variable/source-sans-3 5.2.8). Coverage colors: tar1090's altitude colors at each band's middle (`--band-*` in site.css), as on the globe and adsbee.aero's range maps.
3D coverage slabs run from each band's true bottom to top altitude, heights times one page factor (shown as `↕ ×N` under
the 3D button), picked as adsbee.aero's swarm range map does (`static/feeders/js/coverage_shapes.js`): the band below
which 90 % of heard cells lie reaches about 60 % of the reference range (the feeder's farthest on its page, the 90th
percentile of the feeders' farthest on /coverage/), rounded down to 1, 2, 3, 5, 10, 15, 20, 30, 50 or 100.
