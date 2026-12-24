"""
Datapoints
"""

datapoints = {
    "103": {
        "dpCode": "recorded_image_flip", "standardType": "Boolean", "path": "tuya_status",
    },
    "104": {
        "dpCode": "video_osd", "standardType": "Boolean", "path": "tuya_status",
    },
    "105": {
        "dpCode": "privacy_mode", "standardType": "Boolean", "path": "tuya_status",
    },
    "106": {
        "dpCode": "motion_sensitivity",
        "standardType": "Enum",
        "valueRange": ["0", "1", "2"],
        "niceNames": ["Low", "Medium", "High"],
        "path": "tuya_status",
    },
    "108": {
        "dpCode": "nightvision",
        "standardType": "Enum",
        "valueRange": ["0", "1", "2"],
        "niceNames": ["Auto", "Off", "Always On"],
        "path": "tuya_status",
    },
    "188": {
        "dpCode": "anti_flicker",
        "standardType": "Enum",
        "valueRange": ["0", "1", "2"],
        # Tuya's standard anti-flicker enum: disabled, 50Hz mains, 60Hz mains.
        "niceNames": ["Disabled", "50 Hz", "60 Hz"],
        "path": "tuya_status",
    },
    "134": {
        "dpCode": "motion_alarm", "standardType": "Boolean", "path": "tuya_status",
    },
    "201": {
        "dpCode": "feed_num",
        "standardType": "Integer",
        "properties": {"unit": "portions", "max": 20, "min": 0, "scale": 0, "step": 1, "mode": "box"},
        "path": "tuya_status"
    },
    "202": {
        "dpCode": "food_weight",
        "standardType": "ReadOnly",
        "properties": {"unit": "g", "max": 100, "min": 1, "scale": 1, "step": 1, "mode": "slider"},
        "path": "tuya_status",
    },
    "205": {
        "dpCode": "automatic_feed_portions",
        "standardType": "Integer",
        "properties": {"unit": "portions", "min": 1, "max": 255, "scale": 0, "step": 1, "mode": "box"},
        "path": "tuya_status",
    },
    "231": {
        "dpCode": "device_volume",
        "standardType": "Integer",
        # The device schema reports scale 0 here; treating it as 1 would show
        # 80% as 8%.
        "properties": {"unit": "%", "min": 1, "max": 100, "scale": 0, "step": 1, "mode": "slider"},
        "path": "tuya_status",
    },
    "233": {
        "dpCode": "pre_feed_snapshot", "standardType": "Boolean", "path": "tuya_status",
    },
    "255": {
        "dpCode": "feed_abnormal",
        "standardType": "ReadOnly",
        # A fault bitmask ("feeding abnormality"), so it carries no unit.
        "properties": {"max": 255, "min": 0, "scale": 0, "step": 1, "mode": "box"},
        "path": "tuya_status",
    },
}


def feed_dp_id(device) -> str:
    """Return the datapoint that dispenses food on this model."""
    # The mobile app uses DP 101 for PAW3300/feeder-essential and
    # DP 201 for the legacy feeder path.
    return "101" if device.product_ctn in {"PAW3300", "PAW3320"} else "201"
