"""Mixergy API client.

Standalone async API client for the Mixergy cloud API (v2).
Handles authentication, token lifecycle, and all tank operations.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from urllib.parse import urlparse

import aiohttp

_LOGGER = logging.getLogger(__name__)

API_ROOT = "https://www.mixergy.io/api/v2"

# Host we are willing to send the bearer token to. HATEOAS links are
# attacker-influenceable (a compromised/misconfigured upstream could serve
# off-host or http:// links); restrict to the Mixergy origin.
_ALLOWED_API_HOST = "www.mixergy.io"

# Token refresh buffer — refresh 5 minutes before expiry
TOKEN_REFRESH_BUFFER = 300
# Default token TTL if the API doesn't tell us (1 hour)
DEFAULT_TOKEN_TTL = 3600
# Per-request timeout: 30 s total prevents indefinite hangs
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
# Largest response body we will buffer. The biggest real payload is the tank
# list on a multi-tank account, which is orders of magnitude below this; the
# cap exists so a malformed or compromised upstream cannot stream an unbounded
# body into the Home Assistant process.
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
# Read granularity for the capped reader; only affects how promptly an
# oversized stream is abandoned.
_READ_CHUNK_BYTES = 64 * 1024


# Holiday length assumed when only a start date is known.
_DEFAULT_HOLIDAY_SPAN_MS = 7 * 24 * 3600 * 1000


class MixergyApiError(Exception):
    """Base exception for Mixergy API errors."""


class MixergyAuthError(MixergyApiError):
    """Authentication failed."""


class MixergyConnectionError(MixergyApiError):
    """Could not reach the Mixergy API."""


class MixergyTankNotFoundError(MixergyApiError):
    """Tank with the specified serial number was not found."""


class HeatSource(StrEnum):
    """Heat source types."""

    ELECTRIC = "electric"
    INDIRECT = "indirect"
    HEAT_PUMP = "heat_pump"
    NONE = "none"


class PVType(StrEnum):
    """PV diverter types."""

    NO_INVERTER = "NO_INVERTER"


class OperatingReason(StrEnum):
    """Why the tank is currently being controlled or heated."""

    AUTO_SCHEDULE = "auto_schedule"
    MANUAL_SCHEDULE = "manual_schedule"
    MANUAL_BOOST = "manual_boost"
    CLEANSING = "cleansing"
    VACATION = "vacation"
    UNKNOWN = "unknown"


# ── Response body reading ─────────────────────────────────────────────────────

async def _read_capped(resp: aiohttp.ClientResponse, context: str) -> str:
    """Read a response body as text, refusing to buffer more than the cap.

    aiohttp's own ``json()``/``text()`` read to completion, so a malformed or
    compromised upstream could stream an unbounded body straight into the Home
    Assistant process. Both shapes are bounded here:

    - a declared ``Content-Length`` over the cap is rejected before any body is
      read, so an oversized declared payload costs nothing;
    - a chunked (or lying) response is read incrementally and abandoned the
      moment the accumulated size exceeds the cap, so it can never be fully
      buffered.

    The error deliberately carries only sizes and the caller-supplied context —
    never response content, headers, URLs or credentials, since these surface
    in config-flow errors and logs.
    """
    declared = resp.headers.get("Content-Length")
    if declared is not None:
        try:
            if int(declared) > MAX_RESPONSE_BYTES:
                raise MixergyConnectionError(
                    f"{context} declared {int(declared)} bytes, "
                    f"over the {MAX_RESPONSE_BYTES} byte limit"
                )
        except ValueError:
            # A malformed header tells us nothing; the streaming cap below
            # still bounds the read.
            pass

    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.content.iter_chunked(_READ_CHUNK_BYTES):
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise MixergyConnectionError(
                f"{context} exceeded the {MAX_RESPONSE_BYTES} byte limit"
            )
        chunks.append(chunk)

    body = b"".join(chunks)
    encoding = resp.charset or "utf-8"
    try:
        return body.decode(encoding, errors="strict")
    except (UnicodeDecodeError, LookupError) as err:
        raise MixergyConnectionError(
            f"{context} was not valid {encoding} text"
        ) from err


async def _read_capped_json(resp: aiohttp.ClientResponse, context: str) -> Any:
    """Read and decode a JSON body under the same cap as :func:`_read_capped`.

    Used in place of ``resp.json()`` everywhere. Note the Mixergy settings and
    schedule endpoints answer with a ``text/plain`` content type, so the body
    is decoded with ``json.loads`` rather than aiohttp's content-type-checked
    helper.
    """
    text = await _read_capped(resp, context)
    try:
        return json.loads(text)
    except ValueError as err:
        raise MixergyConnectionError(f"{context} was not valid JSON") from err


# ── Format helpers ────────────────────────────────────────────────────────────

def _require_object(
    value: Any,
    context: str,
    error_type: type[MixergyApiError] = MixergyConnectionError,
) -> dict[str, Any]:
    """Require a decoded JSON object and keep schema faults typed."""
    if not isinstance(value, dict):
        raise error_type(f"{context} was not a JSON object")
    return value


def _require_array(value: Any, context: str) -> list[Any]:
    """Require a decoded JSON array and keep schema faults typed."""
    if not isinstance(value, list):
        raise MixergyConnectionError(f"{context} was not a JSON array")
    return value

def _as_float(value: Any, default: float = 0.0) -> float:
    """Coerce an API value to a finite float, else return default.

    Cloud responses occasionally carry null, strings, or non-finite numbers;
    feeding those straight into entities (or the energy integrator) produces
    bad states. Normalise at the boundary.
    """
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _as_optional_float(value: Any) -> float | None:
    """Coerce an API value to a finite float, preserving missing data."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _as_epoch_ms_datetime(value: Any) -> datetime | None:
    """Convert a finite, positive epoch-millisecond value to UTC."""
    if isinstance(value, bool):
        return None
    milliseconds = _as_optional_float(value)
    if milliseconds is None or milliseconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(milliseconds / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _operating_reason(value: Any) -> OperatingReason | None:
    """Normalise the cloud's free-form control source to stable HA states."""
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip().lower().replace("_", "").replace("-", "")
    known = {
        "autoschedule": OperatingReason.AUTO_SCHEDULE,
        "schedule": OperatingReason.MANUAL_SCHEDULE,
        "manualschedule": OperatingReason.MANUAL_SCHEDULE,
        "boost": OperatingReason.MANUAL_BOOST,
        "manualboost": OperatingReason.MANUAL_BOOST,
        "cleansing": OperatingReason.CLEANSING,
        "cleansingcycle": OperatingReason.CLEANSING,
        "vacation": OperatingReason.VACATION,
    }
    return known.get(normalized, OperatingReason.UNKNOWN)


def _as_bool(value: Any, default: bool = False) -> bool:
    """Coerce common API boolean encodings without treating "false" as true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1"}:
            return True
        if normalized in {"false", "0"}:
            return False
    return default


def _require_safe_link(href: Any, link_name: str) -> str:
    """Validate a discovered HATEOAS link before we send a token to it.

    aiohttp ``ssl=True`` only enforces TLS *when* the URL is https://; an
    http:// link silently downgrades and leaks the bearer token over
    plaintext, and an off-host link exfiltrates it to a third party. Reject
    anything that isn't https:// on the Mixergy origin.
    """
    if not isinstance(href, str) or not href:
        raise MixergyConnectionError(
            f"Missing required API link '{link_name}'"
        )
    try:
        parsed = urlparse(href)
    except ValueError as err:
        # urlparse itself raises for malformed URLs (e.g. an unclosed IPv6
        # bracket). Attacker-influenceable input must stay inside the
        # MixergyApiError taxonomy — an untyped ValueError would escape as a
        # raw traceback from the coordinator and as "unknown" in the flows.
        raise MixergyConnectionError(
            f"API link '{link_name}' is not a parseable URL"
        ) from err
    if parsed.scheme != "https":
        raise MixergyConnectionError(
            f"API link '{link_name}' is not HTTPS: {href[:60]} "
            "(refusing to leak bearer token over plaintext)"
        )
    host = parsed.hostname or ""
    if host != _ALLOWED_API_HOST:
        raise MixergyConnectionError(
            f"API link '{link_name}' points to unexpected host "
            f"'{host}' (refusing to send token off the Mixergy origin)"
        )
    if parsed.username is not None or parsed.password is not None:
        raise MixergyConnectionError(
            f"API link '{link_name}' contains user information "
            "(refusing an ambiguous credential-bearing URL)"
        )
    try:
        port = parsed.port
    except ValueError as err:
        raise MixergyConnectionError(
            f"API link '{link_name}' contains an invalid port"
        ) from err
    if port not in (None, 443):
        raise MixergyConnectionError(
            f"API link '{link_name}' uses unexpected port {port}"
        )
    return href


def _require_link(links: dict[str, Any], link_name: str) -> str:
    """Extract and validate one HATEOAS link object."""
    raw_link = links.get(link_name)
    if raw_link is None:
        return _require_safe_link(None, link_name)
    link = _require_object(raw_link, f"API link '{link_name}'")
    return _require_safe_link(link.get("href"), link_name)


def _api_to_ha_heat_source(api_value: Any) -> str:
    """Normalise API heat-source format to HA-facing format.

    The Mixergy API uses "heatpump" (no underscore) for the schedule's
    defaultHeatSource field, but the HA select/sensor entities use "heat_pump"
    (with underscore) to match their translation keys.
    """
    if not isinstance(api_value, str):
        raise MixergyConnectionError(
            "Schedule defaultHeatSource was not a string"
        )
    if api_value not in {"electric", "indirect", "heatpump"}:
        raise MixergyConnectionError(
            f"Unsupported schedule heat source: {api_value}"
        )
    return "heat_pump" if api_value == "heatpump" else api_value


# The writable heat sources, derived from the enum so a new source added
# there (and to const.HEAT_SOURCE_OPTIONS for the select) is accepted here
# without a third hand-typed copy of the list.
_WRITABLE_HEAT_SOURCES = frozenset(
    hs.value for hs in HeatSource if hs is not HeatSource.NONE
)


def _ha_to_api_heat_source(ha_value: str) -> str:
    """Normalise HA-facing heat-source format back to API format."""
    if ha_value not in _WRITABLE_HEAT_SOURCES:
        raise MixergyApiError(f"Unsupported heat source: {ha_value}")
    return "heatpump" if ha_value == "heat_pump" else ha_value


class ElectricPowerSource(StrEnum):
    """Which measurement field the electric heat power was derived from."""

    IMMERSION_ENERGY = "immersion_energy"
    CLAMP_POWER = "clamp_power"
    IDLE = "idle"


# A domestic immersion element is 3 kW class (a captured cleansing cycle
# reported ~2.8 kW). A per-minute ``energy`` sample implying more than this is
# not a one-minute immersion reading — most likely a cumulative counter or a
# unit change — and integrating it would permanently inflate the kWh total.
MAX_PLAUSIBLE_IMMERSION_POWER_W = 10_000.0


def _immersion_power_w(value: Any) -> float | None:
    """Convert the measurement's ``energy`` (J per 1-minute report) to watts."""
    if isinstance(value, bool):
        return None
    joules = _as_optional_float(value)
    if joules is None or joules < 0:
        return None
    watts = joules / 60
    if watts > MAX_PLAUSIBLE_IMMERSION_POWER_W:
        _LOGGER.warning(
            "Ignoring implausible immersion energy reading %s J (%.0f W); "
            "electric heat power is unavailable for this report",
            value,
            watts,
        )
        return None
    return watts


@dataclass
class TankMeasurement:
    """Snapshot of the latest tank measurement."""

    hot_water_temperature: float | None = None
    coldest_water_temperature: float | None = None
    charge: float | None = None
    target_charge: float | None = None
    electric_heat_source: bool = False
    indirect_heat_source: bool = False
    heatpump_heat_source: bool = False
    in_holiday_mode: bool = False
    pv_power_kw: float | None = None
    clamp_power_w: float | None = None
    # Whether the report carried the ``energy`` key at all. The cloud omits it
    # entirely while the immersion is off, so absence and a malformed value
    # mean different things (idle versus unknown).
    immersion_energy_reported: bool = False
    immersion_power_w: float | None = None
    active_heat_source: HeatSource = HeatSource.NONE
    is_heating: bool = False
    operating_reason: OperatingReason | None = None
    recorded_time: datetime | None = None
    received_time: datetime | None = None
    report_is_fresh: bool | None = None

    @property
    def electric_power_source(self) -> ElectricPowerSource:
        """Name the reading that backs the electric heat power sensor.

        ``energy`` is the immersion element's own consumption, so it wins
        whenever the report carries it — including when the immersion runs
        while another heat source is nominally active (cleansing, or a heat
        pump that cannot reach temperature). Without it, a tank that says the
        electric immersion is on falls back to ``clampPower``, the reading this
        sensor used before ``energy`` was understood: on a PV-diverter tank
        that is the diverter's CT clamp, not a direct immersion measurement.
        """
        if self.immersion_energy_reported:
            return ElectricPowerSource.IMMERSION_ENERGY
        if self.electric_heat_source:
            return ElectricPowerSource.CLAMP_POWER
        return ElectricPowerSource.IDLE

    @property
    def electric_heat_power_w(self) -> float | None:
        """Electric immersion power in watts; None when it cannot be known."""
        source = self.electric_power_source
        if source is ElectricPowerSource.IMMERSION_ENERGY:
            return self.immersion_power_w
        if source is ElectricPowerSource.CLAMP_POWER:
            return self.clamp_power_w
        return 0.0


@dataclass
class TankSettings:
    """Tank settings from the API."""

    target_temperature: float = 0.0
    dsr_enabled: bool = False
    frost_protection_enabled: bool = False
    distributed_computing_enabled: bool = False
    cleansing_temperature: float = 0.0
    divert_exported_enabled: bool = False
    pv_cut_in_threshold: float = 0.0
    pv_charge_limit: float = 0.0
    pv_target_current: float = 0.0
    pv_over_temperature: float = 0.0


# Weekday names as the schedule document spells them ("mon" … "sun"), plus the
# full English names so a capitalised or spelled-out variant still parses.
# Index matches datetime.weekday(): Monday is 0.
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WEEKDAY_ALIASES = {
    **{day: day for day in _WEEKDAYS},
    "monday": "mon",
    "tuesday": "tue",
    "wednesday": "wed",
    "thursday": "thu",
    "friday": "fri",
    "saturday": "sat",
    "sunday": "sun",
}


def _schedule_day(value: Any) -> str | None:
    """Normalise one schedule weekday; None for anything unrecognised.

    Integers are deliberately rejected: whether 0 means Monday or Sunday is
    not attested, and guessing wrong would shift every charge by a day.
    """
    if not isinstance(value, str):
        return None
    return _WEEKDAY_ALIASES.get(value.strip().lower())


def _schedule_time(value: Any) -> str | None:
    """Normalise an ``HH:MM`` (or ``HH:MM:SS``) wall-clock time to ``HH:MM``."""
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        return None
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    return f"{hour:02d}:{minute:02d}"


def _schedule_percent(value: Any) -> float | None:
    """A 0–100 schedule percentage, or None when absent or out of range."""
    if isinstance(value, bool):
        return None
    result = _as_optional_float(value)
    if result is None or not 0 <= result <= 100:
        return None
    return result


@dataclass(frozen=True)
class ScheduledCharge:
    """One charge event of the tank's own weekly programme (read-only)."""

    days: tuple[str, ...]
    time: str
    target_charge: float | None = None
    maintain_on: float | None = None
    maintain_off: float | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly form for entity attributes."""
        return {
            "days": list(self.days),
            "time": self.time,
            "target_charge": self.target_charge,
            "maintain_on": self.maintain_on,
            "maintain_off": self.maintain_off,
        }


@dataclass(frozen=True)
class ScheduledHeatSource:
    """One heat-source change of the tank's own daily programme (read-only)."""

    start_time: str
    heat_source: str

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly form for entity attributes."""
        return {"start_time": self.start_time, "heat_source": self.heat_source}


def _parse_charge_programme(value: Any) -> tuple[ScheduledCharge, ...]:
    """Parse ``schedule`` tolerantly; skip whatever does not match.

    The document shape comes from third-party captures, not vendor docs, so an
    unexpected entry is dropped rather than failing the poll. Parsing never
    touches ``TankSchedule.raw``, which is what writes send back verbatim.
    """
    if not isinstance(value, list):
        return ()
    charges: list[ScheduledCharge] = []
    for block in value:
        if not isinstance(block, dict):
            continue
        raw_days = block.get("days")
        if not isinstance(raw_days, list):
            continue
        days = {day for d in raw_days if (day := _schedule_day(d)) is not None}
        if not days:
            continue
        ordered_days = tuple(day for day in _WEEKDAYS if day in days)
        items = block.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            if (at := _schedule_time(item.get("time"))) is None:
                continue
            maintain = item.get("maintain")
            if not isinstance(maintain, dict):
                maintain = {}
            charges.append(
                ScheduledCharge(
                    days=ordered_days,
                    time=at,
                    target_charge=_schedule_percent(item.get("set")),
                    maintain_on=_schedule_percent(maintain.get("on")),
                    maintain_off=_schedule_percent(maintain.get("off")),
                )
            )
    return tuple(sorted(charges, key=lambda c: (c.time, c.days)))


def _parse_heat_source_programme(value: Any) -> tuple[ScheduledHeatSource, ...]:
    """Parse ``heatSourceSchedule`` tolerantly; skip whatever does not match."""
    if not isinstance(value, list):
        return ()
    changes: list[ScheduledHeatSource] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        at = _schedule_time(item.get("startTime"))
        source = item.get("heatSource")
        if at is None or not isinstance(source, str):
            continue
        source = source.strip().lower()
        if source not in {"electric", "indirect", "heatpump"}:
            continue
        changes.append(
            ScheduledHeatSource(
                start_time=at,
                heat_source=_api_to_ha_heat_source(source),
            )
        )
    return tuple(sorted(changes, key=lambda c: c.start_time))


@dataclass
class TankSchedule:
    """Tank schedule from the API."""

    raw: dict[str, Any] = field(default_factory=dict)
    holiday_start: datetime | None = None
    holiday_end: datetime | None = None
    default_heat_source: str = "electric"
    charge_programme: tuple[ScheduledCharge, ...] = ()
    heat_source_programme: tuple[ScheduledHeatSource, ...] = ()

    def next_charge(
        self, now: datetime
    ) -> tuple[datetime, ScheduledCharge] | None:
        """Return the next programmed charge strictly after ``now``.

        Programme times are wall-clock times, so they are placed in ``now``'s
        timezone (Home Assistant's configured zone). None when the tank has no
        fixed programme — for example while it follows its learned automatic
        schedule, which reports empty programme arrays.
        """
        best: tuple[datetime, ScheduledCharge] | None = None
        for offset in range(8):
            day = (now + timedelta(days=offset)).date()
            weekday = _WEEKDAYS[day.weekday()]
            for charge in self.charge_programme:
                if weekday not in charge.days:
                    continue
                hour, minute = (int(p) for p in charge.time.split(":"))
                when = datetime(
                    day.year, day.month, day.day, hour, minute, tzinfo=now.tzinfo
                )
                if when > now and (best is None or when < best[0]):
                    best = (when, charge)
            if best is not None:
                return best
        return None


@dataclass
class TankInfo:
    """Static tank information."""

    serial_number: str = ""
    model_code: str = ""
    firmware_version: str = "0.0.0"
    has_pv_diverter: bool = False


@dataclass
class TankData:
    """Complete tank data bundle returned by the coordinator."""

    info: TankInfo = field(default_factory=TankInfo)
    measurement: TankMeasurement = field(default_factory=TankMeasurement)
    settings: TankSettings = field(default_factory=TankSettings)
    schedule: TankSchedule = field(default_factory=TankSchedule)
    last_update_time: datetime | None = None


class MixergyApiClient:
    """Async API client for the Mixergy cloud API.

    This is a standalone client that does NOT depend on Home Assistant.
    It only requires an aiohttp.ClientSession.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        serial_number: str,
    ) -> None:
        """Initialise the API client."""
        self._session = session
        self._username = username
        self._password = password
        self._serial_number = serial_number.upper()

        # Auth state
        self._token: str | None = None
        self._token_expiry: float = 0.0

        # Discovered URLs (HATEOAS)
        self._login_url: str | None = None
        self._tanks_url: str | None = None
        self._measurement_url: str | None = None
        self._control_url: str | None = None
        self._settings_url: str | None = None
        self._schedule_url: str | None = None

        # Static info
        self._tank_info = TankInfo(serial_number=self._serial_number)

        # Concurrency guards
        self._auth_lock = asyncio.Lock()
        self._discover_lock = asyncio.Lock()

        # Last-known-good sub-fetch results. fetch_all() falls back to
        # these when settings/schedule sub-fetches fail transiently —
        # measurement (the primary signal) still updates; settings and
        # schedule are slow-changing and tolerate a brief miss without
        # blanking every entity to `unavailable`.
        self._last_settings: TankSettings | None = None
        self._last_schedule: TankSchedule | None = None

        # Serialises schedule read-modify-write operations
        # (set_holiday_dates, clear_holiday_dates, set_default_heat_source).
        # Each fetches the current schedule, mutates a field, and PUTs the
        # whole object back. Two near-simultaneous callers (UI button +
        # automation, or two automations firing on overlapping triggers)
        # could read the same starting point, mutate independent fields,
        # and overwrite each other — only one mutation wins. Lock makes
        # GET-mutate-PUT atomic from the integration's perspective.
        self._schedule_write_lock = asyncio.Lock()

    # ── Authentication ───────────────────────────────────────────────

    @property
    def _token_valid(self) -> bool:
        """Check if the current token is still valid."""
        return (
            self._token is not None
            and time.time() < self._token_expiry - TOKEN_REFRESH_BUFFER
        )

    async def _discover_login_url(self) -> None:
        """Walk the HATEOAS links to find the login endpoint."""
        if self._login_url is not None:
            return

        try:
            async with self._session.get(
                API_ROOT,
                ssl=True,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    raise MixergyConnectionError(
                        f"Root endpoint returned {resp.status}"
                    )
                root = _require_object(
                        await _read_capped_json(resp, "Root response"),
                        "Root response",
                    )
                root_links = _require_object(root.get("_links"), "Root links")
                account_url = _require_link(root_links, "account")

            async with self._session.get(
                account_url,
                ssl=True,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    raise MixergyConnectionError(
                        f"Account endpoint returned {resp.status}"
                    )
                account = _require_object(
                    await _read_capped_json(resp, "Account response"),
                    "Account response",
                )
                account_links = _require_object(
                    account.get("_links"), "Account links"
                )
                self._login_url = _require_link(account_links, "login")

        except (
            TimeoutError,
            aiohttp.ClientError,
            KeyError,
            json.JSONDecodeError,
        ) as err:
            raise MixergyConnectionError(
                f"Failed to discover login URL: {err}"
            ) from err

    async def authenticate(self) -> bool:
        """Authenticate with the Mixergy API and obtain a token.

        Returns True on success. Raises MixergyAuthError on failure.
        """
        async with self._auth_lock:
            # Re-check inside the lock — a peer coroutine may have refreshed
            # while we were waiting.
            if self._token_valid:
                return True

            # Clear stale token
            self._token = None
            self._token_expiry = 0.0

            await self._discover_login_url()

            login_url = self._require_url(self._login_url, "login")
            try:
                async with self._session.post(
                    login_url,
                    json={"username": self._username, "password": self._password},
                    ssl=True,
                    timeout=REQUEST_TIMEOUT,
                    allow_redirects=False,
                ) as resp:
                    if resp.status in (400, 401, 403):
                        raise MixergyAuthError("Invalid username or password")
                    if resp.status != 201:
                        # NOT MixergyAuthError. The coordinator maps that to
                        # ConfigEntryAuthFailed, which stops polling and tells
                        # the user their credentials are wrong — so a cloud
                        # 500/503 would raise a sticky re-authenticate prompt
                        # during an outage the user cannot do anything about.
                        # Every other endpoint already treats 5xx as retryable.
                        raise MixergyConnectionError(
                            f"Authentication endpoint returned {resp.status}"
                        )

                    data = _require_object(
                        await _read_capped_json(resp, "Authentication response"),
                        "Authentication response",
                        MixergyAuthError,
                    )
                    token = data.get("token")
                    if not isinstance(token, str) or not token:
                        raise MixergyAuthError(
                            "Authentication response missing a valid token"
                        )
                    self._token = token

                    # Use token TTL from API response if available, but don't
                    # trust it blindly: a non-numeric/zero TTL would crash the
                    # arithmetic, and a TTL below the refresh buffer would make
                    # the token instantly "expired" — forcing a fresh login on
                    # every request and risking API throttling. Clamp it.
                    ttl = data.get("ttl", DEFAULT_TOKEN_TTL)
                    if (
                        not isinstance(ttl, (int, float))
                        or isinstance(ttl, bool)
                        or not math.isfinite(ttl)
                        or ttl <= 0
                    ):
                        # NaN survives both the isinstance and the <= 0 check
                        # (every NaN comparison is False), so it would reach the
                        # arithmetic below and make _token_expiry NaN. A NaN
                        # expiry never compares as expired, so the client would
                        # reuse a dead token forever and 401 on every poll.
                        # bool is an int subclass; True would become a 1 s TTL.
                        ttl = DEFAULT_TOKEN_TTL
                    ttl = max(ttl, TOKEN_REFRESH_BUFFER * 2)
                    self._token_expiry = time.time() + ttl

                    _LOGGER.debug("Authenticated successfully, token TTL=%s", ttl)
                    return True

            except (TimeoutError, aiohttp.ClientError) as err:
                raise MixergyConnectionError(
                    f"Authentication request failed: {err}"
                ) from err
            except (json.JSONDecodeError, ValueError) as err:
                raise MixergyAuthError(
                    f"Malformed authentication response: {err}"
                ) from err

    def invalidate_token(self) -> None:
        """Force token invalidation (e.g. after a 401 during polling)."""
        self._token = None
        self._token_expiry = 0.0

    @property
    def _auth_headers(self) -> dict[str, str]:
        """Get authorization headers."""
        return {"Authorization": f"Bearer {self._token}"}

    def _require_url(self, url: str | None, name: str) -> str:
        """Snapshot a discovered URL, raising a typed error when absent.

        fetch_all() gathers three sub-fetches concurrently, and the 404/410
        handler in _request_with_reauth nulls the whole discovery cache
        mid-flight. A sibling sub-fetch that already passed _discover_tank()'s
        fast path can then observe a None URL. An `assert` here would (a)
        escape the MixergyApiError taxonomy — the coordinator would log an
        untyped traceback instead of a clean UpdateFailed — and (b) be
        stripped entirely under `python -O`, passing None to aiohttp.
        MixergyConnectionError retries cleanly on the next poll, which
        re-runs discovery.
        """
        if url is None:
            raise MixergyConnectionError(
                f"Discovered URL for '{name}' is no longer cached; "
                "the next request will re-discover"
            )
        return url

    # ── Tank Discovery ───────────────────────────────────────────────

    async def _ensure_authenticated(self) -> None:
        """Make sure we have a valid token, re-authenticating if needed."""
        if not self._token_valid:
            await self.authenticate()

    async def _discover_tank(self) -> None:
        """Discover the tank URLs from the API (HATEOAS walk)."""
        # Fast path — already discovered.
        if self._measurement_url is not None:
            return

        async with self._discover_lock:
            # Re-check after acquiring the lock; concurrent first-refresh
            # callers (gather of measurement/settings/schedule) would
            # otherwise each issue a full HATEOAS walk.
            if self._measurement_url is not None:
                return

            await self._ensure_authenticated()

            try:
                # Get tanks list URL from root. Authenticated discovery now
                # goes through _request_with_reauth so a server-side token
                # revocation is retried/surfaced as MixergyAuthError instead
                # of being misreported as a connectivity failure.
                async with await self._request_with_reauth(
                    "GET", API_ROOT
                ) as resp:
                    if resp.status != 200:
                        raise MixergyConnectionError(
                            f"Root endpoint returned {resp.status}"
                        )
                    root = _require_object(
                        await _read_capped_json(resp, "Root response"),
                        "Root response",
                    )
                    root_links = _require_object(root.get("_links"), "Root links")
                    self._tanks_url = _require_link(root_links, "tanks")

                # Get list of tanks
                async with await self._request_with_reauth(
                    "GET", self._tanks_url
                ) as resp:
                    if resp.status != 200:
                        raise MixergyConnectionError(
                            f"Tanks endpoint returned {resp.status}"
                        )
                    data = _require_object(
                        await _read_capped_json(resp, "Tanks response"),
                        "Tanks response",
                    )
                    embedded = _require_object(
                        data.get("_embedded"), "Tanks embedded data"
                    )
                    tanks = _require_array(embedded.get("tankList"), "Tank list")

                # Find our tank
                tank = None
                for raw_tank in tanks:
                    t = _require_object(raw_tank, "Tank list entry")
                    serial = t.get("serialNumber")
                    if (
                        isinstance(serial, str)
                        and serial.strip().upper() == self._serial_number
                    ):
                        tank = t
                        break

                if tank is None:
                    raise MixergyTankNotFoundError(
                        f"No tank with serial number {self._serial_number}"
                    )

                firmware_version = tank.get("firmwareVersion", "0.0.0")
                if not isinstance(firmware_version, str):
                    firmware_version = "0.0.0"

                # Get detailed tank info
                tank_links = _require_object(
                    tank.get("_links"), "Tank list entry links"
                )
                tank_url = _require_link(tank_links, "self")
                async with await self._request_with_reauth(
                    "GET", tank_url
                ) as resp:
                    if resp.status != 200:
                        raise MixergyConnectionError(
                            f"Tank detail endpoint returned {resp.status}"
                        )
                    detail = _require_object(
                        await _read_capped_json(resp, "Tank detail response"),
                        "Tank detail response",
                    )

                # Validate every required HATEOAS link (https + Mixergy host)
                # before we cache it and start sending the bearer token to it.
                links = _require_object(detail.get("_links"), "Tank detail links")
                measurement_url = _require_link(links, "latest_measurement")
                control_url = _require_link(links, "control")
                settings_url = _require_link(links, "settings")
                schedule_url = _require_link(links, "schedule")

                model_code = detail.get("tankModelCode", "Unknown")
                if not isinstance(model_code, str):
                    model_code = "Unknown"

                # Parse PV diverter presence
                config_json = detail.get("configuration", "{}")
                has_pv_diverter = False
                try:
                    config = json.loads(config_json)
                    if isinstance(config, dict):
                        pv_type = config.get("mixergyPvType", "NO_INVERTER")
                        has_pv_diverter = (
                            isinstance(pv_type, str)
                            and pv_type != "NO_INVERTER"
                        )
                except (json.JSONDecodeError, TypeError):
                    pass

                # Publish discovery atomically only after every required link
                # and metadata field has validated. A failed late link must not
                # make the measurement-only fast path skip future discovery.
                self._measurement_url = measurement_url
                self._control_url = control_url
                self._settings_url = settings_url
                self._schedule_url = schedule_url
                self._tank_info.firmware_version = firmware_version
                self._tank_info.model_code = model_code
                self._tank_info.has_pv_diverter = has_pv_diverter

                _LOGGER.debug(
                    "Tank discovered: model=%s, fw=%s, pv=%s",
                    self._tank_info.model_code,
                    self._tank_info.firmware_version,
                    self._tank_info.has_pv_diverter,
                )

            except (
                TimeoutError,
                aiohttp.ClientError,
                json.JSONDecodeError,
                KeyError,
            ) as err:
                raise MixergyConnectionError(
                    f"Failed to discover tank: {err}"
                ) from err

    # ── Data Fetching ────────────────────────────────────────────────

    async def _request_with_reauth(
        self,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> aiohttp.ClientResponse:
        """Make an API request, re-authenticating on 401.

        Only ``json=<dict>`` request bodies are supported (we replay
        ``kwargs`` verbatim on the 401 retry). Passing ``data=<stream>``
        or any other one-shot body would silently send an empty payload
        on the second attempt. Raises rather than asserts, deliberately:
        asserts are stripped under -O, and this module argues against
        them elsewhere for exactly that reason.
        """
        if "data" in kwargs:
            raise TypeError(
                "_request_with_reauth: pass `json=<dict>` instead of "
                "`data=...`; the retry path replays kwargs and one-shot "
                "streams would be exhausted on the first attempt"
            )
        await self._ensure_authenticated()

        # Network-layer failures (DNS, TLS, connection reset, timeout) must
        # be normalised to MixergyConnectionError here — otherwise a raw
        # aiohttp.ClientError escapes the API boundary during polling and
        # the coordinator (which only knows MixergyApiError subclasses)
        # surfaces an untyped traceback instead of a clean UpdateFailed.
        try:
            resp = await self._session.request(
                method, url, headers=self._auth_headers, ssl=True,
                timeout=REQUEST_TIMEOUT, allow_redirects=False, **kwargs
            )
        except (TimeoutError, aiohttp.ClientError) as err:
            raise MixergyConnectionError(
                f"Request to {url} failed: {err}"
            ) from err

        if resp.status == 401:
            _LOGGER.debug("Got 401, re-authenticating...")
            resp.release()
            self.invalidate_token()
            await self.authenticate()
            try:
                resp = await self._session.request(
                    method, url, headers=self._auth_headers, ssl=True,
                    timeout=REQUEST_TIMEOUT, allow_redirects=False, **kwargs
                )
            except (TimeoutError, aiohttp.ClientError) as err:
                raise MixergyConnectionError(
                    f"Request to {url} failed after re-auth: {err}"
                ) from err

        # Still rejected after a fresh login (or a 403 the retry can't fix):
        # the credentials are genuinely bad/revoked. Surface MixergyAuthError
        # so the coordinator opens HA's reauth flow, instead of looping on a
        # retryable MixergyConnectionError forever.
        if resp.status in (401, 403):
            resp.release()
            self.invalidate_token()
            raise MixergyAuthError(
                f"Authentication rejected for {url} (status {resp.status})"
            )

        # 404/410 on a discovered HATEOAS URL means the cached link is
        # stale — the cloud API rotated endpoints or the tank firmware
        # update changed the URL shape. Without this guard the
        # coordinator kept hitting the dead URL every poll forever, and
        # the only user remedy was to reload the integration. Clear the
        # cached discovery so the NEXT call re-runs _discover_tank().
        #
        # 3xx joins the list because redirects are never followed
        # (allow_redirects=False, so a redirect can't replay the bearer
        # token elsewhere): a permanent redirect on a cached endpoint is
        # the same "this URL moved" signal as a 404 — without clearing,
        # an endpoint rotation signalled via 301/308 would fail every
        # poll forever, the exact failure mode this guard exists for.
        # The response still propagates as a non-200 to the caller; the
        # NEXT poll walks discovery and picks up the new links.
        if resp.status in (301, 302, 303, 307, 308, 404, 410):
            _LOGGER.warning(
                "Mixergy URL %s returned %s — clearing cached HATEOAS "
                "discovery so the next request re-discovers",
                url, resp.status,
            )
            self._measurement_url = None
            self._control_url = None
            self._settings_url = None
            self._schedule_url = None
            # tank_url is keyed by serial so it survives — only the
            # per-tank sub-endpoints can rotate independently.

        return resp

    async def fetch_measurement(self) -> TankMeasurement:
        """Fetch the latest measurement from the tank."""
        await self._discover_tank()

        url = self._require_url(self._measurement_url, "measurement")
        async with await self._request_with_reauth("GET", url) as resp:
            if resp.status != 200:
                raise MixergyConnectionError(
                    f"Measurement fetch failed: {resp.status}"
                )
            try:
                data = _require_object(
                    await _read_capped_json(resp, "Measurement response"),
                    "Measurement response",
                )
            except (aiohttp.ClientError, ValueError) as err:
                raise MixergyConnectionError(
                    f"Measurement response was not valid JSON: {err}"
                ) from err

        measurement = TankMeasurement(
            hot_water_temperature=_as_optional_float(data.get("topTemperature")),
            coldest_water_temperature=_as_optional_float(data.get("bottomTemperature")),
            charge=_as_optional_float(data.get("charge")),
            recorded_time=_as_epoch_ms_datetime(data.get("recordedTime")),
            received_time=_as_epoch_ms_datetime(data.get("receivedTime")),
        )

        # PV power: API returns energy in joules per minute
        if "pvEnergy" in data:
            pv_energy = _as_optional_float(data["pvEnergy"])
            measurement.pv_power_kw = (
                pv_energy / 60000 if pv_energy is not None else None
            )
        if "clampPower" in data:
            measurement.clamp_power_w = _as_optional_float(data["clampPower"])
        # Immersion consumption: joules over the report's one-minute window,
        # present only while the element is energised. Cross-checked against a
        # captured report (energy 169623 J with 231.8 V × 12.14 A ≈ 2.81 kW,
        # and 169623 / 60 ≈ 2.83 kW) — the same J/min convention as pvEnergy.
        if "energy" in data:
            measurement.immersion_energy_reported = True
            measurement.immersion_power_w = _immersion_power_w(data["energy"])

        # Parse state JSON
        try:
            # The cloud returns `state` as EITHER a JSON-encoded string or
            # an already-decoded object, depending on the tank/firmware —
            # both shapes are attested in captured payloads. json.loads() on
            # a dict raises TypeError, which the handler below catches, so
            # the object form silently degraded EVERYTHING parsed here:
            # target charge 0, heat source none, not heating, holiday off,
            # with only a warning in the log. Plausible-looking and wrong.
            raw_state = data.get("state", "{}")
            state = raw_state if isinstance(raw_state, dict) else json.loads(raw_state)
            current = state.get("current", {})

            measurement.target_charge = _as_optional_float(current.get("target"))

            # Holiday mode
            source = current.get("source", "")
            measurement.operating_reason = _operating_reason(source)
            measurement.in_holiday_mode = (
                measurement.operating_reason is OperatingReason.VACATION
            )

            # Parsed regardless of holiday mode. The tank still heats while
            # away — frost protection, anti-legionella, and the pre-return
            # reheat all run — and the payload reports heat_source/immersion
            # normally during Vacation. Skipping this block left is_heating and
            # every per-source flag False, which zeroed the power sensor and
            # stopped the energy and cost accumulators for the whole holiday.
            # in_holiday_mode stays an independent flag above.
            #
            # `or` (not the .get default) guards against an explicit null
            # value for these keys — .get only substitutes when the key is
            # absent, so a present-but-None value would crash on .lower().
            heat_source_str = (current.get("heat_source") or "none").lower()
            immersion_on = (current.get("immersion") or "off").lower() == "on"

            if heat_source_str == "indirect":
                measurement.active_heat_source = HeatSource.INDIRECT
                measurement.indirect_heat_source = immersion_on
                measurement.is_heating = immersion_on
            elif heat_source_str == "electric":
                measurement.active_heat_source = HeatSource.ELECTRIC
                measurement.electric_heat_source = immersion_on
                measurement.is_heating = immersion_on
            elif heat_source_str == "heatpump":
                measurement.active_heat_source = HeatSource.HEAT_PUMP
                measurement.heatpump_heat_source = immersion_on
                measurement.is_heating = immersion_on
            else:
                measurement.active_heat_source = HeatSource.NONE

        except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as err:
            _LOGGER.warning("Failed to parse measurement state: %s", err)

        return measurement

    async def fetch_settings(self) -> TankSettings:
        """Fetch tank settings."""
        await self._discover_tank()

        url = self._require_url(self._settings_url, "settings")
        async with await self._request_with_reauth("GET", url) as resp:
            if resp.status != 200:
                raise MixergyConnectionError(
                    f"Settings fetch failed: {resp.status}"
                )
            # Settings endpoint returns text/plain content-type
            try:
                text = await _read_capped(resp, "Settings response")
                data = _require_object(
                    json.loads(text), "Settings response"
                )
            except (aiohttp.ClientError, ValueError) as err:
                raise MixergyConnectionError(
                    f"Settings response was not valid JSON: {err}"
                ) from err

        settings = TankSettings(
            target_temperature=_as_float(data.get("max_temp")),
            dsr_enabled=_as_bool(data.get("dsr_enabled")),
            frost_protection_enabled=_as_bool(
                data.get("frost_protection_enabled", False)
            ),
            distributed_computing_enabled=_as_bool(
                data.get("distributed_computing_enabled", False)
            ),
            cleansing_temperature=_as_float(data.get("cleansing_temperature")),
        )

        # PV settings may not exist on all tanks
        settings.divert_exported_enabled = _as_bool(
            data.get("divert_exported_enabled")
        )
        settings.pv_cut_in_threshold = _as_float(data.get("pv_cut_in_threshold"))
        settings.pv_charge_limit = _as_float(data.get("pv_charge_limit"))
        settings.pv_target_current = _as_float(data.get("pv_target_current"))
        settings.pv_over_temperature = _as_float(data.get("pv_over_temperature"))

        return settings

    async def fetch_schedule(self) -> TankSchedule:
        """Fetch tank schedule."""
        await self._discover_tank()

        url = self._require_url(self._schedule_url, "schedule")
        async with await self._request_with_reauth("GET", url) as resp:
            if resp.status != 200:
                raise MixergyConnectionError(
                    f"Schedule fetch failed: {resp.status}"
                )
            try:
                text = await _read_capped(resp, "Schedule response")
                data = _require_object(
                    json.loads(text), "Schedule response"
                )
            except (aiohttp.ClientError, ValueError) as err:
                raise MixergyConnectionError(
                    f"Schedule response was not valid JSON: {err}"
                ) from err

        schedule = TankSchedule(raw=data)

        # Normalise "heatpump" (API) → "heat_pump" (HA) so the select entity
        # and default_heat_source sensor always show the HA-canonical value.
        # Explicitly None-checked rather than relying on .get's default: an
        # explicit JSON null passes straight through .get and would fail the
        # whole poll — and on a first refresh, with no cached schedule to fall
        # back to, stop the integration loading at all. Same trap the
        # measurement parser guards against above.
        #
        # Deliberately narrower than `or`: a falsy-but-present value such as
        # [] or 0 is a genuine schema change, and should still surface rather
        # than being quietly read as "electric".
        raw_heat_source = data.get("defaultHeatSource")
        if raw_heat_source is None:
            raw_heat_source = "electric"
        schedule.default_heat_source = _api_to_ha_heat_source(raw_heat_source)

        # `holiday` should be a dict; tolerate a schema change (string/list)
        # without raising AttributeError out of the coordinator.
        holiday = data.get("holiday")
        if isinstance(holiday, dict):
            try:
                depart = holiday.get("departDate")
                ret = holiday.get("returnDate")
                if depart:
                    schedule.holiday_start = datetime.fromtimestamp(
                        depart / 1000, tz=UTC
                    )
                if ret:
                    schedule.holiday_end = datetime.fromtimestamp(
                        ret / 1000, tz=UTC
                    )
            except (TypeError, ValueError, OSError):
                pass

        # The tank's own programme, read-only. Parsed from `data` into new
        # fields; `schedule.raw` stays the untouched document that writes
        # round-trip, so keys this client does not understand survive.
        schedule.charge_programme = _parse_charge_programme(data.get("schedule"))
        schedule.heat_source_programme = _parse_heat_source_programme(
            data.get("heatSourceSchedule")
        )

        return schedule

    async def fetch_all(self) -> TankData:
        """Fetch all tank data in one call (used by coordinator).

        Tolerant of partial failure: a single failing endpoint (e.g.
        rate-limited schedule) used to fail the entire poll and blank
        every entity to `unavailable` for one cycle. Now, measurement
        is the primary signal (must succeed); settings + schedule fall
        back to the previous successfully-fetched values if their
        sub-fetch raises. Tank charge/temperature is what users care
        about most — settings/schedule change slowly and can ride a
        brief upstream hiccup without blanking the device card.
        """
        await self._discover_tank()

        results = await asyncio.gather(
            self.fetch_measurement(),
            self.fetch_settings(),
            self.fetch_schedule(),
            return_exceptions=True,
        )
        # Each result is `T | BaseException`. Narrow into separately-named
        # values rather than rebinding: rebinding hides which branch produced
        # the value, and leaves the declared type as `T | BaseException` all
        # the way into the TankData construction below.
        measurement_result, settings_result, schedule_result = results

        # Measurement is the primary signal — bubble up if it failed.
        if isinstance(measurement_result, BaseException):
            raise measurement_result
        measurement = measurement_result

        # Settings / schedule: fall back to previous values on failure.
        settings: TankSettings
        if isinstance(settings_result, BaseException):
            _LOGGER.warning(
                "Mixergy settings fetch failed (using cached): %s",
                settings_result,
            )
            if isinstance(settings_result, MixergyAuthError):
                # A cached value must never hide a revoked login: reauth
                # has to start.
                raise settings_result
            if self._last_settings is None:
                # No prior good fetch — let it propagate.
                raise settings_result
            settings = self._last_settings
        else:
            settings = settings_result
            self._last_settings = settings

        schedule: TankSchedule
        if isinstance(schedule_result, BaseException):
            _LOGGER.warning(
                "Mixergy schedule fetch failed (using cached): %s",
                schedule_result,
            )
            if isinstance(schedule_result, MixergyAuthError):
                raise schedule_result
            if self._last_schedule is None:
                raise schedule_result
            schedule = self._last_schedule
        else:
            schedule = schedule_result
            self._last_schedule = schedule

        return TankData(
            info=TankInfo(
                serial_number=self._serial_number,
                model_code=self._tank_info.model_code,
                firmware_version=self._tank_info.firmware_version,
                has_pv_diverter=self._tank_info.has_pv_diverter,
            ),
            measurement=measurement,
            settings=settings,
            schedule=schedule,
        )

    # ── Tank info ────────────────────────────────────────────────────

    @property
    def tank_info(self) -> TankInfo:
        """Get static tank info (available after first fetch)."""
        return self._tank_info

    # ── Commands (Write Operations) ──────────────────────────────────

    async def set_target_charge(self, charge: int) -> None:
        """Set the desired charge level (0-100)."""
        await self._discover_tank()
        charge = max(0, min(100, charge))

        url = self._require_url(self._control_url, "control")
        async with await self._request_with_reauth(
            "PUT",
            url,
            json={"charge": charge},
        ) as resp:
            if resp.status != 200:
                raise MixergyApiError(
                    f"Set target charge failed: {resp.status}"
                )

    async def set_target_temperature(self, temperature: int) -> None:
        """Set target temperature (45-70°C)."""
        await self._discover_tank()
        temperature = max(45, min(70, temperature))

        url = self._require_url(self._settings_url, "settings")
        async with await self._request_with_reauth(
            "PUT",
            url,
            json={"max_temp": temperature},
        ) as resp:
            if resp.status != 200:
                raise MixergyApiError(
                    f"Set target temperature failed: {resp.status}"
                )

    async def set_setting(self, key: str, value: Any) -> None:
        """Set a single tank setting by key."""
        await self._discover_tank()

        url = self._require_url(self._settings_url, "settings")
        async with await self._request_with_reauth(
            "PUT",
            url,
            json={key: value},
        ) as resp:
            if resp.status != 200:
                raise MixergyApiError(
                    f"Set setting '{key}' failed: {resp.status}"
                )

    async def set_dsr_enabled(self, enabled: bool) -> None:
        """Enable/disable DSR (grid assistance)."""
        await self.set_setting("dsr_enabled", enabled)

    async def set_frost_protection_enabled(self, enabled: bool) -> None:
        """Enable/disable frost protection."""
        await self.set_setting("frost_protection_enabled", enabled)

    async def set_distributed_computing_enabled(self, enabled: bool) -> None:
        """Enable/disable distributed computing (medical research)."""
        await self.set_setting("distributed_computing_enabled", enabled)

    async def set_cleansing_temperature(self, value: int) -> None:
        """Set cleansing temperature (51-55°C)."""
        value = max(51, min(55, value))
        await self.set_setting("cleansing_temperature", value)

    async def set_divert_exported_enabled(self, enabled: bool) -> None:
        """Enable/disable PV export divert."""
        await self.set_setting("divert_exported_enabled", enabled)

    async def set_pv_cut_in_threshold(self, value: int) -> None:
        """Set PV cut-in threshold (0-500W)."""
        value = max(0, min(500, value))
        await self.set_setting("pv_cut_in_threshold", value)

    async def set_pv_charge_limit(self, value: int) -> None:
        """Set PV charge limit (0-100%)."""
        value = max(0, min(100, value))
        await self.set_setting("pv_charge_limit", value)

    async def set_pv_target_current(self, value: float) -> None:
        """Set PV target current (-1 to 0)."""
        value = max(-1.0, min(0.0, value))
        await self.set_setting("pv_target_current", value)

    async def set_pv_over_temperature(self, value: int) -> None:
        """Set PV over-temperature limit (45-60°C)."""
        value = max(45, min(60, value))
        await self.set_setting("pv_over_temperature", value)

    async def _mutate_schedule(
        self,
        mutate: Callable[[dict[str, Any]], None],
        action: str,
    ) -> None:
        """Apply one locked read-modify-write mutation to the schedule.

        Every schedule writer goes through this method so a newly-added write
        cannot accidentally omit the lock and reintroduce lost updates. The
        shallow copy keeps a rejected PUT from modifying the cached schedule;
        current mutations only add, replace, or remove top-level keys.
        """
        await self._discover_tank()

        async with self._schedule_write_lock:
            schedule_data = await self.fetch_schedule()
            raw = schedule_data.raw.copy()
            mutate(raw)

            url = self._require_url(self._schedule_url, "schedule")
            async with await self._request_with_reauth(
                "PUT",
                url,
                json=raw,
            ) as resp:
                if resp.status != 200:
                    raise MixergyApiError(f"{action} failed: {resp.status}")

    async def set_holiday_dates(
        self, start: datetime | None, end: datetime | None
    ) -> None:
        """Set holiday mode dates.

        Naive datetimes (no tzinfo) are interpreted as UTC (matching
        fetch_schedule's tz=UTC read). Aware datetimes are converted
        explicitly. Both write and read now agree on timezone.

        Either end may be None: it is then taken from the schedule document
        fetched inside the write lock (so a concurrent write is never
        overwritten with stale data), defaulting to a week after the start
        or to now when the document has no holiday window yet.

        Serialised on _schedule_write_lock — see __init__.
        """
        if start is None and end is None:
            raise MixergyApiError("A holiday start or end date is required")

        def _to_utc_epoch_ms(d: datetime) -> int:
            if d.tzinfo is None:
                d = d.replace(tzinfo=UTC)
            return int(d.astimezone(UTC).timestamp() * 1000)

        start_ms = None if start is None else _to_utc_epoch_ms(start)
        end_ms = None if end is None else _to_utc_epoch_ms(end)
        if start_ms is not None and end_ms is not None and start_ms >= end_ms:
            raise MixergyApiError(
                "Holiday start date must be before the end date"
            )

        def mutate(raw: dict[str, Any]) -> None:
            holiday = raw.get("holiday")
            current = holiday if isinstance(holiday, dict) else {}
            new_start, new_end = start_ms, end_ms
            if new_start is None:
                depart = current.get("departDate")
                new_start = (
                    depart
                    if isinstance(depart, int) and not isinstance(depart, bool)
                    else int(time.time() * 1000)
                )
            if new_end is None:
                ret = current.get("returnDate")
                new_end = (
                    ret
                    if isinstance(ret, int) and not isinstance(ret, bool)
                    else new_start + _DEFAULT_HOLIDAY_SPAN_MS
                )
            if new_start >= new_end:
                raise MixergyApiError(
                    "Holiday start date must be before the end date"
                )
            raw["holiday"] = {
                "departDate": new_start,
                "returnDate": new_end,
            }

        await self._mutate_schedule(mutate, "Set holiday dates")

    async def clear_holiday_dates(self) -> None:
        """Clear holiday mode. Serialised on _schedule_write_lock."""
        def mutate(raw: dict[str, Any]) -> None:
            raw.pop("holiday", None)

        await self._mutate_schedule(mutate, "Clear holiday dates")

    async def set_default_heat_source(self, heat_source: str) -> None:
        """Set the default heat source (electric / indirect / heat_pump).

        Accepts HA-canonical values ("heat_pump") and normalises to the API
        format ("heatpump") before sending. Serialised on _schedule_write_lock.
        """
        api_heat_source = _ha_to_api_heat_source(heat_source)

        def mutate(raw: dict[str, Any]) -> None:
            raw["defaultHeatSource"] = api_heat_source

        await self._mutate_schedule(mutate, "Set default heat source")

    async def async_list_tanks(self) -> list[dict[str, str]]:
        """Return all tanks on the account: ``[{"serial", "firmware"}, ...]``.

        Used by the config flow to offer a picker instead of manual serial
        entry. Authenticated HATEOAS walk; does not require a serial.
        """
        await self._ensure_authenticated()
        try:
            async with await self._request_with_reauth("GET", API_ROOT) as resp:
                if resp.status != 200:
                    raise MixergyConnectionError(
                        f"Root endpoint returned {resp.status}"
                    )
                root = _require_object(
                        await _read_capped_json(resp, "Root response"),
                        "Root response",
                    )
            root_links = _require_object(root.get("_links"), "Root links")
            tanks_url = _require_link(root_links, "tanks")
            async with await self._request_with_reauth("GET", tanks_url) as resp:
                if resp.status != 200:
                    raise MixergyConnectionError(
                        f"Tanks endpoint returned {resp.status}"
                    )
                data = _require_object(
                        await _read_capped_json(resp, "Tanks response"),
                        "Tanks response",
                    )
            embedded = _require_object(data.get("_embedded"), "Tanks embedded data")
            tanks = _require_array(embedded.get("tankList"), "Tank list")
        except (
            TimeoutError,
            aiohttp.ClientError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
        ) as err:
            raise MixergyConnectionError(
                f"Failed to list tanks: {err}"
            ) from err

        result: list[dict[str, str]] = []
        for raw_tank in tanks:
            tank = _require_object(raw_tank, "Tank list entry")
            serial = tank.get("serialNumber")
            if not isinstance(serial, str) or not serial.strip():
                continue
            firmware = tank.get("firmwareVersion", "")
            if not isinstance(firmware, str):
                firmware = ""
            result.append(
                {
                    "serial": serial.strip().upper(),
                    "firmware": firmware,
                }
            )
        return result

    # ── Connection Testing ───────────────────────────────────────────

    async def test_credentials(self) -> bool:
        """Test that the credentials are valid. Returns True or raises."""
        self.invalidate_token()
        self._login_url = None  # Force re-discovery
        await self.authenticate()
        return True

    async def test_connection(self) -> bool:
        """Test that the serial number is valid. Returns True or raises."""
        self._measurement_url = None  # Force re-discovery
        await self._discover_tank()
        return True
