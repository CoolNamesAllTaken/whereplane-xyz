from collections import defaultdict
from datetime import datetime, timedelta, timezone

from django.db import migrations


def past_days(apps, schema_editor):
    """
    Until now a cell only had its total hits, so what was heard on which day isn't known. An estimate for the days
    before this: each cell's total spread over the days its feeder was on between the cell's first and last hit, by
    how many aircraft it heard each day. These rows age out in 31 days like counted ones.
    """
    from feeders import readsb           # only packs bytes
    Cell, FeederDay, RangeHits = (apps.get_model('feeders', m) for m in ('CoverageCell', 'FeederDay', 'RangeHits'))
    today = datetime.now(timezone.utc).date()
    since = today - timedelta(days=30)
    heard = defaultdict(dict)
    for feeder, day, aircraft in FeederDay.objects.filter(aircraft__gt=0).values_list('feeder', 'day', 'aircraft'):
        heard[feeder][day] = aircraft
    for feeder, days in heard.items():
        by_day = defaultdict(dict)
        cells = Cell.objects.filter(feeder=feeder, last_seen__date__gte=since)
        for band, la, lo, first, last, hits in cells.values_list('band', 'lat_i', 'lon_i', 'first_seen', 'last_seen', 'hits'):
            on = sorted(d for d in days if first.date() <= d <= last.date()) or [last.date()]
            total, so_far, given = sum(days.get(d, 1) for d in on), 0, 0
            for d in on:
                so_far += days.get(d, 1)
                n = round(hits * so_far / total) - given       # rounded running total: the parts add up to hits
                given += n
                if n and d >= since:
                    by_day[d][(band, la, lo)] = [n, 0]
        RangeHits.objects.bulk_create([
            RangeHits(feeder_id=feeder, start=datetime(d.year, d.month, d.day, tzinfo=timezone.utc), minutes=1440,
                      hits=readsb.pack_hits(h)) for d, h in by_day.items()])


class Migration(migrations.Migration):

    dependencies = [
        ('feeders', '0003_range_hits'),
    ]

    operations = [
        migrations.RunPython(past_days, migrations.RunPython.noop),
    ]
