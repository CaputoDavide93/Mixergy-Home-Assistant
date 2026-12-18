"""Tests for the Mixergy API client."""

from __future__ import annotations

import json
import time
from datetime import UTC
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.mixergy_tank.api import (
    API_ROOT,
    MAX_RESPONSE_BYTES,
    HeatSource,
    MixergyApiClient,
    MixergyApiError,
    MixergyAuthError,
    MixergyConnectionError,
    MixergyTankNotFoundError,
    TankData,
    TankMeasurement,
    TankSchedule,
    TankSettings,
    _read_capped,
    _read_capped_json,
)

from .conftest import (
    MOCK_LOGIN_RESPONSE,
    MOCK_PASSWORD,
    MOCK_SERIAL,
    MOCK_TOKEN,
    MOCK_USERNAME,
    attach_body,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_resp(status: int = 200, json_data=None, text_data: str | None = None):
    """Build a context-manager-compatible mock response."""
    resp = AsyncMock()
    resp.status = status
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    resp.release = MagicMock()  # aiohttp release() is synchronous
    if json_data is not None:
        resp.json = AsyncMock(return_value=json_data)
    if text_data is not None:
        resp.text = AsyncMock(return_value=text_data)

    # Bodies are read through the capped reader, never resp.json()/resp.text().
    if text_data is not None:
        body = text_data.encode()
    elif json_data is not None:
        body = json.dumps(json_data).encode()
    else:
        body = b""
    attach_body(resp, body)
    return resp


def _make_login_post():
    """Return an async post side_effect that always returns a 201 login response."""
    def post_side_effect(url, **kwargs):
        return _make_resp(201, MOCK_LOGIN_RESPONSE)
    return post_side_effect


# ── Authentication ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_authenticate_success(api_client: MixergyApiClient) -> None:
    """Token is stored after successful authentication."""
    result = await api_client.authenticate()
    assert result is True
    assert api_client._token == MOCK_TOKEN


@pytest.mark.asyncio
async def test_authenticate_invalid_credentials(
    mock_aiohttp_session: MagicMock,
) -> None:
    """MixergyAuthError is raised on 401 response."""
    def post_401(url, **kwargs):
        return _make_resp(401)

    mock_aiohttp_session.post = MagicMock(side_effect=post_401)

    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password="wrong",
        serial_number=MOCK_SERIAL,
    )
    with pytest.raises(MixergyAuthError):
        await client.authenticate()


@pytest.mark.asyncio
async def test_authenticate_rejects_non_object_json(
    mock_aiohttp_session: MagicMock,
) -> None:
    """A successful HTTP status with an array body stays in auth taxonomy."""
    mock_aiohttp_session.post = MagicMock(return_value=_make_resp(201, []))
    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    client._login_url = "https://www.mixergy.io/api/v2/account/login"

    with pytest.raises(MixergyAuthError, match="not a JSON object"):
        await client.authenticate()


@pytest.mark.asyncio
async def test_token_not_refreshed_when_valid(
    api_client: MixergyApiClient, mock_aiohttp_session: MagicMock
) -> None:
    """A valid token is reused without a new login request."""
    await api_client.authenticate()
    initial_call_count = mock_aiohttp_session.post.call_count

    # Second call should not trigger a new POST /login
    await api_client.authenticate()
    assert mock_aiohttp_session.post.call_count == initial_call_count


@pytest.mark.asyncio
async def test_invalidate_token_forces_reauth(
    api_client: MixergyApiClient, mock_aiohttp_session: MagicMock
) -> None:
    """After invalidation, the next authenticate() POSTs to /login again."""
    await api_client.authenticate()
    initial_call_count = mock_aiohttp_session.post.call_count

    api_client.invalidate_token()
    await api_client.authenticate()
    assert mock_aiohttp_session.post.call_count == initial_call_count + 1


# ── Data Fetching ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fetch_measurement_returns_correct_values(
    api_client: MixergyApiClient,
) -> None:
    """fetch_measurement parses top/bottom temperature and charge correctly."""
    measurement = await api_client.fetch_measurement()

    assert isinstance(measurement, TankMeasurement)
    assert measurement.hot_water_temperature == 65.5
    assert measurement.coldest_water_temperature == 20.3
    assert measurement.charge == 80.0


@pytest.mark.asyncio
async def test_fetch_measurement_rejects_non_object_json(
    mock_aiohttp_session: MagicMock,
) -> None:
    """Malformed successful measurements raise a typed connection error."""
    mock_aiohttp_session.request = AsyncMock(return_value=_make_resp(200, []))
    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    client._measurement_url = (
        f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/measurement"
    )
    client._token = MOCK_TOKEN
    client._token_expiry = time.time() + 3600

    with pytest.raises(MixergyConnectionError, match="not a JSON object"):
        await client.fetch_measurement()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "url_attr", "url_suffix"),
    (
        ("fetch_settings", "_settings_url", "settings"),
        ("fetch_schedule", "_schedule_url", "schedule"),
    ),
)
async def test_text_endpoints_reject_non_object_json(
    mock_aiohttp_session: MagicMock,
    method_name: str,
    url_attr: str,
    url_suffix: str,
) -> None:
    """Settings and schedule arrays cannot escape as AttributeError."""
    mock_aiohttp_session.request = AsyncMock(
        return_value=_make_resp(200, None, "[]")
    )
    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    setattr(
        client,
        url_attr,
        f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/{url_suffix}",
    )
    client._measurement_url = "discovery-complete"
    client._token = MOCK_TOKEN
    client._token_expiry = time.time() + 3600

    with pytest.raises(MixergyConnectionError, match="not a JSON object"):
        await getattr(client, method_name)()


@pytest.mark.asyncio
async def test_fetch_measurement_heat_source_electric_on(
    mock_aiohttp_session: MagicMock,
) -> None:
    """Electric heat source and immersion=on sets is_heating correctly."""
    from .conftest import (
        MOCK_ACCOUNT_RESPONSE,
        MOCK_ROOT_RESPONSE,
        MOCK_TANK_DETAIL_RESPONSE,
        MOCK_TANKS_RESPONSE,
    )

    payload = {
        "topTemperature": 50.0,
        "bottomTemperature": 15.0,
        "charge": 40.0,
        "state": json.dumps({
            "current": {
                "target": 100,
                "source": "Schedule",
                "heat_source": "electric",
                "immersion": "on",
            }
        }),
    }

    # session.get is used as ``async with session.get(url) as resp`` (no await),
    # so the side_effect must be a sync function returning the response directly.
    def get_side_effect(url, **kwargs):
        if url.endswith("/api/v2"):
            return _make_resp(200, MOCK_ROOT_RESPONSE)
        if url.endswith("/account"):
            return _make_resp(200, MOCK_ACCOUNT_RESPONSE)
        if url.endswith("/tanks"):
            return _make_resp(200, MOCK_TANKS_RESPONSE)
        if url.endswith(MOCK_SERIAL):
            return _make_resp(200, MOCK_TANK_DETAIL_RESPONSE)
        if "measurement" in url:
            return _make_resp(200, payload)
        return _make_resp(404)

    # session.request is used as ``resp = await session.request(...)`` so it
    # must be an AsyncMock whose side_effect is an async function.
    async def request_side_effect(method, url, **kwargs):
        if method.upper() == "GET":
            return get_side_effect(url, **kwargs)
        return _make_resp(200)

    mock_aiohttp_session.get = MagicMock(side_effect=get_side_effect)
    mock_aiohttp_session.post = MagicMock(side_effect=_make_login_post())
    mock_aiohttp_session.request = AsyncMock(side_effect=request_side_effect)

    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    measurement = await client.fetch_measurement()

    assert measurement.electric_heat_source is True
    assert measurement.is_heating is True
    assert measurement.active_heat_source == HeatSource.ELECTRIC


@pytest.mark.asyncio
async def test_fetch_settings_returns_correct_values(
    api_client: MixergyApiClient,
) -> None:
    """fetch_settings parses max_temp and boolean flags correctly."""
    settings = await api_client.fetch_settings()

    assert isinstance(settings, TankSettings)
    assert settings.target_temperature == 60.0
    assert settings.frost_protection_enabled is True
    assert settings.dsr_enabled is False


@pytest.mark.asyncio
async def test_fetch_all_returns_tank_data(
    api_client: MixergyApiClient,
) -> None:
    """fetch_all bundles all three sub-fetches into a TankData."""
    data = await api_client.fetch_all()

    assert isinstance(data, TankData)
    assert data.info.serial_number == MOCK_SERIAL
    assert data.info.model_code == "MIXERGY-180"
    assert data.measurement.charge == 80.0
    assert data.settings.target_temperature == 60.0
    assert data.schedule.default_heat_source == "electric"


@pytest.mark.asyncio
async def test_tank_not_found_raises_error(
    mock_aiohttp_session: MagicMock,
) -> None:
    """MixergyTankNotFoundError is raised when serial number does not match."""
    from .conftest import MOCK_ACCOUNT_RESPONSE, MOCK_ROOT_RESPONSE

    wrong_tanks = {
        "_embedded": {
            "tankList": [
                {
                    "serialNumber": "OTHERSERIAL",
                    "firmwareVersion": "1.0.0",
                    "_links": {"self": {"href": "https://www.mixergy.io/api/v2/tank/OTHERSERIAL"}},
                }
            ]
        }
    }

    def get_side_effect(url, **kwargs):
        if url.endswith("/api/v2"):
            return _make_resp(200, MOCK_ROOT_RESPONSE)
        if url.endswith("/account"):
            return _make_resp(200, MOCK_ACCOUNT_RESPONSE)
        if url.endswith("/tanks"):
            return _make_resp(200, wrong_tanks)
        return _make_resp(404)

    mock_aiohttp_session.get = MagicMock(side_effect=get_side_effect)
    mock_aiohttp_session.post = MagicMock(side_effect=_make_login_post())

    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number="NOTFOUND",
    )
    with pytest.raises(MixergyTankNotFoundError):
        await client._discover_tank()


# ── Write Operations ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_set_target_charge_clamps_value(
    api_client: MixergyApiClient, mock_aiohttp_session: MagicMock
) -> None:
    """set_target_charge clamps values to 0–100 before sending."""
    # Ensure the client is initialised (discovers tank URLs)
    await api_client.fetch_all()

    put_calls: list = []

    async def request_side_effect(method, url, **kwargs):
        if method.upper() == "PUT":
            put_calls.append(kwargs.get("json", {}))
        return _make_resp(200)

    mock_aiohttp_session.request = AsyncMock(side_effect=request_side_effect)

    await api_client.set_target_charge(150)  # Should be clamped to 100
    assert any(c.get("charge") == 100 for c in put_calls)


@pytest.mark.asyncio
async def test_set_target_temperature_clamps_value(
    api_client: MixergyApiClient, mock_aiohttp_session: MagicMock
) -> None:
    """set_target_temperature clamps values to 45–70 before sending."""
    await api_client.fetch_all()

    put_calls: list = []

    async def request_side_effect(method, url, **kwargs):
        if method.upper() == "PUT":
            put_calls.append(kwargs.get("json", {}))
        return _make_resp(200)

    mock_aiohttp_session.request = AsyncMock(side_effect=request_side_effect)

    await api_client.set_target_temperature(100)  # Should be clamped to 70
    assert any(c.get("max_temp") == 70 for c in put_calls)


# ── Heat source normalisation ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fetch_schedule_normalises_heatpump_to_heat_pump(
    mock_aiohttp_session: MagicMock,
) -> None:
    """fetch_schedule normalises API "heatpump" → HA "heat_pump"."""
    from .conftest import (
        MOCK_ACCOUNT_RESPONSE,
        MOCK_MEASUREMENT_RESPONSE,
        MOCK_ROOT_RESPONSE,
        MOCK_SERIAL,
        MOCK_TANK_DETAIL_RESPONSE,
        MOCK_TANKS_RESPONSE,
    )

    schedule_with_heatpump = '{"defaultHeatSource": "heatpump"}'

    def get_side_effect(url, **kwargs):
        if url.endswith("/api/v2"):
            return _make_resp(200, MOCK_ROOT_RESPONSE)
        if url.endswith("/account"):
            return _make_resp(200, MOCK_ACCOUNT_RESPONSE)
        if url.endswith("/tanks"):
            return _make_resp(200, MOCK_TANKS_RESPONSE)
        if url.endswith(MOCK_SERIAL):
            return _make_resp(200, MOCK_TANK_DETAIL_RESPONSE)
        if "measurement" in url:
            return _make_resp(200, MOCK_MEASUREMENT_RESPONSE)
        # For any other URL (settings, schedule), return appropriate defaults
        return _make_resp(200, None, "{}")

    async def request_side_effect(method, url, **kwargs):
        if method.upper() == "GET":
            if "schedule" in url:
                return _make_resp(200, None, schedule_with_heatpump)
            return get_side_effect(url, **kwargs)
        return _make_resp(200)

    mock_aiohttp_session.get = MagicMock(side_effect=get_side_effect)
    mock_aiohttp_session.post = MagicMock(side_effect=_make_login_post())
    mock_aiohttp_session.request = AsyncMock(side_effect=request_side_effect)

    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    schedule = await client.fetch_schedule()

    assert schedule.default_heat_source == "heat_pump"


@pytest.mark.asyncio
async def test_schedule_rejects_non_string_heat_source(
    mock_aiohttp_session: MagicMock,
) -> None:
    """Wrong-shaped schedule modes stay inside the connection taxonomy."""
    mock_aiohttp_session.request = AsyncMock(
        return_value=_make_resp(200, None, '{"defaultHeatSource": []}')
    )
    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    client._measurement_url = "discovery-complete"
    client._schedule_url = (
        f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/schedule"
    )
    client._token = MOCK_TOKEN
    client._token_expiry = time.time() + 3600

    with pytest.raises(MixergyConnectionError, match="not a string"):
        await client.fetch_schedule()


@pytest.mark.asyncio
async def test_settings_parse_string_booleans(
    mock_aiohttp_session: MagicMock,
) -> None:
    """String false/zero values must not turn switches on by truthiness."""
    body = json.dumps(
        {
            "dsr_enabled": "false",
            "frost_protection_enabled": "0",
            "distributed_computing_enabled": "true",
            "divert_exported_enabled": "1",
        }
    )
    mock_aiohttp_session.request = AsyncMock(
        return_value=_make_resp(200, None, body)
    )
    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    client._measurement_url = "discovery-complete"
    client._settings_url = (
        f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/settings"
    )
    client._token = MOCK_TOKEN
    client._token_expiry = time.time() + 3600

    settings = await client.fetch_settings()

    assert settings.dsr_enabled is False
    assert settings.frost_protection_enabled is False
    assert settings.distributed_computing_enabled is True
    assert settings.divert_exported_enabled is True


@pytest.mark.asyncio
async def test_set_default_heat_source_sends_heatpump_to_api(
    api_client: MixergyApiClient, mock_aiohttp_session: MagicMock
) -> None:
    """set_default_heat_source normalises "heat_pump" → "heatpump" in the PUT body."""
    await api_client.fetch_all()

    put_bodies: list = []

    async def request_side_effect(method, url, **kwargs):
        if method.upper() == "GET" and "schedule" in url:
            return _make_resp(200, None, '{"defaultHeatSource": "electric"}')
        if method.upper() == "PUT":
            put_bodies.append(kwargs.get("json", {}))
        return _make_resp(200)

    mock_aiohttp_session.request = AsyncMock(side_effect=request_side_effect)
    await api_client.set_default_heat_source("heat_pump")

    # Find the PUT that updated defaultHeatSource
    heat_source_calls = [b for b in put_bodies if "defaultHeatSource" in b]
    assert heat_source_calls, "No PUT call contained 'defaultHeatSource'"
    assert heat_source_calls[-1]["defaultHeatSource"] == "heatpump"


@pytest.mark.asyncio
async def test_set_default_heat_source_rejects_invalid_value_before_io(
    api_client: MixergyApiClient,
    mock_aiohttp_session: MagicMock,
) -> None:
    """Invalid non-UI values must fail closed without touching the API."""
    with pytest.raises(MixergyApiError, match="Unsupported heat source"):
        await api_client.set_default_heat_source("solar")

    mock_aiohttp_session.get.assert_not_called()
    mock_aiohttp_session.post.assert_not_called()
    mock_aiohttp_session.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_holiday_dates_rejects_inverted_window_before_io(
    api_client: MixergyApiClient,
    mock_aiohttp_session: MagicMock,
) -> None:
    """Every holiday caller shares the start-before-end invariant."""
    from datetime import datetime

    start = datetime(2026, 8, 10, tzinfo=UTC)
    end = datetime(2020, 1, 1, tzinfo=UTC)

    with pytest.raises(MixergyApiError, match="start date must be before"):
        await api_client.set_holiday_dates(start, end)

    mock_aiohttp_session.get.assert_not_called()
    mock_aiohttp_session.post.assert_not_called()
    mock_aiohttp_session.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_holiday_dates_interprets_naive_values_as_utc(
    api_client: MixergyApiClient,
    mock_aiohttp_session: MagicMock,
) -> None:
    """Direct client callers get deterministic UTC semantics for naive dates."""
    from datetime import datetime

    start = datetime(2026, 8, 10, 9, 0)
    end = datetime(2026, 8, 17, 9, 0)
    api_client._measurement_url = "discovery-complete"
    api_client._schedule_url = (
        f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/schedule"
    )
    api_client._token = MOCK_TOKEN
    api_client._token_expiry = time.time() + 3600
    api_client.fetch_schedule = AsyncMock(return_value=TankSchedule(raw={}))
    mock_aiohttp_session.request = AsyncMock(return_value=_make_resp(200))

    await api_client.set_holiday_dates(start, end)

    payload = mock_aiohttp_session.request.await_args.kwargs["json"]["holiday"]
    assert payload["departDate"] == int(
        start.replace(tzinfo=UTC).timestamp() * 1000
    )
    assert payload["returnDate"] == int(
        end.replace(tzinfo=UTC).timestamp() * 1000
    )


# ── HATEOAS link validation ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_missing_hateoas_link_raises_connection_error(
    mock_aiohttp_session: MagicMock,
) -> None:
    """Missing HATEOAS link in tank detail raises MixergyConnectionError."""
    from .conftest import (
        MOCK_ACCOUNT_RESPONSE,
        MOCK_ROOT_RESPONSE,
        MOCK_SERIAL,
        MOCK_TANKS_RESPONSE,
    )

    # Detail response without the 'latest_measurement' link
    broken_detail = {
        "tankModelCode": "MIXERGY-180",
        "configuration": '{}',
        "_links": {
            "control": {"href": f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/control"},
            "settings": {"href": f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/settings"},
            "schedule": {"href": f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/schedule"},
            # 'latest_measurement' intentionally absent
        },
    }

    def get_side_effect(url, **kwargs):
        if url.endswith("/api/v2"):
            return _make_resp(200, MOCK_ROOT_RESPONSE)
        if url.endswith("/account"):
            return _make_resp(200, MOCK_ACCOUNT_RESPONSE)
        if url.endswith("/tanks"):
            return _make_resp(200, MOCK_TANKS_RESPONSE)
        if url.endswith(MOCK_SERIAL):
            return _make_resp(200, broken_detail)
        return _make_resp(404)

    mock_aiohttp_session.get = MagicMock(side_effect=get_side_effect)
    mock_aiohttp_session.post = MagicMock(side_effect=_make_login_post())

    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    with pytest.raises(MixergyConnectionError, match="Missing required API link"):
        await client._discover_tank()


@pytest.mark.asyncio
async def test_late_discovery_failure_does_not_publish_partial_cache(
    mock_aiohttp_session: MagicMock,
) -> None:
    """A missing late link must leave the discovery fast-path unarmed."""
    from .conftest import (
        MOCK_ACCOUNT_RESPONSE,
        MOCK_ROOT_RESPONSE,
        MOCK_SERIAL,
        MOCK_TANKS_RESPONSE,
    )

    broken_detail = {
        "tankModelCode": "MIXERGY-180",
        "configuration": "{}",
        "_links": {
            "latest_measurement": {
                "href": f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/measurement"
            },
            "control": {
                "href": f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/control"
            },
            "settings": {
                "href": f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/settings"
            },
        },
    }

    def get_side_effect(url, **kwargs):
        if url.endswith("/api/v2"):
            return _make_resp(200, MOCK_ROOT_RESPONSE)
        if url.endswith("/account"):
            return _make_resp(200, MOCK_ACCOUNT_RESPONSE)
        if url.endswith("/tanks"):
            return _make_resp(200, MOCK_TANKS_RESPONSE)
        if url.endswith(MOCK_SERIAL):
            return _make_resp(200, broken_detail)
        return _make_resp(404)

    mock_aiohttp_session.get = MagicMock(side_effect=get_side_effect)
    mock_aiohttp_session.post = MagicMock(side_effect=_make_login_post())
    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )

    with pytest.raises(MixergyConnectionError, match="schedule"):
        await client._discover_tank()

    assert client._measurement_url is None
    assert client._control_url is None
    assert client._settings_url is None
    assert client._schedule_url is None


# ── Timeout ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_request_passes_timeout(
    api_client: MixergyApiClient, mock_aiohttp_session: MagicMock
) -> None:
    """Every authenticated request passes REQUEST_TIMEOUT to the session."""
    from custom_components.mixergy_tank.api import REQUEST_TIMEOUT

    # Trigger a request
    await api_client.fetch_all()

    # Check that the 'request' calls all included a timeout kwarg
    for call in mock_aiohttp_session.request.call_args_list:
        _, kwargs = call
        assert "timeout" in kwargs, "request() called without timeout"
        assert kwargs["timeout"] is REQUEST_TIMEOUT


# ── Concurrency: auth lock + discover lock ────────────────────────────────────


@pytest.mark.asyncio
async def test_concurrent_authenticate_calls_share_one_login(
    mock_aiohttp_session,
):
    """Two concurrent ``authenticate()`` calls must share one login POST.

    Without the asyncio.Lock guard, two coroutines that both find an
    expired token would each fire a /login POST. This regression test
    races two coroutines and asserts only ONE login POST hit the wire.
    """
    import asyncio

    from .conftest import MOCK_ACCOUNT_RESPONSE, MOCK_ROOT_RESPONSE

    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )

    login_calls = 0

    def post_side_effect(url, **kwargs):
        nonlocal login_calls
        if "login" in url:
            login_calls += 1
        return _make_resp(status=201, json_data=MOCK_LOGIN_RESPONSE)

    mock_aiohttp_session.get.side_effect = lambda url, **kw: _make_resp(
        status=200,
        json_data=MOCK_ROOT_RESPONSE if url.endswith("/api/v2") else MOCK_ACCOUNT_RESPONSE,
    )
    mock_aiohttp_session.post.side_effect = post_side_effect

    # Fire two authenticate() coroutines as a race.
    await asyncio.gather(client.authenticate(), client.authenticate())
    assert login_calls == 1, f"expected 1 login POST under lock, got {login_calls}"


@pytest.mark.asyncio
async def test_concurrent_discover_tank_walks_hateoas_once(
    mock_aiohttp_session,
):
    """Two concurrent first-refresh callers must not each walk the HATEOAS
    chain. With ``_discover_lock``, the second coroutine awaits the lock
    and then short-circuits on the now-set ``_measurement_url``.
    """
    import asyncio

    from .conftest import (
        MOCK_ROOT_RESPONSE,
        MOCK_TANK_DETAIL_RESPONSE,
        MOCK_TANKS_RESPONSE,
    )

    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    # Pre-authenticate so _discover_tank doesn't trip the auth path.
    client._token = MOCK_TOKEN
    client._token_expiry = 9999999999.0

    tanks_list_hits = 0

    def get_side_effect(url, **kwargs):
        nonlocal tanks_list_hits
        if url.endswith("/tanks"):
            tanks_list_hits += 1
            return _make_resp(status=200, json_data=MOCK_TANKS_RESPONSE)
        if url.endswith("/api/v2"):
            return _make_resp(status=200, json_data=MOCK_ROOT_RESPONSE)
        if url == f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}":
            return _make_resp(status=200, json_data=MOCK_TANK_DETAIL_RESPONSE)
        return _make_resp(status=200, json_data={})

    mock_aiohttp_session.get.side_effect = get_side_effect

    # Race two _discover_tank() calls.
    await asyncio.gather(client._discover_tank(), client._discover_tank())
    # Even though two callers raced, the lock + double-checked guard means
    # the tanks-list endpoint should be hit exactly once.
    assert tanks_list_hits == 1, (
        f"expected 1 tanks-list fetch under lock, got {tanks_list_hits}"
    )


# ── Energy integration cap (post-outage spike protection) ─────────────────────


def test_energy_elapsed_hours_capped_post_outage():
    """A multi-hour gap between coordinator updates must NOT credit a
    fictitious spike. The integration window is capped at
    2 × update_interval per tick.
    """
    import datetime as dt

    from custom_components.mixergy_tank.sensor import MixergyEnergySensor

    # Fabricate a coordinator with a 30s update interval and 1 kW reading.
    coordinator = MagicMock()
    coordinator.update_interval = dt.timedelta(seconds=30)
    coordinator.data = MagicMock()

    sensor = MixergyEnergySensor.__new__(MixergyEnergySensor)
    sensor.coordinator = coordinator
    sensor._accumulated_kwh = 0.0
    sensor._power_w_fn = lambda _data: 1000.0  # constant 1 kW
    sensor._last_update = 0.0  # wall-clock 0 (epoch)
    sensor.async_write_ha_state = MagicMock()

    # Simulate an hour-long outage: time.time() jumps 3600 s.
    # Sensor migrated from time.monotonic() to time.time() so kWh
    # accumulation survives HA restarts (monotonic resets at process
    # start and silently dropped any energy from before the restart).
    import time
    real_time = time.time

    def fake_time():
        return 3600.0  # +1h since last_update

    time.time = fake_time
    try:
        sensor._handle_coordinator_update()
    finally:
        time.time = real_time

    # Cap = 2 × 30s = 60s = 1/60 h. At 1 kW that's 1/60 kWh ≈ 0.01667.
    # Without the cap we'd have credited 1.0 kWh as a fictitious spike.
    assert sensor._accumulated_kwh < 0.02, (
        f"energy not capped: got {sensor._accumulated_kwh:.4f} kWh"
    )
    assert sensor._accumulated_kwh > 0.0, "cap dropped energy entirely"


def test_energy_negative_elapsed_clamps_to_zero():
    """Clock skew or NTP correction can produce negative elapsed time —
    that must NOT subtract energy (TOTAL_INCREASING treats decreases as
    counter resets and the Energy dashboard loses history).
    """
    import datetime as dt
    import time

    from custom_components.mixergy_tank.sensor import MixergyEnergySensor

    coordinator = MagicMock()
    coordinator.update_interval = dt.timedelta(seconds=30)
    coordinator.data = MagicMock()

    sensor = MixergyEnergySensor.__new__(MixergyEnergySensor)
    sensor.coordinator = coordinator
    sensor._accumulated_kwh = 5.0  # 5 kWh accumulated before the skew
    sensor._power_w_fn = lambda _data: 1000.0
    sensor._last_update = 10_000.0  # FUTURE relative to the fake time below
    sensor.async_write_ha_state = MagicMock()

    real_time = time.time
    time.time = lambda: 9_000.0  # NTP rolled wall-clock backwards by 1000 s
    try:
        sensor._handle_coordinator_update()
    finally:
        time.time = real_time

    # Accumulated kWh must not decrease.
    assert sensor._accumulated_kwh == 5.0, (
        f"clock skew subtracted energy: {sensor._accumulated_kwh} kWh"
    )


@pytest.mark.asyncio
async def test_energy_restore_writes_state_immediately():
    """async_added_to_hass MUST call async_write_ha_state after restoring,
    so the Energy dashboard never sees a transient 0/unknown after restart.
    TOTAL_INCREASING treats any transient 0 as a counter reset, permanently
    losing all accumulated kWh stats.
    """
    from unittest.mock import AsyncMock, MagicMock, patch

    from homeassistant.components.sensor import RestoreSensor

    from custom_components.mixergy_tank.sensor import MixergyEnergySensor

    coordinator = MagicMock()
    coordinator.data = MagicMock()

    sensor = MixergyEnergySensor(
        coordinator,
        key="electric_energy",
        translation_key="electric_energy",
        power_w_fn=lambda _data: 0.0,
    )
    sensor.hass = MagicMock()
    sensor.async_write_ha_state = MagicMock()

    # Stub RestoreSensor explicitly. MRO-relative patching would silently
    # patch the class under test when a shared accumulator base is introduced.
    last_state = MagicMock()
    last_state.native_value = "42.5"
    sensor.async_get_last_sensor_data = AsyncMock(return_value=last_state)

    # Skip the real RestoreSensor hook — it requires a full HA core fixture.
    with patch.object(RestoreSensor, "async_added_to_hass", AsyncMock()):
        await sensor.async_added_to_hass()

    assert sensor._accumulated_kwh == 42.5, "restored kWh not loaded"
    sensor.async_write_ha_state.assert_called_once_with()


# ── Sprint 4: hardening regressions ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_persistent_401_raises_auth_error(
    mock_aiohttp_session: MagicMock,
) -> None:
    """A 401 that survives the re-auth retry must raise MixergyAuthError.

    Previously a second 401 fell through to the caller's status check and
    became a retryable MixergyConnectionError, so HA never opened reauth for
    a genuinely revoked credential.
    """
    from .conftest import MOCK_TANK_DETAIL_RESPONSE  # noqa: F401

    # request() always returns 401 (token rejected even after fresh login).
    async def always_401(method, url, **kwargs):
        return _make_resp(401)

    mock_aiohttp_session.request = AsyncMock(side_effect=always_401)
    mock_aiohttp_session.post = MagicMock(side_effect=_make_login_post())

    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    # Pre-load discovered URL so we exercise _request_with_reauth directly.
    client._measurement_url = f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/measurement"
    client._token = MOCK_TOKEN
    client._token_expiry = 9999999999.0

    with pytest.raises(MixergyAuthError):
        await client._request_with_reauth("GET", client._measurement_url)


@pytest.mark.asyncio
async def test_non_https_hateoas_link_rejected(
    mock_aiohttp_session: MagicMock,
) -> None:
    """A http:// (or off-host) discovered link must be refused, not used."""
    from .conftest import (
        MOCK_ACCOUNT_RESPONSE,
        MOCK_ROOT_RESPONSE,
        MOCK_TANKS_RESPONSE,
    )

    evil_detail = {
        "tankModelCode": "MIXERGY-180",
        "configuration": "{}",
        "_links": {
            # http:// would leak the bearer token over plaintext
            "latest_measurement": {"href": f"http://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/measurement"},
            "control": {"href": f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/control"},
            "settings": {"href": f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/settings"},
            "schedule": {"href": f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/schedule"},
        },
    }

    def get_side_effect(url, **kwargs):
        if url.endswith("/api/v2"):
            return _make_resp(200, MOCK_ROOT_RESPONSE)
        if url.endswith("/account"):
            return _make_resp(200, MOCK_ACCOUNT_RESPONSE)
        if url.endswith("/tanks"):
            return _make_resp(200, MOCK_TANKS_RESPONSE)
        if url.endswith(MOCK_SERIAL):
            return _make_resp(200, evil_detail)
        return _make_resp(404)

    mock_aiohttp_session.get = MagicMock(side_effect=get_side_effect)
    mock_aiohttp_session.post = MagicMock(side_effect=_make_login_post())

    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    with pytest.raises(MixergyConnectionError, match="not HTTPS"):
        await client._discover_tank()


@pytest.mark.asyncio
async def test_off_host_hateoas_link_rejected(
    mock_aiohttp_session: MagicMock,
) -> None:
    """An https link to a non-Mixergy host must be refused."""
    from .conftest import (
        MOCK_ACCOUNT_RESPONSE,
        MOCK_ROOT_RESPONSE,
        MOCK_TANKS_RESPONSE,
    )

    evil_detail = {
        "tankModelCode": "MIXERGY-180",
        "configuration": "{}",
        "_links": {
            "latest_measurement": {"href": "https://evil.example.com/measurement"},
            "control": {"href": f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/control"},
            "settings": {"href": f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/settings"},
            "schedule": {"href": f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/schedule"},
        },
    }

    def get_side_effect(url, **kwargs):
        if url.endswith("/api/v2"):
            return _make_resp(200, MOCK_ROOT_RESPONSE)
        if url.endswith("/account"):
            return _make_resp(200, MOCK_ACCOUNT_RESPONSE)
        if url.endswith("/tanks"):
            return _make_resp(200, MOCK_TANKS_RESPONSE)
        if url.endswith(MOCK_SERIAL):
            return _make_resp(200, evil_detail)
        return _make_resp(404)

    mock_aiohttp_session.get = MagicMock(side_effect=get_side_effect)
    mock_aiohttp_session.post = MagicMock(side_effect=_make_login_post())

    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    with pytest.raises(MixergyConnectionError, match="unexpected host"):
        await client._discover_tank()


@pytest.mark.parametrize(
    ("href", "message"),
    (
        ("https://attacker.mixergy.io/api/v2", "unexpected host"),
        ("https://user:pass@www.mixergy.io/api/v2", "user information"),
        ("https://www.mixergy.io:8443/api/v2", "unexpected port"),
        ("https://www.mixergy.io:not-a-port/api/v2", "invalid port"),
    ),
)
def test_ambiguous_mixergy_origins_rejected(href: str, message: str) -> None:
    """Only the exact public Mixergy API origin may supply HATEOAS links."""
    from custom_components.mixergy_tank.api import _require_safe_link

    with pytest.raises(MixergyConnectionError, match=message):
        _require_safe_link(href, "test")


@pytest.mark.asyncio
async def test_all_requests_disable_redirects(
    mock_aiohttp_session: MagicMock,
) -> None:
    """Redirects must not bypass link validation or replay credentials."""
    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )

    await client.authenticate()
    client._measurement_url = (
        f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/measurement"
    )
    response = await client._request_with_reauth("GET", client._measurement_url)
    response.release()

    assert mock_aiohttp_session.get.call_args_list
    assert mock_aiohttp_session.post.call_args_list
    assert mock_aiohttp_session.request.await_args_list
    for call in mock_aiohttp_session.get.call_args_list:
        assert call.kwargs["allow_redirects"] is False
    for call in mock_aiohttp_session.post.call_args_list:
        assert call.kwargs["allow_redirects"] is False
    for call in mock_aiohttp_session.request.await_args_list:
        assert call.kwargs["allow_redirects"] is False


@pytest.mark.asyncio
async def test_network_error_normalised_to_connection_error(
    mock_aiohttp_session: MagicMock,
) -> None:
    """A raw aiohttp.ClientError on a request must surface as MixergyConnectionError."""
    import aiohttp

    async def boom(method, url, **kwargs):
        raise aiohttp.ClientError("connection reset")

    mock_aiohttp_session.request = AsyncMock(side_effect=boom)

    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    client._measurement_url = f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/measurement"
    client._token = MOCK_TOKEN
    client._token_expiry = 9999999999.0

    with pytest.raises(MixergyConnectionError):
        await client._request_with_reauth("GET", client._measurement_url)


def test_energy_accumulator_ignores_non_finite_power():
    """An inf power reading must NOT poison the persisted energy total."""
    import datetime as dt
    import time

    from custom_components.mixergy_tank.sensor import MixergyEnergySensor

    coordinator = MagicMock()
    coordinator.update_interval = dt.timedelta(seconds=30)
    coordinator.data = MagicMock()

    sensor = MixergyEnergySensor.__new__(MixergyEnergySensor)
    sensor.coordinator = coordinator
    sensor._accumulated_kwh = 5.0
    sensor._power_w_fn = lambda _data: float("inf")
    sensor._last_update = time.time() - 30
    sensor.async_write_ha_state = MagicMock()
    sensor._attr_unique_id = "x"

    sensor._handle_coordinator_update()

    assert sensor._accumulated_kwh == 5.0, "inf power must not be accumulated"
    assert sensor.native_value == 5.0


# ── v1.3.0: numeric coercion + tank listing ───────────────────────────────────


def test_as_float_coerces_and_guards():
    from custom_components.mixergy_tank.api import _as_float

    assert _as_float(5) == 5.0
    assert _as_float("7.5") == 7.5
    assert _as_float(None) == 0.0
    assert _as_float("nonsense") == 0.0
    assert _as_float(float("nan")) == 0.0
    assert _as_float(float("inf")) == 0.0
    assert _as_float(None, default=-1.0) == -1.0


@pytest.mark.asyncio
async def test_async_list_tanks_returns_serials(
    mock_aiohttp_session: MagicMock,
) -> None:
    """async_list_tanks walks the account and returns serials + firmware."""
    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    client._token = MOCK_TOKEN
    client._token_expiry = 9999999999.0

    tanks = await client.async_list_tanks()
    assert tanks == [{"serial": MOCK_SERIAL, "firmware": "2.1.0"}]


@pytest.mark.asyncio
async def test_async_list_tanks_rejects_non_object_root(
    mock_aiohttp_session: MagicMock,
) -> None:
    """Tank-picker discovery does not leak raw shape errors into config flow."""
    mock_aiohttp_session.request = AsyncMock(return_value=_make_resp(200, []))
    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    client._token = MOCK_TOKEN
    client._token_expiry = time.time() + 3600

    with pytest.raises(MixergyConnectionError, match="not a JSON object"):
        await client.async_list_tanks()


@pytest.mark.asyncio
async def test_async_list_tanks_skips_non_string_serials(
    mock_aiohttp_session: MagicMock,
) -> None:
    """Malformed serials cannot become garbage config-flow picker values."""
    root = {
        "_links": {
            "tanks": {"href": "https://www.mixergy.io/api/v2/tanks"}
        }
    }
    tank_list = {
        "_embedded": {
            "tankList": [
                {"serialNumber": ["bad"], "firmwareVersion": "1"},
                {"serialNumber": 123, "firmwareVersion": "2"},
                {"serialNumber": " good1 ", "firmwareVersion": []},
            ]
        }
    }

    async def request_side_effect(method, url, **kwargs):
        return _make_resp(200, root if url == API_ROOT else tank_list)

    mock_aiohttp_session.request = AsyncMock(side_effect=request_side_effect)
    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    client._token = MOCK_TOKEN
    client._token_expiry = time.time() + 3600

    tanks = await client.async_list_tanks()

    assert tanks == [{"serial": "GOOD1", "firmware": ""}]


# ── _require_url: nulled HATEOAS cache raises typed error, not AssertionError ──


def test_require_url_raises_typed_error_when_cache_nulled() -> None:
    """The 404/410 handler nulls the discovery cache mid-flight; a sibling
    sub-fetch past _discover_tank()'s fast path must get a retryable
    MixergyConnectionError — NOT an AssertionError that escapes the
    MixergyApiError taxonomy (and vanishes under `python -O`)."""
    client = MixergyApiClient(
        session=MagicMock(),
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )

    with pytest.raises(MixergyConnectionError, match="measurement"):
        client._require_url(None, "measurement")

    # Present URL round-trips unchanged.
    assert client._require_url("https://www.mixergy.io/x", "x") == (
        "https://www.mixergy.io/x"
    )


def test_malformed_url_rejected_inside_error_taxonomy() -> None:
    """urlparse failures must surface as MixergyConnectionError, not ValueError.

    An unclosed IPv6 bracket makes urlparse itself raise; attacker-influenced
    input must never escape the MixergyApiError taxonomy as a raw traceback.
    """
    from custom_components.mixergy_tank.api import _require_safe_link

    with pytest.raises(MixergyConnectionError, match="not a parseable URL"):
        _require_safe_link("https://[www.mixergy.io/api/v2", "test")


@pytest.mark.asyncio
async def test_redirect_clears_cached_discovery(
    mock_aiohttp_session: MagicMock,
) -> None:
    """A 3xx on a cached endpoint must trigger re-discovery, like 404/410.

    Redirects are never followed, so a permanent redirect signalling an
    endpoint rotation would otherwise fail every poll forever with the
    cached URL never refreshed.
    """
    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    # Prime a valid token and a fully cached discovery.
    client._token = "token"
    client._token_expiry = time.time() + 3600
    stale = f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/measurement"
    client._measurement_url = stale
    client._control_url = stale
    client._settings_url = stale
    client._schedule_url = stale

    mock_aiohttp_session.request = AsyncMock(return_value=_make_resp(301))

    resp = await client._request_with_reauth("GET", stale)
    assert resp.status == 301
    assert client._measurement_url is None
    assert client._control_url is None
    assert client._settings_url is None
    assert client._schedule_url is None


# ── Response body size cap (issue #3) ─────────────────────────────────────────
#
# TLS, origin pinning, redirect rejection and timeouts all bound *who* we talk
# to and for *how long*, but nothing bounded how many bytes a compromised or
# malfunctioning upstream could stream into the Home Assistant process. These
# pin the cap on both response shapes and on what the error is allowed to say.


async def test_oversized_declared_body_is_rejected_without_reading():
    """A Content-Length over the cap must fail before any body is buffered."""
    resp = _make_resp(200)
    attach_body(resp, b"", declared_length=MAX_RESPONSE_BYTES + 1)

    read_attempted = False

    async def iter_chunked(chunk_size):
        nonlocal read_attempted
        read_attempted = True
        yield b""

    resp.content.iter_chunked = iter_chunked

    with pytest.raises(MixergyConnectionError) as err:
        await _read_capped(resp, "Test response")

    assert "limit" in str(err.value)
    assert not read_attempted, "body was streamed despite an oversized header"


async def test_oversized_streamed_body_is_abandoned_mid_read():
    """A chunked body that lies about (or omits) its size is still bounded."""
    # No Content-Length at all — the only defence is the streaming cap.
    resp = _make_resp(200)
    oversized = b"x" * (MAX_RESPONSE_BYTES + 1024)
    attach_body(resp, oversized, declared_length=None)

    delivered = 0
    original = resp.content.iter_chunked

    async def counting_iter(chunk_size):
        nonlocal delivered
        async for chunk in original(chunk_size):
            delivered += len(chunk)
            yield chunk

    resp.content.iter_chunked = counting_iter

    with pytest.raises(MixergyConnectionError):
        await _read_capped(resp, "Test response")

    # The read must stop shortly after crossing the cap, not consume the lot.
    assert delivered <= MAX_RESPONSE_BYTES + 64 * 1024


async def test_body_exactly_at_the_cap_is_accepted():
    """The cap is a ceiling, not an off-by-one rejection of a legal payload."""
    resp = _make_resp(200)
    payload = b"y" * MAX_RESPONSE_BYTES
    attach_body(resp, payload)

    assert await _read_capped(resp, "Test response") == payload.decode()


async def test_undersized_body_declaring_an_oversized_length_is_rejected():
    """A lying header is enough on its own — we never trust it into a read."""
    resp = _make_resp(200)
    attach_body(resp, b'{"ok": true}', declared_length=MAX_RESPONSE_BYTES * 10)

    with pytest.raises(MixergyConnectionError):
        await _read_capped_json(resp, "Test response")


async def test_malformed_content_length_falls_through_to_streaming_cap():
    """A junk header must not crash the read, and must not disable the cap."""
    resp = _make_resp(200)
    attach_body(resp, b'{"ok": true}', declared_length="not-a-number")

    assert await _read_capped_json(resp, "Test response") == {"ok": True}


async def test_oversized_body_error_never_leaks_credentials_or_content():
    """Cap errors surface in config-flow errors and logs — keep them bare."""
    secret_body = (
        b'{"token": "super-secret-jwt", "password": "hunter2"}'
        + b"z" * (MAX_RESPONSE_BYTES + 1)
    )
    resp = _make_resp(200)
    attach_body(resp, secret_body, declared_length=None)

    with pytest.raises(MixergyConnectionError) as err:
        await _read_capped(resp, "Settings response")

    message = str(err.value)
    for leak in ("super-secret-jwt", "hunter2", "token", "password"):
        assert leak not in message
    assert "Settings response" in message


async def test_capped_reader_rejects_undecodable_body():
    """Binary garbage must raise a typed error, not a raw UnicodeDecodeError."""
    resp = _make_resp(200)
    attach_body(resp, b"\xff\xfe\x00garbage")

    with pytest.raises(MixergyConnectionError):
        await _read_capped(resp, "Test response")


async def test_capped_reader_rejects_invalid_json():
    """Non-JSON under the cap stays a typed connection error."""
    resp = _make_resp(200)
    attach_body(resp, b"<html>not json</html>")

    with pytest.raises(MixergyConnectionError):
        await _read_capped_json(resp, "Test response")


async def test_oversized_measurement_surfaces_as_connection_error(
    mock_aiohttp_session: MagicMock,
) -> None:
    """End-to-end: an oversized cloud payload must not escape as a raw error.

    The coordinator only handles MixergyApiError subclasses, so an unbounded
    read escaping as MemoryError or a raw aiohttp error would surface as an
    unhandled traceback rather than a normal unavailable cycle.
    """
    huge = b'{"padding": "' + b"x" * (MAX_RESPONSE_BYTES + 1) + b'"}'
    resp = _make_resp(200)
    attach_body(resp, huge, declared_length=None)
    mock_aiohttp_session.request = AsyncMock(return_value=resp)

    client = MixergyApiClient(
        session=mock_aiohttp_session,
        username=MOCK_USERNAME,
        password=MOCK_PASSWORD,
        serial_number=MOCK_SERIAL,
    )
    client._measurement_url = (
        f"https://www.mixergy.io/api/v2/tank/{MOCK_SERIAL}/measurement"
    )
    client._token = MOCK_TOKEN
    client._token_expiry = time.time() + 3600

    with pytest.raises(MixergyConnectionError):
        await client.fetch_measurement()


@pytest.mark.parametrize("which", ["settings", "schedule"])
async def test_fetch_all_surfaces_auth_error_even_with_cached_values(
    api_client: MixergyApiClient, which: str
) -> None:
    """A persistent 403 must start reauth, not hide behind the cached copy."""
    first = await api_client.fetch_all()
    assert first is not None

    failing = AsyncMock(side_effect=MixergyAuthError("403"))
    setattr(api_client, f"fetch_{which}", failing)

    with pytest.raises(MixergyAuthError):
        await api_client.fetch_all()
