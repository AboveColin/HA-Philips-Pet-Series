"""Constants for the Philips Pets Series integration."""

DOMAIN = "philips_pet_series"

# Where the bundled Lovelace cards are served from, and which files make up the
# bundle.  HACS only lets a repository declare one category, so an integration
# repository cannot also be listed as a "plugin"; the cards are shipped inside
# the integration and register themselves as Lovelace resources instead.
URL_BASE = "/philips_pet_series_frontend"
JSMODULES = [
    {
        "name": "Philips Pet Series cards",
        "filename": "philips-pet-series-cards.js",
    },
]

WEEKDAYS = {
    0: "Monday",
    1: "Tuesday",
    2: "Wednesday",
    3: "Thursday",
    4: "Friday",
    5: "Saturday",
    6: "Sunday",
}

# Authentication config keys
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_ID_TOKEN = "id_token"
CONF_CALLBACK_URL = "callback_url"
CONF_CODE_VERIFIER = "code_verifier"
CONF_STATE = "state"
# Older entries carry the home ids of the last login. The coordinator now
# reads every home of the account, so nothing reads this key.
CONF_HOME_IDS = "home_ids"

# Regional config keys — chosen in the config flow, defaulted from HA's own
# config so they correspond to the user (nothing region-specific is hardcoded).
CONF_TIMEZONE = "timezone"
CONF_LANGUAGE = "language"
CONF_COUNTRY = "country"
CONF_CAMERA_MODE = "camera_mode"
CONF_IDLE_TIMEOUT = "idle_timeout_minutes"
# Entry data: device id -> RTSP paths of its former device ids.
CONF_FORMER_CAMERA_PATHS = "former_camera_paths"
# Whether food dispensed from Home Assistant is taken off the next meal.
CONF_DEDUCT_DISPENSED = "deduct_dispensed"
# Off, because "Feed one portion" as a treat would otherwise skip a meal of one
# portion for everyone who updates.
DEDUCT_DISPENSED_DEFAULT = False
# Whether portions that the next meal does not have come off the one after it.
CONF_DEDUCT_BEYOND_NEXT = "deduct_beyond_next"
DEDUCT_BEYOND_NEXT_DEFAULT = False

# Datapoints once exposed as sensors that carried no usable meaning.  Verified
# against two days of recorded history: 203 (a write-only command register) and
# 204 ("device status") never left 0 across every scheduled feed, and 234/235 are
# audio-upload commands that always read back empty.  Listed here so their stale
# registry rows are removed.
REMOVED_DP_SENSORS = ("203", "204", "234", "235")

# ISO-3166 alpha-2 -> telephone dial code (for the country picker default).
COUNTRY_DIAL_CODES = {
    "US": "1", "CA": "1", "GB": "44", "IE": "353", "NL": "31", "BE": "32",
    "DE": "49", "FR": "33", "ES": "34", "IT": "39", "PT": "351", "CH": "41",
    "AT": "43", "DK": "45", "SE": "46", "NO": "47", "FI": "358", "PL": "48",
    "CZ": "420", "GR": "30", "LU": "352", "AU": "61", "NZ": "64", "JP": "81",
    "CN": "86", "IN": "91", "BR": "55", "MX": "52", "ZA": "27", "TR": "90",
}
