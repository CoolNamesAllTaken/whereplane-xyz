"""The feeder page's Range table: where distances start, which hits count for a window, which positions don't count."""
from __future__ import annotations

import importlib
import math
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest
from django.apps import apps
from django.core.cache import cache
from django.utils import timezone

from feeders import collector, queries, readsb
from feeders.collector import Collector
from feeders.models import CoverageCell, Feeder, FeederDay, RangeHits

BEE = 'bee0003c-a8bd-5d38-bee0-003ca8bd5d38'
HERE = (34.0, -118.0)


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()


def at(km, bearing, start=HERE):
    b = math.radians(bearing)
    return (start[0] + km * math.cos(b) / 111.195,
            start[1] + km * math.sin(b) / (111.195 * math.cos(math.radians(start[0]))))


def disc(band, km, hits=1, start=HERE):
    """{cell: [hits, 0]} all around `start` out to `km`."""
    return {(band, *readsb.cell_of(*at(d, b, start))): [hits, 0]
            for d in range(4, km + 1, 8) for b in range(0, 360, max(3, 500 // d))}


def everywhere():
    """What a feeder at HERE hears, with a busy airport 45 km to the east."""
    hits = disc(2, 60) | disc(3, 120) | disc(4, 200) | disc(5, 280) | disc(6, 380)
    for d in range(40, 52, 4):
        hits[(2, *readsb.cell_of(*at(d, 90)))] = [5000, 0]
    return hits


def place(f, hits, first=None, last=None):
    now = timezone.now()
    CoverageCell.objects.bulk_create([
        CoverageCell(feeder=f, band=b, lat_i=la, lon_i=lo, hits=n, first_seen=first or now, last_seen=last or now)
        for (b, la, lo), (n, _) in hits.items()])


def heard(f, hits, ago, minutes=60):
    RangeHits.objects.create(feeder=f, start=timezone.now() - ago, minutes=minutes, hits=readsb.pack_hits(hits))


@pytest.fixture
def bee(db):
    return Feeder.objects.create(uuid=BEE, center_lat=HERE[0], center_lon=HERE[1], center_err_km=5)


def ac(lat, lon, alt=35000, geom=None, hex_='a00001', seen_pos=0.0):
    d = {'hex': hex_, 'type': 'adsb_icao', 'lat': lat, 'lon': lon, 'alt_baro': alt, 'seen_pos': seen_pos}
    return d | ({'alt_geom': geom} if geom is not None else {})


# ─── Where distances start ───────────────────────────────────────────────────
@pytest.mark.django_db
def test_busy_airport_does_not_pull_the_center():
    f = Feeder.objects.create(uuid=BEE)
    place(f, everywhere())
    c = Collector(None)
    c.hourly()
    c.place_some()
    f.refresh_from_db()
    assert readsb.distance_km(*HERE, f.center_lat, f.center_lon) < 6


def test_center_error_grows_when_bands_disagree():
    even = readsb.estimate_center(everywhere())
    torn = readsb.estimate_center(disc(2, 60) | disc(3, 120) | disc(6, 380, start=at(300, 0)))
    assert readsb.distance_km(*HERE, *even[:2]) < even[2] < 20
    assert torn[2] > 2 * even[2]
    assert readsb.estimate_center([]) is None


def test_center_across_the_antimeridian():
    lat, lon, err = readsb.estimate_center(disc(6, 200, start=(10.0, 179.9)))
    assert readsb.distance_km(10.0, 179.9, lat, lon) < 10


def test_distance_below_twice_the_error_is_left_out():
    near = [(2, *readsb.cell_of(*at(20, b)), 10, 2) for b in range(0, 360, 30)]
    r = readsb.band_ranges(near, (*HERE, 15.0))[2]
    assert r['typical_km'] is None and r['max_km'] is None
    r = readsb.band_ranges(near, (*HERE, 5.0))[2]
    assert 10 < r['typical_km'] <= r['max_km'] < 30


@pytest.mark.django_db
def test_page_marks_what_is_too_near(client, bee):
    Feeder.objects.update(center_err_km=40)
    heard(bee, disc(2, 60) | disc(6, 380), timedelta(minutes=30))
    html = client.get(f'/feeder/{BEE}/').content.decode()
    assert '<td class="num">?</td>' in html and 'too near for the estimated location' in html


@pytest.mark.django_db
@pytest.mark.parametrize('url', ['/', '/feeders/', f'/feeder/{BEE}/', f'/api/feeder/{BEE}/ranges.html', '/api/live.json',
                                 f'/api/feeder/{BEE}/series.json', f'/api/coverage.json?feeder={BEE}'])
def test_estimated_location_is_never_sent(client, bee, url):
    Feeder.objects.update(center_lat=33.987, center_lon=-117.654, center_err_km=12.3, range_km=380)
    heard(bee, everywhere(), timedelta(minutes=30))
    r = client.get(url)
    assert r.status_code == 200
    for text in ('33.98', '117.65', '12.3'):
        assert text not in r.content.decode()


# ─── The window ──────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_ranges_follow_the_window(client, bee):
    heard(bee, disc(6, 60), timedelta(minutes=30))
    heard(bee, disc(6, 150, hits=50), timedelta(hours=20))
    heard(bee, disc(6, 250, hits=2500), timedelta(days=5))
    heard(bee, disc(6, 350, hits=100000), timedelta(days=29), 1440)
    far = {w: queries.feeder_ranges(bee, w)['bands'][6]['max_km'] for w in queries.WINDOWS}
    assert 50 < far['1h'] < 70 and 135 < far['24h'] < 160 and 230 < far['7d'] < 260 and 330 < far['30d'] < 360
    for w, label in (('1h', 'last hour'), ('24h', 'last 24 hours'), ('7d', 'last 7 days'), ('30d', 'last 30 days')):
        for url in (f'/feeder/{BEE}/?w={w}', f'/api/feeder/{BEE}/ranges.html?w={w}'):
            html = client.get(url).content.decode()
            assert label in html and f'{far[w]} km' in html
    assert f'{far["24h"]} km' in client.get(f'/feeder/{BEE}/').content.decode()       # the map's default window


@pytest.mark.django_db
def test_says_how_much_of_the_window_it_covers(client, bee):
    for days in (29, *range(1, 15)):                       # on for a day a month ago, then off until two weeks ago
        heard(bee, disc(6, 200), timedelta(days=days), 1440)
    assert 'last 30 days · only 15 d of data' in client.get(f'/feeder/{BEE}/?w=30d').content.decode()
    assert 'of data' not in client.get(f'/feeder/{BEE}/?w=7d').content.decode()


@pytest.mark.django_db
def test_no_hits_in_the_window(client, bee):
    heard(bee, disc(6, 200), timedelta(days=3))
    html = client.get(f'/api/feeder/{BEE}/ranges.html?w=1h').content.decode()
    assert ' km' not in html and 'of data' not in html


@pytest.mark.django_db
def test_hidden_feeder_has_no_ranges(client, bee):
    Feeder.objects.update(hidden=True)
    assert client.get(f'/api/feeder/{BEE}/ranges.html').status_code == 404


class Sky:
    """A readsb with one feeder and the given aircraft."""
    def __init__(self, now=1_798_000_000.0):
        self.now, self.aircraft = now, []

    def __call__(self, path):
        if path == '/data/clients.json':
            return {'format': ['receiverId'], 'clients': [[BEE]]}
        if path == '/data/stats.json':
            return {}
        return {'now': self.now, 'aircraft': self.aircraft}


def collect(monkeypatch, start=datetime(2026, 12, 20, 11, 55, tzinfo=dt_timezone.utc)):
    clock = [start]
    monkeypatch.setattr(collector.timezone, 'now', lambda: clock[0])
    sky = Sky()

    def fly(aircraft, c, seconds=60):
        clock[0] += timedelta(seconds=seconds)
        sky.now += seconds
        sky.aircraft = aircraft
        c.next_minute = c.next_hour = 0
        c.next_sample = math.inf
        c.step()
    return clock, (lambda: Collector(sky, clock=lambda: sky.now)), fly


def stored(**kw):
    out: dict = {}
    for r in RangeHits.objects.filter(**kw):
        readsb.add_hits(out, r.hits)
    return out


@pytest.mark.django_db
def test_hits_are_counted_in_ten_minutes_across_a_restart(monkeypatch):
    clock, new, fly = collect(monkeypatch)
    c = new()
    for _ in range(3):
        fly([ac(34.0, -118.0)], c)                       # 11:56, 11:57, 11:58
    c = new()                                            # restarted within the same ten minutes
    for _ in range(3):
        fly([ac(34.0, -118.0, alt=38200)], c)            # 11:59, 12:00, 12:01
    rows = list(RangeHits.objects.order_by('start'))
    assert [(r.start.hour, r.start.minute, r.minutes) for r in rows] == [(11, 50, 10), (12, 0, 10)]
    cell = (6, *readsb.cell_of(34.0, -118.0))
    assert [readsb.add_hits({}, r.hits) for r in rows] == [{cell: [4, 39]}, {cell: [2, 39]}]


@pytest.mark.django_db
@pytest.mark.parametrize('minutes_off', [5, 25, 300, 60 * 24 * 10])
def test_hits_before_an_outage_count_once(monkeypatch, minutes_off):
    """The last hits before readsb goes away are written, and not again after their row was joined."""
    clock, new, fly = collect(monkeypatch)
    c = new()
    fly([ac(34.0, -118.0)], c)
    c.next_minute = math.inf                             # heard, but the next write is still to come
    clock[0] += timedelta(seconds=10)
    c.step()
    working = c.fetch

    def down(path):
        raise ConnectionError('readsb down')
    c.fetch = down
    for _ in range(10):
        fly([], c, minutes_off * 6)
    c.fetch = working
    for _ in range(3):
        fly([ac(34.0, -118.0)], c, 3600)                 # hourly work in between
    cell = (6, *readsb.cell_of(34.0, -118.0))
    assert stored()[cell][0] == CoverageCell.objects.get().hits == 5


@pytest.mark.django_db
def test_joined_into_hours_and_days_without_losing_hits(monkeypatch):
    clock, new, fly = collect(monkeypatch)
    c = new()
    for _ in range(10):
        fly([ac(34.0, -118.0)], c, 600)
    f = Feeder.objects.get(uuid=BEE)
    before = stored()
    for later, minutes in ((timedelta(hours=4), {60}), (timedelta(days=9), {1440})):
        clock[0] += later
        c.join_slots(clock[0])
        c.join_slots(clock[0])
        assert set(RangeHits.objects.values_list('minutes', flat=True)) == minutes
        assert stored() == before
    # A late part goes into the day that is already there.
    RangeHits.objects.create(feeder=f, start=datetime(2026, 12, 20, 13, tzinfo=dt_timezone.utc), minutes=60,
                             hits=readsb.pack_hits({(6, 1, 1): [7, 0]}))
    c.join_slots(clock[0])
    assert RangeHits.objects.count() == 1 and stored() == before | {(6, 1, 1): [7, 0]}
    clock[0] += timedelta(days=31)
    c.hourly()
    assert not RangeHits.objects.exists()


@pytest.mark.django_db
def test_past_days_are_estimated_from_totals():
    past_days = importlib.import_module('feeders.migrations.0004_past_days').past_days
    f = Feeder.objects.create(uuid=BEE)
    now = timezone.now()
    for ago, aircraft in ((40, 100), (10, 100), (9, 300), (0, 100)):         # off for a month in between
        FeederDay.objects.create(feeder=f, day=(now - timedelta(days=ago)).date(), aircraft=aircraft)
    place(f, {(6, 1, 1): [10, 0]}, now - timedelta(days=40), now)
    place(f, {(6, 2, 2): [4, 0]}, now - timedelta(days=9), now - timedelta(days=9))
    past_days(apps, None)
    got = {(now.date() - r.start.date()).days: readsb.add_hits({}, r.hits) for r in RangeHits.objects.all()}
    assert got == {10: {(6, 1, 1): [1, 0]}, 9: {(6, 1, 1): [5, 0], (6, 2, 2): [4, 0]}, 0: {(6, 1, 1): [2, 0]}}


@pytest.mark.django_db
def test_list_shows_the_farthest_range_the_collector_kept(client, bee):
    heard(bee, disc(6, 300), timedelta(days=2))
    c = Collector(None)
    c.to_place = [bee.pk]
    c.place_some()
    bee.refresh_from_db()
    assert 285 < bee.range_km < 310
    assert f'{bee.range_km} km' in client.get('/feeders/').content.decode()
    assert queries.ref_range_m(bee) == bee.range_km * 1000


@pytest.mark.django_db
def test_page_opened_before_the_feeder_is_placed_does_not_empty_the_list(client):
    f = Feeder.objects.create(uuid=BEE)
    place(f, everywhere())
    heard(f, everywhere(), timedelta(days=2))
    assert ' km</td>' not in client.get(f'/feeder/{BEE}/?w=7d').content.decode()
    c = Collector(None)
    c.to_place = [f.pk]
    c.place_some()
    f.refresh_from_db()
    assert f.range_km and f'{f.range_km} km' in client.get('/feeders/').content.decode()
    assert f'{f.range_km} km' in client.get(f'/feeder/{BEE}/?w=7d').content.decode()


# ─── Positions that don't count ──────────────────────────────────────────────
def test_failing_gps_does_not_count():
    assert readsb.coverage_hit(ac(34.0, -118.0, geom=35000 + 3150)) is None
    assert readsb.coverage_hit(ac(34.0, -118.0, geom=35000 - 3150)) is None
    assert readsb.coverage_hit(ac(34.0, -118.0, geom=35000 + 2400)) is not None        # hot day
    assert readsb.coverage_hit(ac(34.0, -118.0, geom=35000 - 3075)) is not None        # very cold day
    assert readsb.coverage_hit(ac(34.0, -118.0, geom=35000 - 3100)) is None
    assert readsb.coverage_hit(ac(34.0, -118.0)) is not None


def test_jump_leaves_an_aircraft_out_for_ten_minutes():
    jumps = readsb.JumpFilter()
    ok = [jumps.ok('a', *at(0.25 * s, 0), s) for s in range(0, 100, 10)]                 # 250 m/s
    assert all(ok)
    away = at(70, 90)
    assert not jumps.ok('a', *at(0.25 * 100, 0, away), 100)
    later = {s: jumps.ok('a', *at(0.25 * s, 0, away), s) for s in range(110, 800, 10)}
    assert not any(v for s, v in later.items() if s < 700) and all(v for s, v in later.items() if s >= 700)
    assert jumps.ok('b', *away, 100)                                                     # others aren't affected


def test_no_jump_after_a_long_silence_or_through_another_feeder():
    jumps = readsb.JumpFilter()
    assert jumps.ok('a', *at(0, 0), 1000.0)
    assert jumps.ok('a', *at(0.2, 0), 999.6)               # another feeder's copy, a little older
    assert jumps.ok('a', *at(75, 0), 1300.0)               # 250 m/s, unheard for 5 minutes
    assert jumps.ok('a', *at(900, 0), 1300.0 + 3600)
    jumps.prune(1e6)
    assert not jumps.last


@pytest.mark.django_db
def test_jumping_aircraft_reaches_neither_ranges_nor_the_map(monkeypatch):
    clock, new, fly = collect(monkeypatch)
    c = new()
    fly([ac(34.0, -118.0)], c, 10)
    for _ in range(3):
        fly([ac(*at(300, 0))], c, 10)
    assert set(stored()) == {(6, *readsb.cell_of(34.0, -118.0))}
    assert CoverageCell.objects.count() == 1


def test_out_of_line_of_sight_does_not_count():
    far = readsb.cell_of(*at(467, 40))
    seen = [(6, *readsb.cell_of(*at(100, 0)), 1, 35)]

    def farthest(kft, err=5.0):
        return readsb.band_ranges([*seen, (6, *far, 1, kft)], (*HERE, err))[6]['max_km']
    assert farthest(45) > 455                              # an airliner at 45,000 ft: real
    assert farthest(30) < 110                              # below the horizon at 30,000 ft
    assert farthest(0) > 455                               # altitude not kept: the band's ceiling decides
    low = [(2, *readsb.cell_of(*at(d, 0)), 1, 2) for d in (30, 300)]
    assert readsb.band_ranges(low, (*HERE, 5.0))[2]['max_km'] < 40


def test_hits_pack_and_add_up():
    a, b = {(6, 1799, 3599): [70000, 45], (0, 0, 0): [1, 0]}, {(6, 1799, 3599): [1, 51]}
    assert readsb.add_hits(readsb.add_hits({}, readsb.pack_hits(a)), readsb.pack_hits(b)) == {
        (6, 1799, 3599): [70001, 51], (0, 0, 0): [1, 0]}
    assert readsb.altitude_kft({'alt_baro': 35001}) == 36
    assert readsb.altitude_kft({'alt_baro': 'ground'}) == 0
    assert readsb.altitude_kft({'alt_baro': -200}) == 1
