"""Integration constants."""

DOMAIN = "waveshare_modbus_relay"

CONF_MODEL = "model"
CONF_SLAVE = "slave"
CONF_TRANSPORT = "transport"
CONF_SERIAL_PORT = "serial_port"
CONF_BAUDRATE = "baudrate"

TRANSPORT_SERIAL = "serial"
TRANSPORT_TCP = "tcp"
TRANSPORT_RTU_TCP = "rtu_tcp"
TRANSPORTS = (TRANSPORT_SERIAL, TRANSPORT_TCP, TRANSPORT_RTU_TCP)

BAUDRATES = (4800, 9600, 19200, 38400, 57600, 115200)
DEFAULT_BAUDRATE = 9600
DEFAULT_PORT = 502

OPT_INTERVAL = "interval"
# Inputs are often buttons or alarms: poll them often. One cycle is two short requests.
DEFAULT_INTERVAL = 2

# Control modes and firmware rarely change: re-read every N cycles and after writes.
SETTINGS_REFRESH_EVERY = 30

FAILURES_BEFORE_ISSUE = 5
ISSUE_NOT_RESPONDING = "not_responding"
ISSUE_REFUSED = "read_refused"

# Translation key of the control mode entities; the MQTT mirror leaves them local.
MODE_KEY = "mode"

SERVICE_PULSE = "pulse"
ATTR_DURATION = "duration"
