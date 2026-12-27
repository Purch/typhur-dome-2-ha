"""Tests against a real Home Assistant core with the Typhur cloud mocked."""

import asyncio
from copy import deepcopy
import ssl
from unittest.mock import MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry
import pytest

from custom_components.typhur import coordinator as coord_mod
from custom_components.typhur.api import (
    MqttCredentials,
    TyphurApiClient,
    TyphurApiError,
    TyphurAuthError,
)
from custom_components.typhur.const import DOMAIN
from custom_components.typhur.mqtt_client import TyphurMqttClient

DATA = {"email": "a@example.com", "password": "pw", "region": "eu", "country": "FI"}
# Captured from an EU Dome 2 (firmware 000033), identifiers replaced.
COOKING = {
    "globalStatus": "cooking", "cookingState": 3, "cookingStage": 1, "cookingStageNum": 1,
    "setParams": [{"cookingMode": 3, "setTemperature": 4280, "setTime": 420}],
    "curCookSec": 314, "curTemperature": 3090, "curDownTemperature": 3700,
    "curRemainingTime": 106, "curPreheatTime": 0, "curPreheatRemainingTime": 0,
    "curFanSpeed": -1, "curBasketState": 0, "startClient": "device", "errorCode": 0,
}
RAW = [
    {"deviceId": 111, "deviceSn": "T", "deviceType": "thermometer", "deviceModel": "WT03",
     "deviceName": "Sync", "subTopics": ["device/thermometer/111/pub"],
     "lastStatusCmd": {"cmdData": {"globalStatus": "offline"}}},
    {"deviceId": 222, "deviceSn": "F", "deviceType": "airfryer", "deviceModel": "AF04",
     "deviceName": "Dome", "subTopics": ["device/AF04/222/pub"],
     "lastStatusCmd": {"cmdData": COOKING}},
]
CREDS = MqttCredentials("host", 8883, "cid", "cert", "key", "")


class Cloud:
    def __init__(self):
        self.raw = deepcopy(RAW)
        self.login_error = None
        self.expired = 0
        self.cert_error = None
        self.calls = []

    async def request(self, client, method, path, body="{}", token=None):
        self.calls.append(path)
        if path.endswith("login"):
            if self.login_error:
                raise self.login_error
            return {"token": f"t{len(self.calls)}"}
        if self.expired:
            self.expired -= 1
            client._token = None
            raise TyphurAuthError("52")
        if path.endswith("bind/list"):
            return deepcopy(self.raw) if client._x_region == "FI" else []
        raise AssertionError(path)


@pytest.fixture
def cloud():
    c = Cloud()

    async def request(self, *a, **k):
        return await c.request(self, *a, **k)

    async def certs(self):
        if c.cert_error:
            raise c.cert_error
        return CREDS

    with (
        patch.object(TyphurApiClient, "_request", request),
        patch.object(TyphurApiClient, "async_get_mqtt_certs", certs),
        patch.object(coord_mod, "TyphurMqttClient") as mqtt,
    ):
        c.mqtt = mqtt
        yield c


async def setup(hass, data=DATA):
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def report(entry, **changes):
    entry.runtime_data.handle_mqtt_message(
        "device/AF04/222/pub",
        {"cmdType": "AF04:status:report", "deviceId": 222, "cmdData": {**COOKING, **changes}},
    )


async def test_states_and_updates(hass, cloud):
    entry = await setup(hass)
    s = lambda e: hass.states.get(e).state
    assert s("sensor.dome_status") == "cooking"
    assert s("sensor.dome_cooking_mode") == "Grill"
    assert float(s("sensor.dome_target_temperature")) == pytest.approx(220)
    assert s("sensor.dome_remaining_time") == "106"
    assert s("binary_sensor.dome_cooking") == "on"
    assert not [e for e in hass.states.async_entity_ids() if "sync" in e]
    assert cloud.mqtt.call_args.kwargs["topics"] == ["device/AF04/222/pub"]

    report(entry, cookingState=4, curRemainingTime=0)
    await hass.async_block_till_done()
    assert s("sensor.dome_status") == "done"
    report(entry, globalStatus="online", cookingState=None)
    await hass.async_block_till_done()
    assert s("sensor.dome_status") == "standby"
    assert s("sensor.dome_remaining_time") == "unavailable"

    assert await hass.config_entries.async_unload(entry.entry_id)
    cloud.mqtt.return_value.stop.assert_called()


async def test_rest_used_when_mqtt_is_silent(hass, cloud):
    entry = await setup(hass)
    c = entry.runtime_data
    c._handle_mqtt_connected()
    n = len(cloud.calls)
    await c.async_refresh()
    assert len(cloud.calls) == n  # fresh push data: no REST call
    c.data["222"].last_updated -= 61
    cloud.raw[1]["lastStatusCmd"]["cmdData"] = {"globalStatus": "offline"}
    await c.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dome_status").state == "unavailable"


async def test_expired_token_logs_in_again(hass, cloud):
    entry = await setup(hass)
    cloud.expired = 1
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    assert cloud.calls[-2:] == ["/app/account/login", "/app/device/bind/list"]


async def test_reconnect_keeps_retrying(hass, cloud):
    entry = await setup(hass)
    c = entry.runtime_data
    c._handle_mqtt_connected()
    c._reconnect_task.cancel()  # skip the start-up check, still in its 5 s wait
    await asyncio.sleep(0)
    cloud.cert_error = TyphurApiError("down")
    client = cloud.mqtt.return_value
    with (
        patch.object(coord_mod, "MQTT_INITIAL_RECONNECT_DELAY", 0.01),
        patch.object(coord_mod, "MQTT_MAX_RECONNECT_DELAY", 0.02),
    ):
        c._handle_mqtt_disconnected()
        await asyncio.sleep(0.1)
        assert not client.update_credentials.called
        client.update_credentials.side_effect = lambda *a: hass.loop.call_soon_threadsafe(
            c._handle_mqtt_connected
        )
        cloud.cert_error = None
        await asyncio.sleep(0.2)
    client.update_credentials.assert_called_once()
    assert c._reconnect_task.done()


async def test_first_connection_failure_gets_new_certificates(hass, cloud):
    with (
        patch.object(coord_mod, "MQTT_INITIAL_RECONNECT_DELAY", 0.01),
        patch.object(coord_mod, "MQTT_MAX_RECONNECT_DELAY", 0.02),
    ):
        entry = await setup(hass)  # the client never reports a connection
        await asyncio.sleep(0.1)
    assert cloud.mqtt.return_value.update_credentials.called
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unload_cancels_reconnect(hass, cloud):
    entry = await setup(hass)
    entry.runtime_data._handle_mqtt_disconnected()
    task = entry.runtime_data._reconnect_task
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert task.cancelled()


async def test_bad_password_starts_reauth(hass, cloud):
    cloud.login_error = TyphurAuthError("no")
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flow = hass.config_entries.flow.async_progress()[0]
    assert flow["step_id"] == "reauth_confirm"
    cloud.login_error = None
    res = await hass.config_entries.flow.async_configure(flow["flow_id"], {"password": "new"})
    await hass.async_block_till_done()
    assert res["reason"] == "reauth_successful"
    assert entry.data["password"] == "new"
    assert entry.state is ConfigEntryState.LOADED


async def test_api_down_retries(hass, cloud):
    cloud.login_error = TyphurApiError("down")
    assert (await setup(hass)).state is ConfigEntryState.SETUP_RETRY


async def test_config_flow(hass, cloud):
    hass.config.country = "FI"
    await hass.config.async_set_time_zone("Europe/Helsinki")
    res = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert res["data_schema"]({"email": "x", "password": "y"})["country"] == "FI"
    assert res["data_schema"]({"email": "x", "password": "y"})["region"] == "eu"
    res = await hass.config_entries.flow.async_configure(res["flow_id"], {**DATA, "country": "NO"})
    assert res["errors"] == {"base": "no_devices"}
    res = await hass.config_entries.flow.async_configure(res["flow_id"], DATA)
    await hass.async_block_till_done()
    assert res["type"] is FlowResultType.CREATE_ENTRY
    assert res["data"] == DATA


def test_broker_certificate_is_verified():
    c = TyphurMqttClient(None, CREDS, [], None)
    c._tmpdir = MagicMock()
    with patch("custom_components.typhur.mqtt_client.open", create=True), \
         patch("os.path.join", return_value="x"):
        client = MagicMock()
        c._configure_tls(client)
    assert client.tls_set.call_args.kwargs["cert_reqs"] == ssl.CERT_REQUIRED
