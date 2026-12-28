"""Constants for the Marstek Local API integration."""
from typing import Final

DOMAIN: Final = "marstek_local_api"

# Configuration keys
CONF_PORT: Final = "port"
CONF_DEVICES: Final = "devices"  # list of batteries of a multi-battery entry

# Default values
DEFAULT_PORT: Final = 30000
DEFAULT_SCAN_INTERVAL: Final = 60  # Base interval in seconds
DEFAULT_REQUEST_DELAY: Final = 2.0  # Minimum seconds between two consecutive
                                    # UDP commands sent to the same battery.
                                    # Higher values reduce burst pressure on
                                    # the firmware's UDP stack (which is shared
                                    # with the CT/EM channel on some units).
                                    # Compromise between aggressive (1s, may
                                    # cause CT drops) and very safe (5s).
DEFAULT_MAX_FAILURES: Final = 3     # Consecutive failures before a client is
                                    # marked unavailable. Prevents hammering
                                    # an already-struggling battery.
DEFAULT_POLL_MODE: Final = True     # Whether to poll ES.GetMode in the medium
                                    # tier. Disabling helps when ES.GetMode
                                    # appears to correlate with device resets
                                    # on certain firmware versions (notably
                                    # reports against Venus V148). Cost when
                                    # disabled: operating_mode sensor stops
                                    # refreshing (stays on last known value or
                                    # becomes unknown via staleness check).
DEFAULT_POLL_EM: Final = True       # Whether to poll EM.GetStatus in the
                                    # medium tier. If you feed the battery
                                    # CT data from a separate Shelly Pro 3EM
                                    # virtual instance (which you already
                                    # have in HA via the real Shelly), this
                                    # poll is redundant and can be disabled
                                    # to further reduce UDP pressure. Cost
                                    # when disabled: ct_phase_*_power and
                                    # ct_total_power sensors stop refreshing.
MAX_MSG_ID: Final = 65536           # 16-bit wrap for message IDs (Venus E
                                    # firmware V139+ uses 16-bit IDs). ID 0 is
                                    # reserved for discovery and never used
                                    # for commands.
DISCOVERY_TIMEOUT: Final = 9  # Discovery window in seconds
DISCOVERY_BROADCAST_INTERVAL: Final = 2  # Broadcast every 2 seconds during discovery

# Polling tiers (in multiples of the scan interval, scheduled by elapsed time)
UPDATE_INTERVAL_FAST: Final = 1  # ES
UPDATE_INTERVAL_MEDIUM: Final = 5  # EM, PV, Mode
UPDATE_INTERVAL_SLOW: Final = 30  # Battery status, device, WiFi, BLE
# Shortest period of these tiers (seconds): a short scan interval refreshes
# ES.GetStatus only, never the requests suspected of freezing the battery.
MIN_PERIOD_MEDIUM: Final = 600
MIN_PERIOD_SLOW: Final = 3600

# A value is shown as unknown once its category missed this many polls in a
# row (measured from the real cycle length of its tier).
STALENESS_MISSED_POLLS: Final = 2

# Persistence of energy counters (system totals survive restarts)
STORAGE_VERSION: Final = 1
STORAGE_SAVE_DELAY: Final = 60  # seconds

# Communication timeouts. Measured on 19/12/2026 (2 019 answers): 97 % in
# less than 0.5 s, 3 % between 1 and 4 s, some later. A command waits in
# windows ("attempts"); inside a window the same frame (same message id) is
# sent again every RESEND_INTERVAL seconds until the first answer, so a lost
# datagram costs 2 s instead of a whole window. A late answer to an earlier
# frame is accepted (same id), duplicates are ignored. Reads are repeated at
# the next cycle: one window. A mode change (write) must not be lost: two
# long windows. The first poll of a battery uses one short window.
RESEND_INTERVAL: Final = 2  # Seconds between two frames to a battery
COMMAND_TIMEOUT: Final = 6  # Window of a read (frames at 0, 2, 4 s)
COMMAND_MAX_ATTEMPTS: Final = 1  # Windows of a read
FIRST_POLL_TIMEOUT: Final = 5  # Window of a read until the battery answers once
WRITE_COMMAND_TIMEOUT: Final = 12  # Window of ES.SetMode (frames every 2 s)
WRITE_COMMAND_MAX_ATTEMPTS: Final = 2  # Windows of ES.SetMode
# A mode change is given up this long after the call, waiting for a running
# read included: callers often wait 30 s, and an order they believe lost must
# not be applied later.
WRITE_COMMAND_GIVE_UP: Final = 27
# Circuit breaker open or probing (battery not answering): a mode change is
# one 12 s window with a frame every 4 s, so a controller commanding every
# minute does not send bursts to a battery that does not answer.
RESEND_INTERVAL_DEGRADED: Final = 4
COMMAND_BACKOFF_BASE: Final = 1.5  # Base delay for command retry backoff
COMMAND_BACKOFF_FACTOR: Final = 2.0  # Multiplier for successive backoff delays
COMMAND_BACKOFF_MAX: Final = 12.0  # Upper bound on backoff delay
COMMAND_BACKOFF_JITTER: Final = 0.4  # Additional random jitter for backoff

# API Methods
METHOD_GET_DEVICE: Final = "Marstek.GetDevice"
METHOD_WIFI_STATUS: Final = "Wifi.GetStatus"
METHOD_BLE_STATUS: Final = "BLE.GetStatus"
METHOD_BATTERY_STATUS: Final = "Bat.GetStatus"
METHOD_PV_STATUS: Final = "PV.GetStatus"
METHOD_ES_STATUS: Final = "ES.GetStatus"
METHOD_ES_MODE: Final = "ES.GetMode"
METHOD_ES_SET_MODE: Final = "ES.SetMode"
METHOD_EM_STATUS: Final = "EM.GetStatus"

# All API methods for compatibility tracking
ALL_API_METHODS: Final = [
    METHOD_GET_DEVICE,
    METHOD_WIFI_STATUS,
    METHOD_BLE_STATUS,
    METHOD_BATTERY_STATUS,
    METHOD_PV_STATUS,
    METHOD_ES_STATUS,
    METHOD_ES_MODE,
    METHOD_EM_STATUS,
]

# JSON-RPC Error Codes (from API spec)
ERROR_METHOD_NOT_FOUND: Final = -32601

# Operating modes
MODE_AUTO: Final = "Auto"
MODE_AI: Final = "AI"
MODE_MANUAL: Final = "Manual"
MODE_PASSIVE: Final = "Passive"

# Fired when a mode read differs from the previously read mode.
EVENT_MODE_CHANGED: Final = f"{DOMAIN}_mode_changed"
# A mode change seen within this many seconds of the matching accepted
# command is attributed to Home Assistant.
MODE_COMMAND_WINDOW: Final = 120
# The measured grid power is compared with a Passive command once the command
# is older than this (seconds): time for the battery to reach the power.
PASSIVE_CHECK_MIN_AGE: Final = 30
# Below this grid power (W) a battery is not following a charge or discharge
# command; above it, it is not following a 0 W command.
PASSIVE_CHECK_POWER_W: Final = 50

# Battery states
BATTERY_STATE_IDLE: Final = "idle"
BATTERY_STATE_CHARGING: Final = "charging"
BATTERY_STATE_DISCHARGING: Final = "discharging"

# Bluetooth states
BLE_STATE_CONNECT: Final = "connect"

# CT states
CT_STATE_CONNECTED: Final = 1

# Services
SERVICE_REQUEST_SYNC: Final = "request_data_sync"
SERVICE_SET_MANUAL_SCHEDULE: Final = "set_manual_schedule"
SERVICE_SET_MANUAL_SCHEDULES: Final = "set_manual_schedules"
SERVICE_CLEAR_MANUAL_SCHEDULES: Final = "clear_manual_schedules"
SERVICE_SET_PASSIVE_MODE: Final = "set_passive_mode"

# Schedule configuration
WEEKDAY_MAP: Final = {
    "mon": 1,   # 0000001
    "tue": 2,   # 0000010
    "wed": 4,   # 0000100
    "thu": 8,   # 0001000
    "fri": 16,  # 0010000
    "sat": 32,  # 0100000
    "sun": 64,  # 1000000
}
MAX_SCHEDULE_SLOTS: Final = 10  # Venus C/E supports slots 0-9