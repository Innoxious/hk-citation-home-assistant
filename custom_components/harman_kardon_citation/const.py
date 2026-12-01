"""Constants for the Harman Kardon Citation integration."""

from datetime import timedelta

DOMAIN = "harman_kardon_citation"

DEFAULT_PORT = 80
DEFAULT_SCAN_INTERVAL = timedelta(seconds=60)
DEFAULT_TIMEOUT = 5

PATH_DEVICE_NAME = "settings:/deviceName"
PATH_MODEL_NAME = "settings:/system/modelName"
PATH_SERIAL_NUMBER = "settings:/system/serialNumber"
PATH_PRIMARY_MAC = "settings:/system/primaryMacAddress"
PATH_SOFTWARE_VERSION = "settings:/version"
PATH_TIMEZONE = "settings:/timezone"

PATH_PLAYER_DATA = "player:player/data"
PATH_PLAYER_CONTROL = "player:player/control"
PATH_VOLUME = "player:volume"
PATH_MUTE = "settings:/mediaPlayer/mute"
PATH_LOCAL_SOURCE = "citation:streamAudioSource"
PATH_NEXT_SOURCE = "citation:nextSource"
PATH_STANDBY = "powermanager:goNetworkStandby"

PATH_DISPLAY_BRIGHTNESS = "settings:/ui/displayBrightness"
PATH_TIME_FORMAT_24 = "settings:/timeManager/timeFormat24"
PATH_MAX_VOLUME = "settings:/mediaPlayer/maxVolume"
PATH_MAX_BOOT_VOLUME = "settings:/mediaPlayer/maxBootVolume"
PATH_MICROPHONE_MUTE = "settings:/mediaPlayer/micMute"

PATH_DAB_ALARM = "settings:/citation/dabAlarmEnabled"
PATH_ALERTS_CONTAINER = "settings:/alerts"
PATH_ALERTS = "settings:/alerts/data"
PATH_ALERTS_MINIMUM_VOLUME = "settings:/alerts/minimumVolume"
PATH_ALERTS_SNOOZE_TIME = "settings:/alerts/snoozeTime"
PATH_BLUETOOTH_STATE = "bluetooth:state"
PATH_CONNECTED_SOURCES = "settings:/sound/connected"

CAST_PORT = 8443
CAST_SETUP_ENDPOINT = "/setup/eureka_info"

SOURCE_NAMES = {
    "aux": "Aux",
    "dab": "DAB",
    "hdmi1": "HDMI 1",
    "hdmi2": "HDMI 2",
    "hdmi3": "HDMI 3",
    "hdmi4": "HDMI 4",
    "hdmiarc": "HDMI ARC",
    "optical": "Optical",
    "bluetooth": "Bluetooth",
    "airplay": "AirPlay",
    "googlecast": "Google Cast",
    "spotify": "Spotify",
}
