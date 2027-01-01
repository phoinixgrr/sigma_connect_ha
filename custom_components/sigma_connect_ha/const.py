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
CONF_TCP_UPDATE_INTERVAL = "tcp_update_interval"
DEFAULT_TCP_UPDATE_INTERVAL = 0.5   # seconds between polls over native TCP
# Zone names, battery and mains power: start-up, then every 5 minutes. Each web read closes
# the TCP session, and on some panels the TCP login after it fails (a gap), so not more often.
TCP_WEB_REFRESH = 300.0
# With a PIN per partition, how long the TCP session stays with one PIN. Each switch is a new
# login, and some panels now and then don't answer one.
TCP_PARTITION_HOLD = 10.0
TCP_WEB_RETRY = 60.0                # after a failed web read
TCP_STATS_RULES = 2                 # raise when gaps are counted or handled differently: they start over
TCP_ACTION_TIMEOUT = 15.0           # how long to wait for the panel to confirm a command
