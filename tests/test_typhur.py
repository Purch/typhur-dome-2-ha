"""Tests against a real Home Assistant core with the Typhur cloud mocked."""

import asyncio
import time
from copy import deepcopy
import ssl
import threading
from unittest.mock import MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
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
    # The thermometer on the account must not get air fryer entities.
    assert not [e for e in hass.states.async_entity_ids() if "sync" in e and "battery" not in e]
    assert cloud.mqtt.call_args.kwargs["topics"] == [
        "device/thermometer/111/pub", "device/AF04/222/pub",
    ]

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
    created = cloud.mqtt.call_count
    with (
        patch.object(coord_mod, "MQTT_INITIAL_RECONNECT_DELAY", 0.01),
        patch.object(coord_mod, "MQTT_MAX_RECONNECT_DELAY", 0.02),
    ):
        c._handle_mqtt_disconnected()
        await asyncio.sleep(0.1)
        assert cloud.mqtt.call_count == created
        cloud.mqtt.return_value.start.side_effect = (
            lambda: hass.loop.call_soon_threadsafe(c._handle_mqtt_connected)
        )
        cloud.cert_error = None
        await asyncio.sleep(0.2)
    assert cloud.mqtt.call_count == created + 1
    cloud.mqtt.return_value.stop.assert_called_once()
    assert c._reconnect_task.done()


async def test_first_connection_failure_gets_new_certificates(hass, cloud):
    with (
        patch.object(coord_mod, "MQTT_INITIAL_RECONNECT_DELAY", 0.01),
        patch.object(coord_mod, "MQTT_MAX_RECONNECT_DELAY", 0.02),
    ):
        entry = await setup(hass)  # the client never reports a connection
        await asyncio.sleep(0.1)
    assert cloud.mqtt.call_count > 1
    assert await hass.config_entries.async_unload(entry.entry_id)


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


async def test_failed_rest_makes_entities_unavailable_until_mqtt_returns(hass, cloud):
    entry = await setup(hass)
    c = entry.runtime_data
    c._handle_mqtt_connected()
    c.data["222"].last_updated -= 61
    with patch.object(TyphurApiClient, "async_get_devices", side_effect=TyphurApiError("x")):
        await c.async_refresh()
    assert hass.states.get("sensor.dome_status").state == "unavailable"
    report(entry)
    assert hass.states.get("sensor.dome_status").state == "cooking"


async def test_late_rest_answer_does_not_replace_newer_report(hass, cloud):
    entry = await setup(hass)
    c = entry.runtime_data
    c.data["222"].last_updated -= 61
    real = c._api.async_get_devices

    async def slow():
        devices = await real()  # still "cooking"
        await asyncio.sleep(0.05)
        report(entry, cookingState=4)
        return devices

    with patch.object(c._api, "async_get_devices", slow):
        await c.async_refresh()
    assert hass.states.get("sensor.dome_status").state == "done"


async def test_reports_do_not_postpone_the_poll_timer(hass, cloud):
    entry = await setup(hass)
    timer = entry.runtime_data._unsub_refresh
    assert timer is not None
    report(entry)
    assert entry.runtime_data._unsub_refresh is timer


async def test_simultaneous_expiry_logs_in_once():
    client = TyphurApiClient(None, "a", "b", "eu", "FI")
    client._token = "old"
    logins = 0

    async def request(method, path, body="{}", token=None):
        nonlocal logins
        await asyncio.sleep(0.01)
        if path.endswith("login"):
            logins += 1
            return {"token": f"new{logins}"}
        if token == "old":
            raise TyphurAuthError("52")
        return token

    with patch.object(client, "_request", request):
        assert await asyncio.gather(
            *(client._authed_request("/x") for _ in range(3))
        ) == ["new1"] * 3
    assert logins == 1


async def test_recovered_connection_is_not_replaced(hass, cloud):
    entry = await setup(hass)
    c = entry.runtime_data
    created = cloud.mqtt.call_count

    async def certs():
        c._handle_mqtt_connected()
        return CREDS

    with patch.object(c._api, "async_get_mqtt_certs", certs):
        await c._start_mqtt()
    assert cloud.mqtt.call_count == created
    assert not cloud.mqtt.return_value.stop.called


async def test_unload_while_client_is_starting_leaves_nothing_running(hass, cloud):
    """Use the real wrapper: stop() must win over a start() still in progress."""
    building, release, paho = threading.Event(), threading.Event(), MagicMock()

    def build(self):
        building.set()
        release.wait(5)
        return paho

    entry = await setup(hass)
    c = entry.runtime_data
    with (
        patch.object(coord_mod, "TyphurMqttClient", TyphurMqttClient),
        patch.object(TyphurMqttClient, "_build_client", build),
        patch.object(coord_mod, "MQTT_INITIAL_RECONNECT_DELAY", 0),
    ):
        c._reconnect_task.cancel()
        await asyncio.sleep(0)
        c._handle_mqtt_disconnected()
        await hass.async_add_executor_job(building.wait, 5)
        unload = hass.async_create_task(hass.config_entries.async_unload(entry.entry_id))
        await asyncio.sleep(0.05)
        release.set()
        assert await unload
    paho.loop_start.assert_called_once()
    paho.loop_stop.assert_called_once()
    c._handle_mqtt_disconnected()
    assert c._reconnect_task is None


async def test_stopped_client_drops_callbacks_and_cannot_start():
    calls = []
    client = TyphurMqttClient(asyncio.get_running_loop(), CREDS, [], None)
    client._dispatch(calls.append, 1)
    client.stop()
    await asyncio.sleep(0)
    assert calls == []
    with patch.object(client, "_build_client") as build:
        client.start()
    build.assert_not_called()


async def test_wrong_country_can_be_corrected(hass, cloud):
    """An entry from the first version has no country and falls back to NO."""
    entry = await setup(hass, {k: v for k, v in DATA.items() if k != "country"})
    assert entry.state is ConfigEntryState.SETUP_RETRY
    res = await entry.start_reconfigure_flow(hass)
    res = await hass.config_entries.flow.async_configure(res["flow_id"], {"country": "SE"})
    assert res["errors"] == {"base": "no_devices"}
    res = await hass.config_entries.flow.async_configure(res["flow_id"], {"country": "FI"})
    await hass.async_block_till_done()
    assert res["reason"] == "reconfigure_successful"
    assert entry.state is ConfigEntryState.LOADED


async def test_password_change_while_running(hass, cloud, caplog):
    entry = await setup(hass)
    c = entry.runtime_data
    cloud.login_error = TyphurAuthError("no")
    cloud.expired = 1
    await c.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dome_status").state == "unavailable"
    logins = cloud.calls.count("/app/account/login")

    # Push still works, polling resumes, but the bad password is not retried.
    c._handle_mqtt_connected()
    report(entry)
    assert hass.states.get("sensor.dome_status").state == "cooking"
    assert c._unsub_refresh is not None
    c.data["222"].last_updated -= 61
    await c.async_refresh()
    assert hass.states.get("sensor.dome_status").state == "unavailable"
    assert cloud.calls.count("/app/account/login") == logins

    cloud.login_error = None
    flow = hass.config_entries.flow.async_progress()[0]
    created = cloud.mqtt.call_count
    await hass.config_entries.flow.async_configure(flow["flow_id"], {"password": "new"})
    await hass.async_block_till_done()
    assert cloud.mqtt.call_count == created + 1  # reloaded once
    assert "update listener" not in caplog.text


async def test_password_rejected_while_starting_mqtt(hass, cloud):
    cloud.cert_error = TyphurAuthError("no")
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.SETUP_ERROR  # waits, does not retry
    assert len(hass.config_entries.flow.async_progress()) == 1


async def test_idle_fryer_returns_right_after_an_outage(hass, cloud):
    cloud.raw[1]["lastStatusCmd"]["cmdData"] = {"globalStatus": "online"}
    entry = await setup(hass)
    c = entry.runtime_data
    with patch.object(c._api, "async_get_devices", side_effect=TyphurApiError("x")):
        await c.async_refresh()
    assert hass.states.get("sensor.dome_status").state == "unavailable"
    c._handle_mqtt_connected()  # an idle fryer pushes nothing
    await c.async_refresh()
    assert hass.states.get("sensor.dome_status").state == "standby"


async def test_rejected_password_ends_mqtt_recovery(hass, cloud):
    entry = await setup(hass)
    c = entry.runtime_data
    c._reconnect_task.cancel()
    await asyncio.sleep(0)
    cloud.cert_error = TyphurAuthError("no")
    with patch.object(coord_mod, "MQTT_INITIAL_RECONNECT_DELAY", 0):
        c._handle_mqtt_disconnected()
        await asyncio.sleep(0.05)
    assert c._reconnect_task.done()
    assert hass.config_entries.flow.async_progress()[0]["step_id"] == "reauth_confirm"


async def test_silent_fryer_does_not_affect_the_other(hass, cloud):
    other = deepcopy(cloud.raw[1])
    other.update(deviceId=333, deviceName="Second", subTopics=["device/AF04/333/pub"])
    cloud.raw.append(other)
    entry = await setup(hass)
    c = entry.runtime_data
    c._handle_mqtt_connected()
    s = lambda e: hass.states.get(e).state
    report(entry, cookingState=4)  # REST still says "cooking"
    c.data["333"].last_updated -= 61
    cloud.raw[2]["lastStatusCmd"]["cmdData"] = {**COOKING, "curRemainingTime": 50}
    await c.async_refresh()
    assert s("sensor.dome_status") == "done"
    assert s("sensor.second_remaining_time") == "50"

    c.data["333"].last_updated -= 61
    dome = cloud.raw.pop(1)
    await c.async_refresh()  # the list omits the fryer that is reporting
    assert s("sensor.dome_status") == "done"
    cloud.raw.insert(1, dome)

    c.data["333"].last_updated -= 61
    second = cloud.raw.pop()
    await c.async_refresh()  # now it omits the silent one
    assert s("sensor.second_status") == "unavailable"
    cloud.raw.append(second)
    second["lastStatusCmd"]["cmdData"] = {**COOKING, "curRemainingTime": 40}
    await c.async_refresh()
    assert s("sensor.second_remaining_time") == "40"
    c.data["333"].last_updated -= 61

    with patch.object(c._api, "async_get_devices", side_effect=TyphurApiError("x")):
        await c.async_refresh()
    assert (s("sensor.dome_status"), s("sensor.second_status")) == ("done", "unavailable")
    report(entry, cookingState=4)
    assert (s("sensor.dome_status"), s("sensor.second_status")) == ("done", "unavailable")


@pytest.mark.parametrize("changes", [{}, {"cookingState": 0, "curBasketState": 1}])
async def test_unplugged_fryer_does_not_cook_forever(hass, cloud, changes):
    cloud.raw[1]["lastStatusCmd"]["cmdData"] = {**COOKING, **changes}
    entry = await setup(hass)
    c = entry.runtime_data
    c._handle_mqtt_connected()
    c.data["222"].last_updated -= 61
    await c.async_refresh()  # REST repeats the last report of the cook
    assert hass.states.get("sensor.dome_status").state == "unavailable"
    report(entry, curRemainingTime=90)
    assert hass.states.get("sensor.dome_status").state == "cooking"


async def test_empty_report_is_ignored(hass, cloud):
    entry = await setup(hass)
    entry.runtime_data.handle_mqtt_message(
        "device/AF04/222/pub",
        {"cmdType": "AF04:status:report", "deviceId": 222, "cmdData": None},
    )
    assert hass.states.get("sensor.dome_status").state == "cooking"


async def test_home_assistant_stop_disconnects(hass, cloud):
    entry = await setup(hass)
    hass.bus.async_fire("homeassistant_stop")
    await hass.async_block_till_done()
    cloud.mqtt.return_value.stop.assert_called_once()
    assert entry.runtime_data._reconnect_task is None


# Captured from an EU Sync Dual (WT03), identifiers removed.
IN_BASE = {"probeColor": "bright", "cookingState": "charging", "engagedStatus": False}
OUT = {
    "probeColor": "dark", "cookingState": "standby", "batteryValue": 100, "standbySec": 30,
    "curTemperature": 854, "areaTemperature": [878, 864, 861, 855, 854],
    "curAmbientTemperature": 820, "engagedStatus": False,
}
AWAKE = {
    "globalStatus": "online", "batteryStatus": "normal", "batteryValue": 71, "wifiRssi": -59,
    "lastSetTemperature": 1580, "probes": [OUT, IN_BASE],
}


def report_sync(entry, data):
    entry.runtime_data.handle_mqtt_message(
        "device/thermometer/111/pub",
        {"cmdType": "WT03:status:report", "deviceId": 111, "cmdData": data},
    )


async def test_thermometer_wakes_up_and_sleeps(hass, cloud):
    entry = await setup(hass)
    s = lambda e: hass.states.get(f"sensor.sync_{e}").state
    assert s("battery") == "unavailable"
    assert hass.states.get("sensor.sync_probe_1_state") is None  # not listed yet

    report_sync(entry, AWAKE)
    await hass.async_block_till_done()
    assert s("battery") == "71"
    assert s("probe_1_state") == "standby"
    assert s("probe_2_state") == "charging"
    assert float(s("probe_1_core_temperature")) == pytest.approx(29.67, abs=0.01)
    assert float(s("probe_1_ambient_temperature")) == pytest.approx(27.78, abs=0.01)
    assert s("probe_2_core_temperature") == "unknown"
    assert s("probe_1_remaining_time") == "unknown"
    # Diagnostic sensors along the probe are off by default.
    assert hass.states.get("sensor.sync_probe_1_area_temperature_1") is None

    # Field names as in the Bluetooth protocol; not yet seen from the cloud.
    cooking = {
        **OUT, "cookingState": "cooking", "cookingMode": "smart", "curCookSec": 60,
        "curRemainedSec": 600, "setParams": [{"setTemperature": 1580}],
    }
    report_sync(entry, {**AWAKE, "probes": [cooking, IN_BASE]})
    await hass.async_block_till_done()
    assert float(s("probe_1_target_temperature")) == pytest.approx(70)
    assert s("probe_1_elapsed_time") == "60"
    assert s("probe_1_remaining_time") == "600"

    # Out of range: the last temperature must not stay; the slot follows the colour.
    report_sync(entry, {**AWAKE, "probes": [IN_BASE, {**OUT, "cookingState": "lost"}]})
    await hass.async_block_till_done()
    assert s("probe_1_state") == "lost"
    assert s("probe_1_core_temperature") == "unknown"
    assert s("probe_2_state") == "charging"

    report_sync(entry, {"globalStatus": "offline"})
    await hass.async_block_till_done()
    assert s("battery") == s("probe_1_core_temperature") == "unavailable"
    assert hass.states.get("sensor.dome_status").state == "cooking"


async def test_old_meat_temperature_is_not_shown(hass, cloud):
    """The cloud's last report may be old; only fresh temperatures count."""
    now = time.time()
    last = cloud.raw[0]["lastStatusCmd"]
    last.update(cmdData=AWAKE, serverTime=(now - 600) * 1000)
    entry = await setup(hass)
    state = lambda: hass.states.get("sensor.sync_probe_1_core_temperature").state
    assert state() == "unavailable"

    last["serverTime"] = now * 1000
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert float(state()) == pytest.approx(29.67, abs=0.01)

    # The base goes silent mid-cook while MQTT stays up.
    entry.runtime_data._handle_mqtt_connected()
    entry.runtime_data.data["111"].last_updated -= 61
    last["serverTime"] = (now - 61) * 1000
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert state() == "unavailable"

    report_sync(entry, AWAKE)
    await hass.async_block_till_done()
    assert float(state()) == pytest.approx(29.67, abs=0.01)


async def test_account_with_only_a_thermometer(hass, cloud):
    del cloud.raw[1]
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.LOADED


async def test_other_models(hass, cloud):
    """Related models are recognised by their code; others are skipped."""
    status = lambda data: {"cmdData": data}
    cloud.raw += [
        {"deviceId": 333, "deviceType": "WT08", "deviceModel": "WT08", "deviceName": "Quad",
         "subTopics": ["device/WT08/333/pub"],
         "lastStatusCmd": status({**AWAKE, "probes": [
             {**IN_BASE, "probeColor": f"probe{n}"} for n in range(1, 5)]})},
        {"deviceId": 444, "deviceType": "airfryer", "deviceModel": "AF13", "deviceName": "Basket",
         "lastStatusCmd": status(COOKING)},
        {"deviceId": 555, "deviceType": "oven", "deviceModel": "CV03", "deviceName": "Oven",
         "lastStatusCmd": status(COOKING)},
    ]
    entry = await setup(hass)
    assert set(entry.runtime_data.data) == {"111", "222", "333", "444"}
    assert hass.states.get("sensor.quad_probe_4_state").state == "charging"
    assert hass.states.get("sensor.basket_cooking_mode").state == "mode_3"
    assert hass.states.get("sensor.dome_cooking_mode").state == "Grill"
    models = {
        (d.model, d.model_id)
        for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    }
    assert {("Dome 2", "AF04"), ("Sync Quad", "WT08"), ("Sync Air Fryer", "AF13")} <= models
