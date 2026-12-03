from datetime import datetime

import pytest

from assistant_kernel.services.schedule_time import latest_due, next_time


def utc(text):
    return datetime.fromisoformat(text + '+00:00')


@pytest.mark.parametrize('rule,zone,first,now,expected', [
    ({'kind': 'cron', 'expression': '0 9 * * *'}, 'Asia/Shanghai', '2026-11-27T01:00', '2026-11-30T02:00', '2026-11-30T01:00'),
    ({'kind': 'cron', 'expression': '0 9 * * *'}, 'Asia/Shanghai', '2026-11-27T01:00', '2026-11-30T01:00', '2026-11-30T01:00'),
    ({'kind': 'cron', 'expression': '45 1 * * *'}, 'America/New_York', '2026-10-31T05:45', '2026-11-01T06:10', '2026-11-01T05:45'),
    ({'kind': 'cron', 'expression': '30 2 * * *'}, 'America/New_York', '2026-03-06T07:30', '2026-03-08T08:00', '2026-03-07T07:30'),
    ({'kind': 'interval', 'anchor': '2020-01-01T01:00:00Z', 'seconds': 3600}, 'UTC', '2020-01-01T01:00', '2026-11-30T02:30', '2026-11-30T02:00'),
    ({'kind': 'once', 'at': '2026-11-27T01:00:00Z'}, 'UTC', '2026-11-27T01:00', '2026-11-30T02:00', '2026-11-27T01:00'),
])
def test_latest_due(rule, zone, first, now, expected):
    assert latest_due(rule, zone, utc(first), utc(now)) == utc(expected)
    following = next_time(rule, zone, utc(now))
    if zone == 'Asia/Shanghai':
        assert following == utc('2026-12-01T01:00')
