"""Constants for the Typhur integration."""

DOMAIN = "typhur"

CONF_REGION = "region"
DEFAULT_REGION = "us"

TYPHUR_API_BY_REGION: dict[str, str] = {
    "us": "https://api.iot.typhur.com",
    "eu": "https://api.iot.typhur.de",
}

CONF_COUNTRY = "country"

# x-region must be the country of the Typhur account: the device list is
# filtered by it, so a wrong country logs in fine but returns no devices.
DEFAULT_COUNTRY_BY_REGION: dict[str, str] = {
    "us": "US",
    "eu": "NO",
}

# deviceType values in the cloud's device list
DEVICE_TYPE_AIR_FRYER = "airfryer"
DEVICE_TYPE_THERMOMETER = "thermometer"

# Model codes start with the kind of the device. Ovens (CV), coffee machines
# (CM) and sous vide cookers (SV) exist too, but their reports are unknown.
DEVICE_TYPE_BY_MODEL_PREFIX: dict[str, str] = {
    "AF": DEVICE_TYPE_AIR_FRYER,
    "WT": DEVICE_TYPE_THERMOMETER,
}

# The cloud calls both AF03 and AF04 units of the Dome 2 AF04.
MODEL_NAMES: dict[str, str] = {
    "AF04": "Dome 2",
    "AF13": "Sync Air Fryer",
    "WT01": "Sync One",
    "WT03": "Sync Dual",
    "WT04": "Sync Gold Quad",
    "WT05": "Sync Gold Dual",
    "WT08": "Sync Quad",
    "WT10": "Sync Gold Lite",
    "WT13": "Sync One Pro",
}

# The Sync Air Fryers number their programs differently from the Dome models.
MODELS_WITH_OTHER_COOKING_MODES = ("AF13", "AF14")

# cookingState of a probe that is in the base. All other values, "standby"
# included, mean that it is out and measuring.
PROBE_IDLE_STATES = (None, "charging", "charged")

# The base has no contact with the probe, so any temperature is an old one.
PROBE_LOST_STATES = ("lost", "searching")

# probeColor → slot in the base; two-probe bases use colours, others numbers.
PROBE_SLOTS: dict[str, int] = {
    "dark": 0,
    "bright": 1,
    "probe1": 0,
    "probe2": 1,
    "probe3": 2,
    "probe4": 3,
}

# Extracted from Typhur APK
SIGN_CONSTANT = "7d02d81bd7f4483a9a0ac580f2b6ad44"
APP_ID = "ap206cba3069ed4a11"
APP_VERSION = "4200"

# All temperature values in MQTT payloads are integers; divide by 10 to get °F
TEMPERATURE_DIVISOR = 10

# ── globalStatus values ────────────────────────────────────────────────────
STATUS_OFFLINE = "offline"
STATUS_ONLINE = "online"
STATUS_COOKING = "cooking"
STATUS_PAUSED = "paused"
STATUS_DONE = "done"

# ── cookingState integer → friendly name ──────────────────────────────────
# All values confirmed from live capture of a Typhur Dome 2 (model AF04):
#   0 = paused  (both button-pause and basket-removal; basket state distinguishes them)
#   3 = cooking (actively running)
#   4 = done    (timer reached 0; globalStatus stays "cooking")
# Values 1, 2, 5, 6 are inferred and have not been observed yet.
COOKING_STATE_MAP: dict[int, str] = {
    0: "paused",
    1: "preheating",
    2: "preheat_ready",
    3: "cooking",
    4: "done",
    5: "cooling",
    6: "error",
}

# ── cookingMode integer → preset name ─────────────────────────────────────
# IDs as documented by the CLIronChef project for AF04. 1, 3 and 8 are also
# confirmed on a real Dome 2.
COOKING_MODE_MAP: dict[int, str] = {
    1: "Air Fry",
    2: "Toast",
    3: "Grill",
    4: "Reheat",
    5: "Pizza",
    6: "Bacon",
    7: "Steak",
    8: "Wings",
    9: "Self Clean",
    10: "Bake",
    11: "Griddle",
    12: "Roast",
    13: "Dehydrate",
    14: "Broil",
    15: "Fries",
    16: "Frozen",
}

# curBasketState values
BASKET_IN = 0
BASKET_OUT = 1

# ── Timing / retry config ─────────────────────────────────────────────────
MQTT_INITIAL_RECONNECT_DELAY = 5       # seconds before first reconnect attempt
MQTT_MAX_RECONNECT_DELAY = 300         # cap for exponential back-off (5 minutes)
TOKEN_REFRESH_INTERVAL = 82800         # refresh token every 23 hours
FALLBACK_POLL_INTERVAL = 30            # REST poll interval while MQTT is down
# MQTT can be connected while the fryer itself is silent (unplugged, off Wi-Fi).
# Ask REST for the state when no report has arrived for this long.
STALE_COOKING_SECONDS = 60
STALE_IDLE_SECONDS = 300

# Error / response codes from the Typhur cloud API
API_CODE_OK = "0"
API_CODE_TOKEN_EXPIRED = "52"
