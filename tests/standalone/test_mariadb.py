from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import base_config
from helios_standalone.mariadb import MIN_MINUTES, HourRow, MariaDbSource, Reading
from helios_standalone.settings import MARIADB_PASSWORD_ENV, SettingsError, parse_settings

NOW = datetime(2026, 12, 25, 6, 30, tzinfo=timezone.utc)
H0 = int(datetime(2026, 12, 25, 2, tzinfo=timezone.utc).timestamp())


def settings(tmp_path: Path, battery: bool = False, **mariadb):
    raw = base_config(source={"type": "mariadb"}, mariadb={"database": "modbus", "user": "modbus", **mariadb})
    if battery:
        raw["battery"] = {"capacity_kwh": 10.0}
    return parse_settings(raw, tmp_path)


def source(tmp_path: Path, hours, *, battery=True, live=(None, None)):
    calls = []

    def reader(start_ts, end_ts):
        calls.append((start_ts, end_ts))
        return Reading(hours=hours, live_ts=live[0], live_soc=live[1])

    s = settings(tmp_path, battery=battery)
    src = MariaDbSource(s.mariadb, battery=battery, reader=reader)
    asyncio.run(src.sync(NOW, 60))
    return src, calls


def test_settings_read_the_section_and_the_password_from_the_environment(tmp_path: Path, monkeypatch):
    monkeypatch.setenv(MARIADB_PASSWORD_ENV, "from-env")
    s = settings(tmp_path, battery=True)
    assert s.source == "mariadb" and s.mariadb.password == "from-env"
    assert (s.mariadb.table, s.mariadb.production_column, s.mariadb.port) == ("fox_minute", "pv", 3306)
    assert s.battery_enabled and s.foxess is None
    assert "from-env" not in repr(s.mariadb)
    assert settings(tmp_path, password="in-file").mariadb.password == "in-file"


def test_settings_refuse_a_name_that_is_not_an_identifier(tmp_path: Path):
    with pytest.raises(SettingsError, match="plain table or column name"):
        settings(tmp_path, table="fox_minute; DROP TABLE x")
    with pytest.raises(SettingsError, match="database and user"):
        parse_settings(base_config(source={"type": "mariadb"}), tmp_path)


def test_an_hour_counts_only_when_its_minutes_are_there(tmp_path: Path):
    hours = [
        HourRow(H0, 60, 2400.0, 60, 600.0, 61.0),
        HourRow(H0 + 3600, MIN_MINUTES, 2000.0, 60, 500.0, 95.0),  # a short Node-RED restart: kept, as the mean
        HourRow(H0 + 7200, MIN_MINUTES - 1, 3000.0, 60, 500.0, 99.0),  # mostly missing: left out
        HourRow(H0 + 10800, 60, -3.0, 60, 400.0, 100.0),  # a reading below zero at night is no production
        HourRow(H0 + 14400, 30, 1000.0, 30, 300.0, 100.0),  # the hour in progress
    ]
    src, calls = source(tmp_path, hours)
    assert calls[0][1] > NOW.timestamp() and NOW.timestamp() - calls[0][0] >= 60 * 86400

    end = datetime.fromtimestamp(H0 + 14400, timezone.utc) + timedelta(minutes=30)
    start = datetime.fromtimestamp(H0, timezone.utc)
    prod = src.production(start, end)
    assert [(b.start_ms / 1000 - H0, b.kwh) for b in prod] == [(0, 2.4), (3600, 2.0), (10800, 0.0)]
    assert all(b.end_ms - b.start_ms == 3_600_000 for b in prod)
    assert [b.kwh for b in src.consumption(start, end)] == [0.6, 0.5, 0.5, 0.4]
    assert src.soc_max_by_hour(start, end)[(H0 + 7200) * 1000.0] == 99.0
    assert src.status.ok and src.status.detail["hours"] == "3 complete of 5"


def test_without_a_battery_only_production_is_offered(tmp_path: Path):
    src, _ = source(tmp_path, [HourRow(H0, 60, 2400.0, 60, 600.0, 61.0)], battery=False)
    window = (datetime.fromtimestamp(H0, timezone.utc), NOW)
    assert src.production(*window) and src.consumption(*window) is None and src.soc_max_by_hour(*window) is None


def test_live_soc_is_dropped_once_stale(tmp_path: Path):
    now = int(time.time())
    assert source(tmp_path, [], live=(now - 60, 88.0))[0].live_soc() == 88.0
    assert source(tmp_path, [], live=(now - 3600, 88.0))[0].live_soc() is None


def test_a_failed_read_keeps_the_last_history(tmp_path: Path):
    src, _ = source(tmp_path, [HourRow(H0, 60, 2400.0, 60, 600.0, 61.0)])

    def broken(start_ts, end_ts):
        raise ConnectionRefusedError("server down")

    src._read = broken
    asyncio.run(src.sync(NOW, 60))
    assert not src.status.ok and "server down" in src.status.last_error
    assert src.production(datetime.fromtimestamp(H0, timezone.utc), NOW)


class _FakeCursor:
    def __init__(self, rows, executed):
        self._rows, self._executed = rows, executed

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._executed.append((sql, params))

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return None


class _FakeConnection:
    def __init__(self, rows, executed):
        self._rows, self._executed = rows, executed

    def cursor(self):
        return _FakeCursor(self._rows, self._executed)

    def close(self):
        pass


def test_a_meter_channel_read_the_other_way_round(tmp_path: Path):
    from helios_standalone.mariadb import MariaDbReader

    s = settings(
        tmp_path,
        database="shelly",
        table="em_minute",
        production_column="p_avg",
        channel_column="ch",
        channel=2,
        production_invert=True,
    ).mariadb
    executed = []
    reader = MariaDbReader(s, battery=False)
    reader._connect = lambda: _FakeConnection([(H0 // 3600, 60, -640.0, 0, None, None)], executed)
    reading = reader(H0, H0 + 3600)

    (sql, params), *rest = executed
    assert "`ch` = %s" in sql and params == [H0, H0 + 3600, 2]
    assert "load_p" not in sql and "soc" not in sql and rest == []  # no battery: nothing else is asked
    assert reading.hours[0].pv_mean_w == 640.0 and reading.live_soc is None
