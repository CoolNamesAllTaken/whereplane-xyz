"""
What readsb (wiedehopf, built WITH_UUIDS) tells us about each feeder, as plain functions so the
tests need no network and no database.

Per-feeder attribution in stock readsb: every aircraft keeps the receiver IDs that sent it a
position (or, without an ADS-B position, any message) in the last minute, with times.
`/re-api/?all&filter_uuid=<uuid>` returns the aircraft that this receiver fed within the last
2 × json_interval (2 s here). Polling that per feeder samples "who hears what, where".
`/data/clients.json` has one row per connection: receiver UUID, address (never stored), msgs/s,
positions/s. Nothing else in stock readsb maps aircraft to receivers.
"""
from __future__ import annotations

import math
import re
import struct
from dataclasses import dataclass, field

# ─── Altitude bands ────────────────────────────────────────────────────────────
# (key, label, low ft, high ft). Band 0 is "on the ground" (alt_baro == "ground").
BANDS = (
    ('gnd', 'gnd', None, None),
    ('lt1k', '<1k', None, 1000),
    ('1k', '1–3k', 1000, 3000),
    ('3k', '3–10k', 3000, 10000),
    ('10k', '10–20k', 10000, 20000),
    ('20k', '20–30k', 20000, 30000),
    ('30k', '30k+', 30000, None),
)
NUM_BANDS = len(BANDS)
BAND_TIPS = ('On the ground', 'Below 1,000 ft', '1,000–3,000 ft', '3,000–10,000 ft',
             '10,000–20,000 ft', '20,000–30,000 ft', 'Above 30,000 ft')
# Representative altitude per band (ft).
BAND_MID_FT = (0, 500, 2000, 6500, 15000, 25000, 36000)


def band_of(aircraft: dict) -> int | None:
    """Band index from barometric altitude (geometric if there is none); None if unknown."""
    alt = aircraft.get('alt_baro')
    if alt == 'ground':
        return 0
    if not isinstance(alt, (int, float)):
        alt = aircraft.get('alt_geom')
    if not isinstance(alt, (int, float)):
        return None
    for b in range(NUM_BANDS - 1, 0, -1):
        low = BANDS[b][2]
        if low is None or alt >= low:
            return b
    return 1


# ─── Grid cells ────────────────────────────────────────────────────────────────
# 0.1° cells, indexed from the south-west corner of the world so indices are never negative
# (integer division then floors in SQL and Python alike). Coarser maps merge 2×2, 4×4... cells.
CELL_DEG = 0.1
LAT_CELLS = 1800
LON_CELLS = 3600


def cell_of(lat: float, lon: float) -> tuple[int, int]:
    # rounded first: (35.2 + 90) / 0.1 is 1251.9999999999998 in floating point, which would floor to the row below
    lat_i = min(max(int(math.floor(round((lat + 90.0) / CELL_DEG, 6))), 0), LAT_CELLS - 1)
    lon_i = int(math.floor(round((lon + 180.0) / CELL_DEG, 6))) % LON_CELLS
    return lat_i, lon_i


def cell_bounds(lat_i: int, lon_i: int, res: int = 1) -> tuple[float, float, float, float]:
    """(south, west, north, east) of cell (lat_i, lon_i) at `res` × CELL_DEG."""
    step = CELL_DEG * res
    south = lat_i * step - 90.0
    west = lon_i * step - 180.0
    return round(south, 6), round(west, 6), round(south + step, 6), round(west + step, 6)


def cell_center(lat_i: int, lon_i: int, res: int = 1) -> tuple[float, float]:
    s, w, n, e = cell_bounds(lat_i, lon_i, res)
    return (s + n) / 2, (w + e) / 2


# ─── Positions that count as coverage ─────────────────────────────────────────
# Only direct ADS-B: TIS-B and ADS-R are rebroadcast by ground stations, so hearing them says
# nothing about hearing the aircraft's own position; MLAT and Mode S positions aren't heard either.
DIRECT_TYPES = frozenset({'adsb_icao', 'adsb_icao_nt', 'adsb_other'})
MAX_SEEN_POS_S = 5.0
# With failing GPS the difference between geometric and barometric altitude sits at the end of its field (3,150 ft);
# real ones stay under this, also in arctic cold.
BAD_GEOM_BARO_FT = 3100


def bad_gps(aircraft: dict) -> bool:
    baro, geom = aircraft.get('alt_baro'), aircraft.get('alt_geom')
    return (isinstance(baro, (int, float)) and isinstance(geom, (int, float))
            and abs(geom - baro) >= BAD_GEOM_BARO_FT)


def coverage_hit(aircraft: dict) -> tuple[int, int, int] | None:
    """(band, lat_i, lon_i) if this aircraft's current position counts for the feeder that heard it."""
    if aircraft.get('type') not in DIRECT_TYPES:
        return None
    lat, lon = aircraft.get('lat'), aircraft.get('lon')
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        return None
    if (aircraft.get('seen_pos') or 0) > MAX_SEEN_POS_S or bad_gps(aircraft):
        return None
    band = band_of(aircraft)
    if band is None:
        return None
    return (band, *cell_of(lat, lon))


def altitude_kft(aircraft: dict) -> int:
    """Altitude rounded up to 1,000 ft, as a hit keeps it; 0 is unknown or on the ground."""
    for key in ('alt_baro', 'alt_geom'):
        if isinstance(aircraft.get(key), (int, float)):
            return min(max(math.ceil(aircraft[key] / 1000), 1), 255)
    return 0


class JumpFilter:
    """
    Aircraft whose position jumps farther than anything flies. Which side of the jump is wrong can't be told, so
    the aircraft is left out until it has moved normally for a while.
    """
    MAX_KM_S = 0.6           # about twice an airliner's ground speed
    SLACK_KM = 3.0
    HOLD_S = 600             # also how long a position is remembered

    def __init__(self):
        self.last: dict[str, tuple[float, float, float, float]] = {}     # hex -> (time, lat, lon, left out until)

    def ok(self, hex_: str, lat: float, lon: float, t: float) -> bool:
        prev = self.last.get(hex_)
        until = 0.0
        if prev and abs(t - prev[0]) <= self.HOLD_S:
            until = prev[3]
            if distance_km(prev[1], prev[2], lat, lon) > self.SLACK_KM + self.MAX_KM_S * abs(t - prev[0]):
                until = t + self.HOLD_S
            elif t <= prev[0]:               # the same position again, through another feeder
                return t >= until
        self.last[hex_] = (t, lat, lon, until)
        return t >= until

    def prune(self, now: float):
        self.last = {h: v for h, v in self.last.items() if now - v[0] <= self.HOLD_S}


# ─── Hits of one stretch of time ──────────────────────────────────────────────
# {(band, lat_i, lon_i): [hits, highest altitude in 1,000 ft]}, packed as 10 bytes a cell.
_HIT = struct.Struct('<BBHHI')


def pack_hits(hits: dict[tuple, list[int]]) -> bytes:
    return b''.join(_HIT.pack(band, kft, la, lo, n) for (band, la, lo), (n, kft) in hits.items())


def add_hits(into: dict[tuple, list[int]], packed: bytes) -> dict[tuple, list[int]]:
    for band, kft, la, lo, n in _HIT.iter_unpack(bytes(packed)):
        got = into.get((band, la, lo))
        if got is None:
            into[(band, la, lo)] = [n, kft]
        else:
            got[0] += n
            got[1] = max(got[1], kft)
    return into


# ─── Feeder IDs ────────────────────────────────────────────────────────────────
UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


def normalize_uuid(text: str) -> str | None:
    t = (text or '').strip().lower()
    return t if UUID_RE.match(t) else None


def default_name(uuid: str) -> str:
    """Short public name: the last 8 hex digits (the first 8 if those are all zero)."""
    tail = uuid.replace('-', '')[-8:]
    return tail if tail.strip('0') else uuid[:8]


# ─── clients.json ──────────────────────────────────────────────────────────────
@dataclass
class ClientStats:
    uuid: str
    connections: int = 0
    kbps: float | None = None
    conn_seconds: float | None = None
    msgs_s: float | None = None
    pos_s: float | None = None
    extras: dict = field(default_factory=dict)

    def add(self, name: str, value):
        if isinstance(value, (int, float)):
            setattr(self, name, (getattr(self, name) or 0.0) + value)


def parse_clients(doc: dict) -> dict[str, ClientStats]:
    """
    Per-UUID totals from /data/clients.json. The address column is read past and never kept:
    feeder IPs must not reach the database or a page. Rows without a valid UUID are skipped.
    """
    fmt = doc.get('format') or []
    col = {name: i for i, name in enumerate(fmt)}

    def get(row, name, default=0.0):
        i = col.get(name)
        if i is None or i >= len(row):
            return default
        v = row[i]
        return float(v) if isinstance(v, (int, float)) else default

    out: dict[str, ClientStats] = {}
    for row in doc.get('clients') or []:
        if not row:
            continue
        uuid = normalize_uuid(str(row[col.get('receiverId', 0)]))
        if not uuid:
            continue
        s = out.setdefault(uuid, ClientStats(uuid))
        s.connections += 1
        s.add('kbps', get(row, 'avg. kbit/s'))
        s.conn_seconds = max(s.conn_seconds or 0.0, get(row, 'conn time(s)'))
        s.add('msgs_s', get(row, 'messages/s'))
        s.add('pos_s', get(row, 'positions/s'))
    return out


def parse_readsbee(doc: dict) -> dict[str, ClientStats]:
    """
    Accepted feeders from readsbee.json (--net-uuid-status-dir): "receivers" holds one entry per connection with
    its UUID and state; "ok" is accepted. readsbee decides who feeds; this site doesn't judge IDs. Rates are used
    if readsbee reports them (messages_s, positions_s, kbps, conn_s); without them they stay None.
    """
    out: dict[str, ClientStats] = {}
    for r in doc.get('receivers') or []:
        if not isinstance(r, dict) or r.get('state') != 'ok':
            continue
        uuid = normalize_uuid(str(r.get('uuid') or ''))
        if not uuid:
            continue
        s = out.setdefault(uuid, ClientStats(uuid))
        s.connections += 1
        s.add('msgs_s', r.get('messages_s'))
        s.add('pos_s', r.get('positions_s'))
        s.add('kbps', r.get('kbps'))
        if isinstance(r.get('conn_s'), (int, float)):
            s.conn_seconds = max(s.conn_seconds or 0.0, r['conn_s'])
    return out


def parse_stats(doc: dict) -> dict:
    """Network totals from /data/stats.json: aircraft now, messages/s and positions/s over the last minute."""
    last = doc.get('last1min') or {}
    span = max((last.get('end') or 0) - (last.get('start') or 0), 1.0)
    return {
        'aircraft': int(doc.get('aircraft_with_pos') or 0) + int(doc.get('aircraft_without_pos') or 0),
        'aircraft_with_pos': int(doc.get('aircraft_with_pos') or 0),
        'msgs_s': round((last.get('messages_valid') or last.get('messages') or 0) / span, 1),
        'pos_s': round((last.get('position_count_total') or 0) / span, 1),
    }


# ─── Ranges ────────────────────────────────────────────────────────────────────
EARTH_KM = 6371.0088


def distance_km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_KM * math.asin(min(1.0, math.sqrt(a)))


# Radio line of sight: 4.124 km x (sqrt(aircraft height in m) + sqrt(antenna height in m)), earth's curve as radio
# bends around it. The antenna's part (100 m here) is a guess on the high side.
HORIZON_KM = 4.124
ANTENNA_HORIZON_KM = 41.0
CEILING_FT = 51000


def line_of_sight_km(band: int, kft: int = 0) -> float:
    """Farthest an aircraft in this band (at this altitude, if known) can be heard."""
    ft = kft * 1000 if kft else BANDS[max(band, 1)][3] or CEILING_FT
    return HORIZON_KM * math.sqrt(ft * 0.3048) + ANTENNA_HORIZON_KM


CENTER_GROUPS = ((0, 1, 2), (3,), (4,), (5,), (6,))      # bands that place a feeder together
CENTER_MIN_CELLS = 10
CENTER_SPREAD = 0.3              # a group's middle is off by about this share of its radius


def estimate_center(cells) -> tuple[float, float, float] | None:
    """
    (lat, lon, likely error in km) of a feeder, from the cells it heard [(band, lat_i, lon_i)]. Each group of
    bands reaches about equally far all around, so the middle of its cells is one estimate, better the smaller the
    group reaches. Cells count once however much was heard there: traffic crowds around airports, not receivers.
    The error grows when the groups disagree. Used only to measure range; never shown.
    """
    rows = [(band, *cell_center(la, lo)) for band, la, lo in cells]
    kept, out = rows, None
    for _ in range(4):
        middles = []                                       # (lat, lon, error km)
        for group in CENTER_GROUPS:
            pts = [(lat, lon) for band, lat, lon in kept if band in group]
            if len(pts) < CENTER_MIN_CELLS:
                continue
            lat, lon = _mean([(*p, 1.0) for p in pts])
            radius = math.sqrt(sum(distance_km(lat, lon, *p) ** 2 for p in pts) / len(pts)) + 5
            middles.append((lat, lon, radius * math.sqrt(CENTER_SPREAD ** 2 + 1 / len(pts))))
        if not middles:
            return None
        lat, lon = _mean([(la, lo, 1 / e ** 2) for la, lo, e in middles])
        err = 1 / math.sqrt(sum(1 / e ** 2 for *_, e in middles))
        if len(middles) > 1:
            off = sum((distance_km(lat, lon, la, lo) / e) ** 2 for la, lo, e in middles) / (len(middles) - 1)
        else:
            off = 4.0                                      # nothing to compare with
        err *= math.sqrt(max(off, 1.0))
        out = (lat, lon, err)
        # Cells out of sight from there are bad positions: again without them.
        near = [r for r in rows if distance_km(lat, lon, r[1], r[2]) <= line_of_sight_km(r[0]) + err]
        if len(near) == len(kept):
            break
        kept = near
    return out


def _mean(points) -> tuple[float, float]:
    """Weighted middle of [(lat, lon, weight)]; longitudes as unit vectors, for the antimeridian."""
    w = sum(p[2] for p in points)
    x = sum(math.cos(math.radians(lon)) * k for _, lon, k in points)
    y = sum(math.sin(math.radians(lon)) * k for _, lon, k in points)
    return sum(lat * k for lat, _, k in points) / w, math.degrees(math.atan2(y, x))


def band_ranges(cells, center) -> list[dict | None]:
    """
    Per band: farthest and typical distance (km) from center (lat, lon, error km) of what a feeder heard
    [(band, lat_i, lon_i, hits, kft)]. Farthest is the 98th percentile by hits; typical is the median. Positions
    out of line of sight are left out, and so is (None) a distance less than twice the center's error.
    """
    out: list[dict | None] = [None] * NUM_BANDS
    if not center:
        return out
    lat0, lon0, err = center
    by_band: dict[int, list[tuple[float, int]]] = {}
    for band, la, lo, hits, kft in cells:
        d = distance_km(lat0, lon0, *cell_center(la, lo))
        if d <= line_of_sight_km(band, kft) + err:
            by_band.setdefault(band, []).append((d, hits))
    for band, rows in by_band.items():
        rows.sort()
        total = sum(h for _, h in rows)

        def pct(p):
            acc = 0
            for d, h in rows:
                acc += h
                if acc >= p * total:
                    break
            return round(d) if d >= 2 * err else None
        out[band] = {'max_km': pct(0.98), 'typical_km': pct(0.5), 'cells': len(rows)}
    return out
