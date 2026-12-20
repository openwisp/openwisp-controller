from django.core.exceptions import ImproperlyConfigured

from ..config import settings as config_settings
from ..settings import get_setting

ESTIMATED_LOCATION_ENABLED = get_setting("ESTIMATED_LOCATION_ENABLED", False)
BSSID_ESTIMATED_LOCATION_ENABLED = get_setting(
    "BSSID_ESTIMATED_LOCATION_ENABLED", False
)
GOOGLE_GEOLOCATION_API_KEY = get_setting("GOOGLE_GEOLOCATION_API_KEY", "")

# Validate that WHOIS is enabled if estimated location is enabled
if ESTIMATED_LOCATION_ENABLED and not config_settings.WHOIS_ENABLED:
    raise ImproperlyConfigured(
        "OPENWISP_CONTROLLER_WHOIS_ENABLED must be set to True before "
        "setting OPENWISP_CONTROLLER_ESTIMATED_LOCATION_ENABLED to True."
    )

# Validate that the Google Geolocation API key is available when enabling
# BSSID estimated locations by default.
if BSSID_ESTIMATED_LOCATION_ENABLED and not GOOGLE_GEOLOCATION_API_KEY:
    raise ImproperlyConfigured(
        "OPENWISP_CONTROLLER_GOOGLE_GEOLOCATION_API_KEY must be set before "
        "setting OPENWISP_CONTROLLER_BSSID_ESTIMATED_LOCATION_ENABLED to True."
    )
