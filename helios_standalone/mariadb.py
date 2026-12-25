"""History from a MariaDB (or MySQL) table of per-minute inverter readings.

Written for a Node-RED flow that polls the inverter over Modbus and stores, once a minute, the mean power of
that minute: the panels, the house load, and the battery's state of charge. A meter that keeps one row per
channel per minute (a Shelly Pro 3EM, say, with a clamp on an AC-coupled array) works too: name the
channel, and invert it when it reads production as negative. Nothing leaves the network, and
there is no cloud quota to spend, so every refresh simply reads the whole learning window again.

An hour counts only when at least MIN_MINUTES of its minutes are in the table. Its energy is the mean of the
minutes present, over the hour: a flow restarted for a few minutes costs nothing, while an hour mostly
missing is left out rather than learned as a dark sky.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional, Sequence, Tuple

from custom_components.helios_forecast.solar.residual import ProductionBucket

from .settings import MariaDbSettings
from .sources import Source

_LOGGER = logging.getLogger(__name__)

# Minutes of an hour that must be in the table for the hour to count.
MIN_MINUTES = 50
# A live state of charge older than this is not live any more.
LIVE_MAX_AGE_S = 15 * 60
_HOUR_MS = 3_600_000.0


@dataclass(frozen=True)
class HourRow:
    """One hour of the minute table: its start (Unix seconds), and per series how many minutes and their mean."""

    hour_ts: int
    pv_minutes: int
    pv_mean_w: Optional[float]
    load_minutes: int
    load_mean_w: Optional[float]
    soc_max: Optional[float]


@dataclass(frozen=True)
class Reading:
    """What one sync reads from the database."""

    hours: List[HourRow]
    live_ts: Optional[int] = None
    live_soc: Optional[float] = None


Reader = Callable[[int, int], Reading]


def _num(value) -> Optional[float]:
    return float(value) if value is not None else None


class MariaDbReader:
    """The queries, on a short-lived connection per sync (Node-RED and this runner share the server).

    Without a battery only the production column is read, so a meter's table needs no other column.
    """

    def __init__(self, settings: MariaDbSettings, *, battery: bool = True) -> None:
        self._s = settings
        self._battery = battery

    def _connect(self):
        import pymysql  # imported here: only this source needs the driver

        s = self._s
        return pymysql.connect(
            host=s.host,
            port=s.port,
            user=s.user,
            password=s.password,
            database=s.database,
            connect_timeout=10,
            read_timeout=60,
            charset="utf8mb4",
        )

    def __call__(self, start_ts: int, end_ts: int) -> Reading:
        s = self._s
        # Identifiers are checked to be plain names when the settings are read.
        battery = (
            f"COUNT(`{s.consumption_column}`), AVG(`{s.consumption_column}`), MAX(`{s.soc_column}`)"
            if self._battery
            else "0, NULL, NULL"
        )
        where, params = "ts >= %s AND ts < %s", [start_ts, end_ts]
        if s.channel_column:
            where += f" AND `{s.channel_column}` = %s"
            params.append(s.channel)
        hourly = (
            f"SELECT ts DIV 3600, COUNT(`{s.production_column}`), AVG(`{s.production_column}`), {battery} "
            f"FROM `{s.table}` WHERE {where} GROUP BY ts DIV 3600 ORDER BY 1"
        )
        sign = -1.0 if s.production_invert else 1.0
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(hourly, params)
                hours = [
                    HourRow(int(h) * 3600, int(pn), sign * pm if pm is not None else None, int(ln), _num(lm), _num(sm))
                    for h, pn, pm, ln, lm, sm in cur.fetchall()
                ]
                live_ts, live_soc = self._live(cur) if self._battery else (None, None)
        finally:
            conn.close()
        return Reading(hours=hours, live_ts=live_ts, live_soc=live_soc)

    def _live(self, cur) -> Tuple[Optional[int], Optional[float]]:
        s = self._s
        if s.live_table:
            cur.execute(f"SELECT ts, data FROM `{s.live_table}` ORDER BY ts DESC LIMIT 1")
            row = cur.fetchone()
            if row:
                try:
                    soc = json.loads(row[1]).get(s.soc_column)
                except (TypeError, ValueError, AttributeError):
                    soc = None
                if soc is not None:
                    return int(row[0]), float(soc)
        cur.execute(
            f"SELECT ts, `{s.soc_column}` FROM `{s.table}` WHERE `{s.soc_column}` IS NOT NULL ORDER BY ts DESC LIMIT 1"
        )
        row = cur.fetchone()
        return (int(row[0]), float(row[1])) if row else (None, None)


class MariaDbSource(Source):
    name = "mariadb"

    def __init__(self, settings: MariaDbSettings, *, battery: bool, reader: Optional[Reader] = None) -> None:
        super().__init__()
        self._settings = settings
        self._battery = battery
        self._read: Reader = reader or MariaDbReader(settings, battery=battery)
        self._hours: List[HourRow] = []
        self._live: Tuple[Optional[int], Optional[float]] = (None, None)
        self.status.detail["database"] = f"{settings.user}@{settings.host}:{settings.port}/{settings.database}"

    async def sync(self, now: datetime, learn_days: int) -> None:
        end = now.astimezone(timezone.utc)
        start = end - timedelta(days=learn_days + 1)
        try:
            reading = await asyncio.to_thread(self._read, int(start.timestamp()), int(end.timestamp()) + 1)
        except Exception as err:  # noqa: BLE001 - keep the last reading; the engine reports the failure
            self.status.ok, self.status.last_error = False, f"MariaDB: {err}"
            _LOGGER.warning("MariaDB source: %s", err)
            return
        self._hours = reading.hours
        self._live = (reading.live_ts, reading.live_soc)
        complete = sum(1 for h in reading.hours if h.pv_minutes >= MIN_MINUTES)
        self.status.ok, self.status.last_error = True, None
        self.status.last_sync = datetime.now(timezone.utc)
        self.status.days_cached = round(complete / 24)
        self.status.detail["hours"] = f"{complete} complete of {len(reading.hours)}"
        if reading.hours:
            first = datetime.fromtimestamp(reading.hours[0].hour_ts, timezone.utc)
            self.status.detail["since"] = first.isoformat()

    @staticmethod
    def _buckets(
        hours: Sequence[HourRow], pick: Callable[[HourRow], Tuple[int, Optional[float]]], start: datetime, end: datetime
    ) -> List[ProductionBucket]:
        s, e = start.timestamp() * 1000.0, end.timestamp() * 1000.0
        out = []
        for h in hours:
            minutes, mean_w = pick(h)
            start_ms = h.hour_ts * 1000.0
            if minutes < MIN_MINUTES or mean_w is None or start_ms < s or start_ms + _HOUR_MS > e:
                continue
            # The mean power over the hour, in W, is the hour's energy in Wh. Never below zero: a reading
            # a little either way at night is not production.
            out.append(ProductionBucket(start_ms=start_ms, end_ms=start_ms + _HOUR_MS, kwh=max(0.0, mean_w) / 1000.0))
        return out

    def production(self, start, end):
        if not self._hours:
            return None
        return self._buckets(self._hours, lambda h: (h.pv_minutes, h.pv_mean_w), start, end)

    def consumption(self, start, end):
        if not self._battery or not self._hours:
            return None
        return self._buckets(self._hours, lambda h: (h.load_minutes, h.load_mean_w), start, end)

    def soc_max_by_hour(self, start, end):
        if not self._battery or not self._hours:
            return None
        s, e = start.timestamp(), end.timestamp()
        return {
            float(h.hour_ts) * 1000.0: h.soc_max for h in self._hours if h.soc_max is not None and s <= h.hour_ts < e
        }

    def live_soc(self):
        ts, soc = self._live
        if ts is None or soc is None or time.time() - ts > LIVE_MAX_AGE_S:
            return None
        return soc


def describe(settings: MariaDbSettings, tz, now: datetime, *, battery: bool = True) -> List[str]:
    """What `check` prints: proves the connection and shows what the table holds."""
    reader = MariaDbReader(settings, battery=battery)
    end = now.astimezone(timezone.utc)
    reading = reader(int((end - timedelta(days=61)).timestamp()), int(end.timestamp()) + 1)
    lines = [f"MariaDB: connected to {settings.database} on {settings.host}:{settings.port}"]
    if settings.channel_column:
        lines[0] += f", {settings.table}.{settings.channel_column} = {settings.channel}"
    if not reading.hours:
        lines.append(f"  {settings.table} has no rows in the last 60 days")
        return lines
    first = datetime.fromtimestamp(reading.hours[0].hour_ts, tz)
    complete = [h for h in reading.hours if h.pv_minutes >= MIN_MINUTES]
    midnight = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    # Signed, so a meter that reads production as negative shows up as such.
    today = sum((h.pv_mean_w or 0.0) * h.pv_minutes / 60.0 for h in reading.hours if h.hour_ts >= midnight)
    lines.append(f"  {settings.table}: data since {first:%Y-%m-%d %H:%M}, {len(complete)} complete hours to learn from")
    lines.append(f"  {settings.production_column} today so far {today / 1000.0:.2f} kWh")
    if reading.live_soc is not None and reading.live_ts is not None:
        age = int(time.time() - reading.live_ts)
        lines.append(f"  state of charge {reading.live_soc:g} % ({age} s ago)")
    if today < -50.0:
        lines.append(
            "  That is negative: the meter reads production the other way round. Set production_invert = true."
        )
    if len(complete) < 7 * 24:
        lines.append("  Under a week of history: the forecast leans on the physics until more is recorded.")
    return lines
