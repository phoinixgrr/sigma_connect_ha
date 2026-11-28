# File: custom_components/sigma_connect_ha/const.py

DOMAIN = "sigma_connect_ha"

# Config keys for advanced settings
CONF_PIN = "pin"
CONF_UPDATE_INTERVAL = "update_interval"
CONF_RETRY_TOTAL = "retry_total"
CONF_RETRY_BACKOFF_FACTOR = "retry_backoff_factor"
CONF_RETRY_ATTEMPTS_FOR_HTML = "retry_attempts_for_html"
CONF_MAX_TOTAL_ATTEMPTS = "max_total_attempts"
CONF_MAX_ACTION_ATTEMPTS = "max_action_attempts"
CONF_MAX_CONSECUTIVE_FAILURES = "max_consecutive_failures"
CONF_ENABLE_ANALYTICS = "enable_analytics"


# Default values for advanced settings
DEFAULT_UPDATE_INTERVAL = 10.0          # seconds between polling updates
DEFAULT_RETRY_TOTAL = 5                 # HTTP retry attempts on network errors
DEFAULT_RETRY_BACKOFF_FACTOR = 0.5      # Exponential backoff multiplier for HTTP retries
DEFAULT_RETRY_ATTEMPTS_FOR_HTML = 3     # Retries when parsing HTML fails
DEFAULT_MAX_TOTAL_ATTEMPTS = 3          # Coordinator fetch retry attempts
DEFAULT_MAX_ACTION_ATTEMPTS = 5         # Attempts for arm/disarm/stay actions
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3    # Number of consecutive polling failures before marking data unavailable
DEFAULT_ENABLE_ANALYTICS = True

CONF_PARTITION_2_PIN = "partition_2_pin"
MIN_PARTITION_UPDATE_INTERVAL = 60.0

# Native TCP (port 5052), single-PIN entries only. See docs/tcp-protocol.md.
CONF_TRANSPORT = "transport"
TRANSPORT_HTTP = "http"
TRANSPORT_TCP = "tcp"
DEFAULT_TRANSPORT = TRANSPORT_HTTP
DEFAULT_TCP_UPDATE_INTERVAL = 2.0   # used while TCP works and the interval is left at its default
TCP_WEB_REFRESH = 60.0              # battery and mains power still come from the web interface
TCP_STATE_CHECK_GAP = 60.0          # minimum time between web checks of an unknown state byte
TCP_RETRY_MIN = 30.0                # after a TCP failure, use the web interface this long first
TCP_RETRY_MAX = 600.0
TCP_ACTION_TIMEOUT = 15.0           # how long to wait for the panel to confirm a command
