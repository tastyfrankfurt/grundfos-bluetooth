"""Constants for the Grundfos Bluetooth integration."""

DOMAIN = "grundfos_bluetooth"

# BLE Service UUIDs (from btsnoop analysis)
GRUNDFOS_SERVICE_UUID_1 = "9d41001835d6f4adad60e7bd8dc491c0"  # Custom service 1
GRUNDFOS_SERVICE_UUID_2 = "9d41001935d6f4adad60e7bd8dc491c0"  # Custom service 2

# Characteristic handles (from btsnoop analysis)
# Handle 0x0016 is the main communication characteristic
GRUNDFOS_CHAR_HANDLE = 0x0016

# Configuration
CONF_ADDRESS = "address"
CONF_NAME = "name"
CONF_SCAN_INTERVAL = "scan_interval"

# Default values
DEFAULT_NAME = "Grundfos Pump"
DEFAULT_SCAN_INTERVAL = 30  # seconds

# The Grundfos GO app sends a keep-alive about every 3 seconds. The pump only
# accepts a new connection after its Connect button is pressed, so we keep the
# link open and mirror that.
KEEP_ALIVE_INTERVAL = 3  # seconds

# hass.data key where the config flow parks the live connection it made
PENDING_DEVICES = "pending_devices"

# Device info patterns (from btsnoop)
# Model: SCALA1 3-45 1x230V 50Hz
# Serial pattern: 99530420
# Firmware pattern: 99545258V01.00.02.000001

# Maximum runtime limit offered in Home Assistant, in minutes. The pump's own
# range is not known; the Grundfos GO app was seen using 19, 20 and 45 min.
MAX_RUNTIME_MIN_MINUTES = 1
MAX_RUNTIME_MAX_MINUTES = 240

# After a change, read the pump again this many seconds later to confirm it
# took: Bluetooth replies can lag behind the write.
CONFIRM_REFRESH_DELAY = 5
