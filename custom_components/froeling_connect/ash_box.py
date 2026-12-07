"""Ash box fill level and forecast, derived from operating hours and notifications.

Notification code 179 ("ash box open too long / removed") means the box was
emptied, code 173 ("ash box full") ends a filling cycle. The operating hours per
filling are learned from these cycles; the fill level and the forecast follow
from the operating hours of the boiler.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median
from typing import TYPE_CHECKING, Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.const import UnitOfTime
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import ATTRIBUTION, DOMAIN, LOGGER
from .notification_coordinator import facility_device_info
from .notification_history import to_utc

if TYPE_CHECKING:
    from .coordinator import FroelingConnectDataUpdateCoordinator

CODE_FULL = 173
CODE_EMPTIED = 179
OPERATION_HOURS_PARAMETER = "operationHours"

DEDUP = timedelta(hours=6)
"""Emptyings within this time after the previous one belong to the same emptying."""
DEFAULT_CAPACITY = 220.0
"""Default operating hours per ash box filling."""
MIN_CAPACITY = 20.0
MAX_CAPACITY = 2000.0
MAX_CYCLES = 10
MEDIAN_CYCLES = 5
MIN_CYCLES_FOR_LEARNING = 2
CYCLE_FACTOR = 3
"""Cycles between capacity / CYCLE_FACTOR and capacity * CYCLE_FACTOR are plausible."""
MIN_RATE = 0.5
"""Below this many operating hours per day (heating off) there is no forecast."""
RATE_DAYS = 7
RATE_CACHE = timedelta(hours=1)
SAMPLE_KEEP = timedelta(days=8)
SAMPLE_INTERVAL = timedelta(hours=1)
PERSIST_SAMPLE_INTERVAL = timedelta(days=1)
MIN_SAMPLE_SPAN = timedelta(days=1)
STATISTICS_LOOKBACK = timedelta(days=7)
MAX_PROCESSED_IDS = 200
STOP_AFTER_FULL = timedelta(hours=20)
"""After "ash box full" the boiler heats for at most 20 hours (Fröling's text of
code 173). Counted from the first warning in wall-clock time: on a real
installation the boiler stopped 20 h after the warning (with about 12 operating
hours in between), and wall-clock time is never later than operating hours."""

STORAGE_VERSION = 1
SAVE_DELAY = 60


def storage_key(entry_id: str) -> str:
    """Return the storage key of the ash box state of a config entry."""
    return f"{DOMAIN}.{entry_id}.ash_box"


# --- Pure functions ---------------------------------------------------------


def parse_hours(value: Any) -> float | None:
    """Return an operating hours value as float, or None if it is not a number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def is_new_emptying(last_emptied: datetime | None, when: datetime) -> bool:
    """Return True if an emptying at `when` is a new one.

    Emptyings up to DEDUP (inclusive) after the previous one, or before it, are
    the same emptying (e.g. a button press and the 179 notification, or several
    179 notifications).
    """
    return last_emptied is None or when > last_emptied + DEDUP


def accept_cycle(cycle_hours: float, capacity: float) -> bool:
    """Return True if a learned cycle is plausible.

    Plausible: between a third and three times the current capacity and within
    MIN_CAPACITY..MAX_CAPACITY (all bounds inclusive). The window is wide enough
    that a far-off capacity (e.g. 600 h real vs. 220 h default) still corrects
    itself, while outliers (e.g. 69 h vs. 220 h) are rejected.
    """
    return (
        capacity / CYCLE_FACTOR <= cycle_hours <= capacity * CYCLE_FACTOR
        and MIN_CAPACITY <= cycle_hours <= MAX_CAPACITY
    )


def learned_capacity(cycles: Sequence[float]) -> float | None:
    """Return the capacity learned from the cycles (newest last), or None.

    Needs at least two cycles; the median of the newest five is used.
    """
    if len(cycles) < MIN_CYCLES_FOR_LEARNING:
        return None
    return float(round(median(cycles[-MEDIAN_CYCLES:])))


def clamp_capacity(capacity: float) -> float:
    """Return the capacity limited to the allowed range."""
    return min(MAX_CAPACITY, max(MIN_CAPACITY, capacity))


def hours_used(hours_now: float, hours_at_emptied: float) -> float:
    """Return the operating hours since the emptying (never negative)."""
    return max(0.0, hours_now - hours_at_emptied)


def fill_level(used: float, capacity: float) -> float:
    """Return the fill level in percent (0-100) for the used operating hours."""
    if capacity <= 0:
        return 100.0
    return min(100.0, max(0.0, used) / capacity * 100)


def is_overdue(used: float, capacity: float) -> bool:
    """Return True if more operating hours were used than one filling allows."""
    return used > capacity


def forecast_full(
    now: datetime, used: float, capacity: float, rate: float | None
) -> datetime | None:
    """Return when the ash box will be full, or None if that cannot be forecast.

    None if the rate is unknown or below MIN_RATE hours per day (heating off),
    or if the box is already overdue.
    """
    if rate is None or rate < MIN_RATE or is_overdue(used, capacity):
        return None
    return now + timedelta(days=(capacity - used) / rate)


def interpolate_hours(
    samples: Sequence[tuple[datetime, float]], when: datetime
) -> float | None:
    """Return the operating hours at `when`, interpolated from sorted samples.

    None before the first sample; after the last sample its value is used.
    """
    if not samples or when < samples[0][0]:
        return None
    previous = samples[0]
    for sample in samples:
        if sample[0] == when:
            return sample[1]
        if sample[0] > when:
            span = (sample[0] - previous[0]).total_seconds()
            if span <= 0:
                return previous[1]
            part = (when - previous[0]).total_seconds() / span
            return previous[1] + (sample[1] - previous[1]) * part
        previous = sample
    return previous[1]


def rate_from_samples(
    samples: Sequence[tuple[datetime, float]], now: datetime, hours_now: float
) -> float | None:
    """Return operating hours per day from samples (up to RATE_DAYS back).

    None if the samples cover less than one day.
    """
    if not samples:
        return None
    then = max(samples[0][0], now - timedelta(days=RATE_DAYS))
    if now - then < MIN_SAMPLE_SPAN:
        return None
    hours_then = interpolate_hours(samples, then)
    if hours_then is None:
        return None
    return (hours_now - hours_then) / ((now - then).total_seconds() / 86400)


def hours_from_statistics(
    rows: Iterable[Mapping[str, Any]], when: datetime
) -> tuple[datetime, float] | None:
    """Return (start, max) of the hourly statistics row containing or just before `when`.

    None if there is no such row.
    """
    when_ts = when.timestamp()
    best_start: float | None = None
    best: float | None = None
    for row in rows:
        start = row.get("start")
        value = row.get("max")
        if start is None or value is None:
            continue
        if isinstance(start, datetime):
            start = start.timestamp()
        if start <= when_ts and (best_start is None or start > best_start):
            best_start, best = start, float(value)
    if best_start is None or best is None:
        return None
    return dt_util.utc_from_timestamp(best_start), best


def rate_from_statistics(
    row: tuple[datetime, float] | None, now: datetime, hours_now: float
) -> float | None:
    """Return operating hours per day since a statistics row (start, hours).

    Divides by the actual span from the row start to now; None if there is no
    row or the span is shorter than one day.
    """
    if row is None:
        return None
    start, hours_then = row
    if now - start < MIN_SAMPLE_SPAN:
        return None
    return (hours_now - hours_then) / ((now - start).total_seconds() / 86400)


# --- State ------------------------------------------------------------------


@dataclass
class AshBoxState:
    """Persisted ash box state of one facility."""

    initialized: bool = False
    last_emptied: datetime | None = None
    hours_at_emptied: float | None = None
    source: str | None = None
    capacity: float = DEFAULT_CAPACITY
    cycles: list[float] = field(default_factory=list)
    full_reported: bool = False
    processed_ids: list[int] = field(default_factory=list)
    samples: list[tuple[datetime, float]] = field(default_factory=list)
    """Persisted daily samples (timestamp, operating hours)."""

    def as_dict(self) -> dict[str, Any]:
        """Return the state as JSON serializable dict."""
        return {
            "initialized": self.initialized,
            "last_emptied": (
                self.last_emptied.isoformat() if self.last_emptied else None
            ),
            "hours_at_emptied": self.hours_at_emptied,
            "source": self.source,
            "capacity": self.capacity,
            "cycles": list(self.cycles),
            "full_reported": self.full_reported,
            "processed_ids": list(self.processed_ids),
            "samples": [[ts.isoformat(), hours] for ts, hours in self.samples],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AshBoxState:
        """Return the state from stored data."""
        last_emptied = data.get("last_emptied")
        capacity = parse_hours(data.get("capacity"))
        return cls(
            initialized=bool(data.get("initialized", True)),
            last_emptied=(
                to_utc(datetime.fromisoformat(last_emptied)) if last_emptied else None
            ),
            hours_at_emptied=parse_hours(data.get("hours_at_emptied")),
            source=data.get("source"),
            capacity=clamp_capacity(capacity) if capacity else DEFAULT_CAPACITY,
            cycles=[float(c) for c in data.get("cycles", [])][-MAX_CYCLES:],
            full_reported=bool(data.get("full_reported", False)),
            processed_ids=[int(i) for i in data.get("processed_ids", [])],
            samples=[
                (to_utc(datetime.fromisoformat(ts)), float(hours))
                for ts, hours in data.get("samples", [])
            ],
        )


@dataclass(frozen=True)
class AshBoxEvent:
    """An ash box related notification."""

    id: int
    date: datetime
    code: int


# --- Tracker ----------------------------------------------------------------


class AshBoxTracker:
    """Tracks the ash box of every facility that reports operating hours."""

    def __init__(self, coordinator: FroelingConnectDataUpdateCoordinator) -> None:
        """Initialize the tracker."""
        self.hass: HomeAssistant = coordinator.hass
        self.coordinator = coordinator
        self.entry = coordinator.config_entry
        self._store: Store[dict[str, Any]] = Store(
            self.hass, STORAGE_VERSION, storage_key(self.entry.entry_id)
        )
        self.parameter_keys: dict[int, tuple[int, str, str]] = {}
        self.states: dict[int, AshBoxState] = {}
        self._samples: dict[int, list[tuple[datetime, float]]] = {}
        self._rates: dict[int, tuple[datetime, float | None]] = {}
        self._listeners: list[CALLBACK_TYPE] = []
        self._lock = asyncio.Lock()
        self._loaded = False
        self._closed = False
        self._error_logged = False
        self._unsubscribe: list[CALLBACK_TYPE] = []
        # Stored states of facilities not set up now (kept, not overwritten).
        self._other_facilities: dict[str, Any] = {}

    @property
    def facility_ids(self) -> list[int]:
        """Return the facilities with operating hours (those get ash box entities)."""
        return list(self.states)

    async def async_setup(self) -> None:
        """Find the operating hours parameters, load the state and subscribe."""
        for key, parameter in self.coordinator.data.parameters.items():
            if parameter.name == OPERATION_HOURS_PARAMETER:
                self.parameter_keys.setdefault(key[0], key)
        if not self.parameter_keys:
            return
        try:
            data = await self._store.async_load() or {}
            stored_facilities = data.get("facilities") or {}
            if not isinstance(stored_facilities, dict):
                raise TypeError("facilities is not a dict")
        except Exception:  # noqa: BLE001
            # Nothing is saved while not loaded, so the stored file is kept.
            self._log_error("Loading the ash box state failed")
            return
        states: dict[int, AshBoxState] = {}
        for fid in self.parameter_keys:
            stored = stored_facilities.get(str(fid))
            try:
                states[fid] = AshBoxState.from_dict(stored) if stored else AshBoxState()
            except Exception:  # noqa: BLE001
                LOGGER.warning(
                    "Stored ash box state of %s is invalid, starting empty",
                    fid,
                    exc_info=True,
                )
                states[fid] = AshBoxState()
        self.states = states
        self._other_facilities = {
            key: value
            for key, value in stored_facilities.items()
            if key not in {str(fid) for fid in states}
        }
        self._samples = {fid: list(state.samples) for fid, state in states.items()}
        self._loaded = True
        self._unsubscribe = [
            self.coordinator.async_add_listener(self._handle_main_update),
            self.coordinator.notifications.async_add_listener(
                self._handle_notification_update
            ),
        ]
        self.entry.async_on_unload(self._async_unsubscribe)
        self._record_samples()
        await self._async_process_safe()

    # --- listeners ----------------------------------------------------------

    @callback
    def async_add_listener(self, update_callback: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Listen for ash box updates; returns a function to stop listening."""
        self._listeners.append(update_callback)

        @callback
        def remove_listener() -> None:
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return remove_listener

    @callback
    def _async_unsubscribe(self) -> None:
        """Stop listening to the coordinators (safe to call twice)."""
        while self._unsubscribe:
            self._unsubscribe.pop()()

    @callback
    def _notify(self) -> None:
        for update_callback in list(self._listeners):
            update_callback()

    @callback
    def _handle_main_update(self) -> None:
        if not self.coordinator.last_update_success:
            return
        try:
            self._record_samples()
        except Exception:  # noqa: BLE001
            self._log_error("Recording operating hours failed")
        self._schedule_process()

    @callback
    def _handle_notification_update(self) -> None:
        if self.coordinator.notifications.last_update_success:
            self._schedule_process()

    @callback
    def _schedule_process(self) -> None:
        if self._closed:
            return
        self.entry.async_create_task(
            self.hass, self._async_process_safe(), f"{DOMAIN} ash box update"
        )

    def _log_error(self, message: str) -> None:
        log = LOGGER.debug if self._error_logged else LOGGER.warning
        self._error_logged = True
        log(message, exc_info=True)

    # --- public API ---------------------------------------------------------

    def hours_now(self, fid: int) -> float | None:
        """Return the current operating hours of a facility."""
        key = self.parameter_keys.get(fid)
        data = self.coordinator.data
        if key is None or data is None or (param := data.parameters.get(key)) is None:
            return None
        return parse_hours(param.value)

    def used_hours(self, fid: int) -> float | None:
        """Return the operating hours since the last emptying, or None."""
        state = self.states.get(fid)
        hours = self.hours_now(fid)
        if state is None or state.hours_at_emptied is None or hours is None:
            return None
        if state.last_emptied is None:
            return None
        return hours_used(hours, state.hours_at_emptied)

    def fill_level(self, fid: int) -> float | None:
        """Return the fill level in percent, or None if unknown."""
        state = self.states.get(fid)
        used = self.used_hours(fid)
        if state is None or used is None:
            return None
        return fill_level(used, state.capacity)

    def rate(self, fid: int) -> float | None:
        """Return the cached operating hours per day, or None."""
        cached = self._rates.get(fid)
        return cached[1] if cached else None

    def forecast(self, fid: int) -> datetime | None:
        """Return when the ash box will be full (full hour), or None."""
        state = self.states.get(fid)
        used = self.used_hours(fid)
        if state is None or used is None:
            return None
        when = forecast_full(dt_util.utcnow(), used, state.capacity, self.rate(fid))
        if when is None:
            return None
        # Full hours only: avoids a new state on every refresh.
        return when.replace(minute=0, second=0, microsecond=0)

    def full_reported_at(self, fid: int) -> datetime | None:
        """Return the first "ash box full" notification since the last emptying."""
        state = self.states.get(fid)
        if state is None or state.last_emptied is None:
            return None
        if not self._notifications_known():
            return None
        return min(
            (
                e.date
                for e in self._events(fid)
                if e.code == CODE_FULL and e.date > state.last_emptied
            ),
            default=None,
        )

    def boiler_stop(self, fid: int) -> datetime | None:
        """Return when the boiler stops at the latest (ash box full + 20 h)."""
        full = self.full_reported_at(fid)
        return full + STOP_AFTER_FULL if full is not None else None

    async def async_emptied(self, fid: int) -> bool:
        """Record an emptying now (button). Returns False if it was a duplicate."""
        hours = self.hours_now(fid)
        if hours is None:
            raise ValueError("Operating hours are unknown")
        async with self._lock:
            accepted = self._apply_emptying(fid, dt_util.utcnow(), hours, "button")
            if accepted:
                await self._async_save()
        self._notify()
        return accepted

    async def async_set_capacity(self, fid: int, capacity: float) -> None:
        """Set the operating hours per filling (learned cycles are kept)."""
        async with self._lock:
            self.states[fid].capacity = clamp_capacity(float(capacity))
            await self._async_save()
        self._notify()

    async def async_close(self) -> None:
        """Stop listening, write the state now and never save again (unload)."""
        self._async_unsubscribe()
        async with self._lock:
            if self._loaded and not self._closed:
                # Also cancels a pending delayed save.
                await self._store.async_save(self._data())
            self._closed = True

    @staticmethod
    async def async_remove_store(hass: HomeAssistant, entry_id: str) -> None:
        """Remove the stored ash box state of a config entry."""
        await Store[dict[str, Any]](
            hass, STORAGE_VERSION, storage_key(entry_id)
        ).async_remove()

    # --- processing ---------------------------------------------------------

    def _apply_emptying(
        self, fid: int, when: datetime, hours: float | None, source: str
    ) -> bool:
        state = self.states[fid]
        if not is_new_emptying(state.last_emptied, when):
            LOGGER.debug(
                "Ignoring ash box emptying of %s at %s (%s): same emptying as %s",
                fid,
                when,
                source,
                state.last_emptied,
            )
            return False
        state.initialized = True
        state.last_emptied = when
        state.hours_at_emptied = hours
        state.source = source
        state.full_reported = False
        LOGGER.debug("Ash box of %s emptied at %s (%s h, %s)", fid, when, hours, source)
        return True

    async def _async_process_safe(self) -> None:
        """Process notifications and update the rate; never raises."""
        try:
            async with self._lock:
                await self._async_process()
        except Exception:  # noqa: BLE001
            self._log_error("Updating the ash box failed")
        self._notify()

    async def _async_process(self) -> None:
        if self._statistics_usable() is False:
            # Recorder still starting: wait, so old notifications are not
            # matched with the current operating hours.
            return
        changed = False
        notifications_known = self._notifications_known()
        for fid, state in self.states.items():
            if self.hours_now(fid) is None:
                continue
            if notifications_known:
                events = self._events(fid)
                if not state.initialized:
                    await self._async_initialize(fid, state, events)
                    changed = True
                changed |= await self._async_process_events(fid, state, events)
            await self._async_update_rate(fid)
        if changed:
            await self._async_save()

    def _notifications_known(self) -> bool:
        notifications = self.coordinator.notifications
        return notifications.history.loaded or notifications.data is not None

    def _events(self, fid: int) -> list[AshBoxEvent]:
        """Return the ash box notifications of a facility, oldest first."""
        events: dict[int, AshBoxEvent] = {}
        notifications = self.coordinator.notifications
        if notifications.history.loaded:
            for nid, record in notifications.history.notifications.items():
                code = record.get("error_id")
                if record.get("facility_id") != fid or code not in (
                    CODE_FULL,
                    CODE_EMPTIED,
                ):
                    continue
                if date := record.get("date"):
                    events[int(nid)] = AshBoxEvent(
                        int(nid), to_utc(datetime.fromisoformat(date)), code
                    )
        if notifications.data is not None:
            for n in notifications.data.by_facility.get(fid, []):
                if n.id is None or n.date is None:
                    continue
                if n.error_id in (CODE_FULL, CODE_EMPTIED):
                    events[n.id] = AshBoxEvent(n.id, to_utc(n.date), n.error_id)
        return sorted(events.values(), key=lambda e: (e.date, e.id))

    async def _async_initialize(
        self, fid: int, state: AshBoxState, events: list[AshBoxEvent]
    ) -> None:
        """Take the newest 179 notification as last emptying (first run only)."""
        state.initialized = True
        emptyings = [e for e in events if e.code == CODE_EMPTIED]
        if not emptyings:
            LOGGER.debug("No ash box emptying known for %s", fid)
            return
        newest = emptyings[-1]
        hours = await self._async_hours_at_or_recent(fid, newest.date)
        self._apply_emptying(fid, newest.date, hours, "initial")

    async def _async_process_events(
        self, fid: int, state: AshBoxState, events: list[AshBoxEvent]
    ) -> bool:
        changed = False
        processed = set(state.processed_ids)
        for event in events:
            if event.id in processed:
                continue
            if event.code == CODE_EMPTIED:
                if not is_new_emptying(state.last_emptied, event.date):
                    continue
                hours = await self._async_hours_at_or_recent(fid, event.date)
                self._apply_emptying(fid, event.date, hours, "notification")
            elif state.last_emptied is None or event.date <= state.last_emptied:
                continue
            elif not state.full_reported:
                await self._async_learn(fid, state, event)
            state.processed_ids.append(event.id)
            processed.add(event.id)
            changed = True
        if len(state.processed_ids) > MAX_PROCESSED_IDS:
            state.processed_ids = sorted(state.processed_ids)[-MAX_PROCESSED_IDS:]
        return changed

    async def _async_learn(
        self, fid: int, state: AshBoxState, event: AshBoxEvent
    ) -> None:
        """Learn a cycle from an "ash box full" notification."""
        state.full_reported = True
        hours = await self._async_hours_at_or_recent(fid, event.date)
        if hours is None or state.hours_at_emptied is None:
            LOGGER.debug(
                "Ash box full of %s: operating hours at %s unknown", fid, event.date
            )
            return
        cycle = hours - state.hours_at_emptied
        if not accept_cycle(cycle, state.capacity):
            LOGGER.debug(
                "Ignoring implausible ash box cycle of %s: %s h (capacity %s h)",
                fid,
                cycle,
                state.capacity,
            )
            return
        state.cycles = [*state.cycles, cycle][-MAX_CYCLES:]
        if (learned := learned_capacity(state.cycles)) is not None:
            state.capacity = clamp_capacity(learned)
        LOGGER.debug(
            "Learned ash box cycle of %s: %s h, capacity %s h",
            fid,
            cycle,
            state.capacity,
        )

    # --- operating hours history --------------------------------------------

    @callback
    def _record_samples(self) -> None:
        """Remember the current operating hours (in memory, one per day persisted)."""
        if self._closed:
            return
        now = dt_util.utcnow()
        persist = False
        for fid, state in self.states.items():
            hours = self.hours_now(fid)
            if hours is None:
                continue
            samples = self._samples.setdefault(fid, [])
            if (
                not samples
                or samples[-1][1] != hours
                or now - samples[-1][0] >= SAMPLE_INTERVAL
            ):
                samples.append((now, hours))
            self._samples[fid] = [s for s in samples if now - s[0] <= SAMPLE_KEEP]
            if (
                not state.samples
                or now - state.samples[-1][0] >= PERSIST_SAMPLE_INTERVAL
            ):
                state.samples = [
                    s for s in state.samples if now - s[0] <= SAMPLE_KEEP
                ] + [(now, hours)]
                persist = True
        if persist and self._loaded and not self._closed:
            self._store.async_delay_save(self._data, SAVE_DELAY)

    def _statistics_usable(self) -> bool | None:
        """Return True if statistics can be queried, None if there is no recorder.

        False while the recorder database is not ready yet (try again later).
        """
        if "recorder" not in self.hass.config.components:
            return None
        ready = get_instance(self.hass).async_db_ready
        return ready.done() and bool(ready.result())

    def _statistic_id(self, fid: int) -> str | None:
        key = self.parameter_keys[fid]
        return er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"{key[0]}_{key[1]}_{key[2]}"
        )

    async def _async_statistics_hours_at(
        self, fid: int, when: datetime
    ) -> tuple[datetime, float] | None:
        """Return (row start, operating hours) at `when` from the statistics."""
        if not self._statistics_usable():
            return None
        statistic_id = self._statistic_id(fid)
        if statistic_id is None:
            return None
        try:
            result = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                when - STATISTICS_LOOKBACK,
                when + timedelta(hours=1),
                {statistic_id},
                "hour",
                {"duration": UnitOfTime.HOURS},
                {"max"},
            )
        except Exception:  # noqa: BLE001
            LOGGER.debug("Reading operating hours statistics failed", exc_info=True)
            return None
        return hours_from_statistics(result.get(statistic_id, []), when)

    async def _async_hours_at(self, fid: int, when: datetime) -> float | None:
        """Return the operating hours at `when` (statistics, else samples)."""
        row = await self._async_statistics_hours_at(fid, when)
        if row is not None:
            return row[1]
        return interpolate_hours(self._sorted_samples(fid), when)

    async def _async_hours_at_or_recent(self, fid: int, when: datetime) -> float | None:
        """Return the operating hours at `when`, else the current ones if recent.

        The current operating hours are only used for events at most DEDUP old;
        for older events the hours stay unknown (no fill level until the next
        emptying) instead of being wrong.
        """
        hours = await self._async_hours_at(fid, when)
        if hours is None and dt_util.utcnow() - when <= DEDUP:
            hours = self.hours_now(fid)
        return hours

    def _sorted_samples(self, fid: int) -> list[tuple[datetime, float]]:
        merged = dict(self.states[fid].samples)
        merged.update(self._samples.get(fid, []))
        return sorted(merged.items())

    async def _async_update_rate(self, fid: int) -> None:
        """Update the cached operating hours per day (at most once per hour)."""
        now = dt_util.utcnow()
        cached = self._rates.get(fid)
        if cached is not None and now - cached[0] < RATE_CACHE:
            return
        hours_now = self.hours_now(fid)
        if hours_now is None:
            return
        row = await self._async_statistics_hours_at(
            fid, now - timedelta(days=RATE_DAYS)
        )
        rate: float | None
        if row is not None:
            rate = rate_from_statistics(row, now, hours_now)
        else:
            rate = rate_from_samples(self._sorted_samples(fid), now, hours_now)
        self._rates[fid] = (now, rate)

    # --- storage ------------------------------------------------------------

    def _data(self) -> dict[str, Any]:
        facilities = dict(self._other_facilities)
        facilities.update(
            {str(fid): state.as_dict() for fid, state in self.states.items()}
        )
        return {"facilities": facilities}

    async def _async_save(self) -> None:
        if self._loaded and not self._closed:
            await self._store.async_save(self._data())


class AshBoxEntity(Entity):
    """Base class of the ash box entities of a facility."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_should_poll = False
    key: str
    """Entity key: translation key `ash_box_<key>`, unique id `<fid>_ash_box_<key>`."""

    def __init__(self, tracker: AshBoxTracker, facility_id: int) -> None:
        """Initialize an ash box entity."""
        key = self.key
        self.tracker = tracker
        self._facility_id = facility_id
        self._attr_translation_key = f"ash_box_{key}"
        self._attr_unique_id = f"{facility_id}_ash_box_{key}"
        self._attr_device_info = facility_device_info(facility_id)

    @property
    def state_data(self) -> AshBoxState:
        """Return the ash box state of the facility."""
        return self.tracker.states[self._facility_id]

    async def async_added_to_hass(self) -> None:
        """Subscribe to ash box updates."""
        await super().async_added_to_hass()
        self.async_on_remove(self.tracker.async_add_listener(self.async_write_ha_state))
