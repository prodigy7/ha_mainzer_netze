"""Turning portal readings into Home Assistant long-term statistics.

The portal only delivers data with a delay of up to ~31 hours, so a normal
sensor state would attribute yesterday's consumption to "now". Instead,
readings are imported as external hourly statistics with their real
timestamps (same approach as HA's Tibber integration), which the Energy
dashboard can use directly.

With a price configured, a matching cost (or feed-in compensation) statistic
is derived from the imported energy statistic. The Energy dashboard does not
allow a fixed price for external statistics, it only accepts such a ready-made
cost statistic.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import cast

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter

from .api import Reading
from .const import DOMAIN, PORTAL_TZ

# Portal display unit -> (HA unit, HA unit class). Features with other units
# are not imported (no safe conversion known).
UNIT_MAP: dict[str, tuple[str, str]] = {
    "Wh": (UnitOfEnergy.WATT_HOUR, EnergyConverter.UNIT_CLASS),
    "kWh": (UnitOfEnergy.KILO_WATT_HOUR, EnergyConverter.UNIT_CLASS),
    "MWh": (UnitOfEnergy.MEGA_WATT_HOUR, EnergyConverter.UNIT_CLASS),
    "m³": (UnitOfVolume.CUBIC_METERS, VolumeConverter.UNIT_CLASS),
}

_LOGGER = logging.getLogger(__name__)

# Upper bound for waiting on the recorder; a full backfill import is far faster.
_RECORDER_WAIT_SECONDS = 120

# How far back to look for the cumulative sum preceding a re-import window.
_SUM_LOOKBACK = timedelta(days=31)
_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)


class PriceKind(StrEnum):
    """Which configured price applies to a series."""

    PURCHASE = "purchase"
    FEED_IN = "feed_in"


# Suffix of the derived money statistic, appended to the energy statistic id.
# Part of the public contract like statistic_id_for (users select it in the Energy dashboard).
COST_SUFFIX: dict[PriceKind, str] = {
    PriceKind.PURCHASE: "_cost",
    PriceKind.FEED_IN: "_compensation",
}
_COST_NAME: dict[PriceKind, str] = {
    PriceKind.PURCHASE: "cost",
    PriceKind.FEED_IN: "compensation",
}
# Feature id fragments of feed-in series. Only the consumption series was seen
# live ("POWER_ACTIVE_PURCHASE_CONSUMPTION"), so this follows the portal's
# naming scheme and the OBIS-like "(-)" prefix of the display name.
_FEED_IN_MARKERS = ("SUPPLY", "DELIVERY", "FEED")


@dataclass(frozen=True)
class DayTotal:
    """Total of one complete local (portal time) day."""

    day: date
    value: float


def statistic_id_for(location_no: str, feature_id: str) -> str:
    """Builds a valid external statistic id, e.g. "mainzer_netze:de000..._power_active_...".

    Kept stable on purpose: changing it orphans the user's history.
    """
    object_id = f"{location_no}_{feature_id}".lower()
    object_id = "".join(c if c.isascii() and c.isalnum() else "_" for c in object_id)
    while "__" in object_id:
        object_id = object_id.replace("__", "_")
    return f"{DOMAIN}:{object_id.strip('_')}"


def price_kind(feature_id: str, display_name: str) -> PriceKind | None:
    """Purchase or feed-in series, or None if no price applies (unknown direction)."""
    upper = feature_id.upper()
    if "PURCHASE" in upper or display_name.startswith("(+)"):
        return PriceKind.PURCHASE
    if any(marker in upper for marker in _FEED_IN_MARKERS) or display_name.startswith("(-)"):
        return PriceKind.FEED_IN
    return None


def cost_statistic_id_for(statistic_id: str, kind: PriceKind) -> str:
    """Id of the money statistic derived from an energy statistic."""
    return f"{statistic_id}{COST_SUFFIX[kind]}"


def cost_statistic_name(energy_name: str, kind: PriceKind) -> str:
    return f"{energy_name} {_COST_NAME[kind]}"


def _unique_utc(readings: list[Reading]) -> dict[tuple[datetime, datetime], float]:
    """Readings keyed by their UTC interval; duplicate intervals are counted once.

    UTC on purpose: equality and subtraction of datetimes sharing a ZoneInfo
    use wall-clock time and ignore `fold`, which would merge the repeated
    hour of the DST fall-back night and miscompute durations.
    """
    return {(r.start.astimezone(UTC), r.end.astimezone(UTC)): r.value for r in readings}


def aggregate_hourly(readings: list[Reading]) -> list[tuple[datetime, float]]:
    """Sums readings into UTC hour buckets, sorted by hour.

    German UTC offsets are whole hours, so local and UTC hour borders match.
    """
    buckets: dict[datetime, float] = {}
    for (start, _end), value in _unique_utc(readings).items():
        hour = start.replace(minute=0, second=0, microsecond=0)
        buckets[hour] = buckets.get(hour, 0.0) + value
    return [(hour, round(total, 6)) for hour, total in sorted(buckets.items())]


def last_complete_day(readings: list[Reading]) -> DayTotal | None:
    """Returns the most recent local day fully covered by readings.

    "Fully covered" means the readings' durations add up to the day's real
    length (23/24/25 h on DST days), so a partially delivered day is never
    reported as a day total.
    """
    coverage: dict[date, timedelta] = {}
    totals: dict[date, float] = {}
    for (start, end), value in _unique_utc(readings).items():
        day = start.astimezone(PORTAL_TZ).date()
        coverage[day] = coverage.get(day, timedelta()) + (end - start)
        totals[day] = totals.get(day, 0.0) + value

    for day in sorted(coverage, reverse=True):
        # Subtract in UTC: with the same ZoneInfo on both sides Python would
        # compute the wall-clock difference (always 24 h, ignoring DST).
        day_start = datetime.combine(day, datetime.min.time(), tzinfo=PORTAL_TZ).astimezone(UTC)
        next_start = datetime.combine(
            day + timedelta(days=1), datetime.min.time(), tzinfo=PORTAL_TZ
        ).astimezone(UTC)
        if coverage[day] >= next_start - day_start:
            return DayTotal(day=day, value=round(totals[day], 6))
    return None


def build_statistics(
    hourly: list[tuple[datetime, float]], base_sum: float
) -> tuple[list[StatisticData], float]:
    """Builds cumulative StatisticData rows; returns them and the final sum."""
    running = base_sum
    rows: list[StatisticData] = []
    for start, value in hourly:
        running = round(running + value, 6)
        rows.append(StatisticData(start=start, state=value, sum=running))
    return rows, running


def build_cost_statistics(
    hourly_kwh: list[tuple[datetime, float]], price: float, base_sum: float
) -> tuple[list[StatisticData], float]:
    """Cumulative money rows from hourly kWh at a fixed price per kWh."""
    return build_statistics([(start, round(kwh * price, 6)) for start, kwh in hourly_kwh], base_sum)


def to_kwh(value: float, unit: str) -> float:
    """Converts a value in a portal energy unit (see UNIT_MAP) to kWh."""
    return EnergyConverter.convert(value, UNIT_MAP[unit][0], UnitOfEnergy.KILO_WATT_HOUR)


async def async_wait_for_recorder(hass: HomeAssistant) -> bool:
    """Waits until everything queued to the recorder so far is committed.

    Recorder.async_block_till_done() is not enough: it returns at once when the
    queue is empty, which is also the case while the recorder thread is still
    running the last import task. A SynchronizeTask is processed strictly after
    that task (FIFO, commit before). Returns False if the recorder did not get
    there in time (e.g. it is shutting down).
    """
    future: asyncio.Future[None] = hass.loop.create_future()
    get_instance(hass).queue_task(SynchronizeTask(future))
    try:
        async with asyncio.timeout(_RECORDER_WAIT_SECONDS):
            await future
    except TimeoutError:
        _LOGGER.warning("Recorder did not finish pending imports within %s s", _RECORDER_WAIT_SECONDS)
        return False
    return True


async def async_get_last_statistic_start(hass: HomeAssistant, statistic_id: str) -> datetime | None:
    """Start of the newest imported hour, or None if nothing was imported yet."""
    result = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, statistic_id, False, {"sum"}
    )
    rows = result.get(statistic_id)
    if not rows:
        return None
    return dt_util.utc_from_timestamp(rows[0]["start"])


async def async_get_sum_before(hass: HomeAssistant, statistic_id: str, before: datetime) -> float:
    """Cumulative sum of the last imported hour that starts before `before` (0.0 if none)."""
    for lookback_start in (before - _SUM_LOOKBACK, _EPOCH):
        result = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            lookback_start,
            before,
            {statistic_id},
            "hour",
            None,
            {"sum"},
        )
        rows = result.get(statistic_id)
        if rows:
            return float(cast(float, rows[-1].get("sum") or 0.0))
    return 0.0


async def async_get_hourly_states(
    hass: HomeAssistant, statistic_id: str, start: datetime
) -> list[tuple[datetime, float]]:
    """Hourly values (the `state` written by async_import_statistics) from `start` on."""
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        None,
        {statistic_id},
        "hour",
        None,
        {"state"},
    )
    return [
        (dt_util.utc_from_timestamp(row["start"]), float(cast(float, row.get("state") or 0.0)))
        for row in result.get(statistic_id, [])
    ]


def async_import_cost_statistics(
    hass: HomeAssistant,
    statistic_id: str,
    name: str,
    currency: str,
    rows: list[StatisticData],
) -> None:
    """Queues money rows for import (unit = currency, no unit class, like Tibber)."""
    if not rows:
        return
    metadata = StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=name,
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=None,
        unit_of_measurement=currency,
    )
    async_add_external_statistics(hass, metadata, rows)


def async_import_statistics(
    hass: HomeAssistant,
    statistic_id: str,
    name: str,
    unit: str,
    rows: list[StatisticData],
) -> None:
    """Queues the rows for import into the recorder (replaces existing hours)."""
    if not rows:
        return
    ha_unit, unit_class = UNIT_MAP[unit]
    metadata = StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=name,
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=unit_class,
        unit_of_measurement=ha_unit,
    )
    async_add_external_statistics(hass, metadata, rows)
