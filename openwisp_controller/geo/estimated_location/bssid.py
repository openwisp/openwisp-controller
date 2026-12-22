import logging
from contextlib import contextmanager

import requests
from django.contrib.gis.geos import Point
from django.core.cache import cache
from swapper import load_model

from openwisp_controller.connection import settings as connection_settings
from openwisp_controller.connection.exceptions import NoWorkingDeviceConnectionError
from openwisp_utils.utils import retryable_request

from .. import settings as geo_settings

logger = logging.getLogger(__name__)

GOOGLE_GEOLOCATION_URL = "https://www.googleapis.com/geolocation/v1/geolocate"
MIN_BSSIDS = 3
MAX_BSSIDS = 10
API_MAX_RETRIES = 10
BSSID_SCAN_LOCK_TIMEOUT = 60 * 30


def get_bssid_scan_lock_key(device_pk):
    return f"bssid_estimated_location_scan:{device_pk}"


def is_bssid_scan_in_progress(device_pk):
    return bool(cache.get(get_bssid_scan_lock_key(device_pk)))


@contextmanager
def bssid_scan_lock(device_pk):
    lock_key = get_bssid_scan_lock_key(device_pk)
    acquired = cache.add(lock_key, True, timeout=BSSID_SCAN_LOCK_TIMEOUT)
    try:
        yield acquired
    finally:
        if acquired:
            cache.delete(lock_key)


def get_openwrt_update_strategy():
    return connection_settings.CONFIG_UPDATE_MAPPING.get("netjsonconfig.OpenWrt")


def get_openwrt_connection(device):
    """Return a working OpenWrt connection, or ``None`` if not configured."""
    DeviceConnection = load_model("connection", "DeviceConnection")
    update_strategy = get_openwrt_update_strategy()
    if not update_strategy:
        return None
    try:
        return DeviceConnection.get_working_connection(
            device, update_strategy=update_strategy
        )
    except NoWorkingDeviceConnectionError as error:
        if error.connection is None:
            logger.info(
                "No OpenWrt device connection configured for device %s", device.pk
            )
            return None
        raise


def scan_bssid_access_points(device):
    """Scan nearby BSSIDs through the device's OpenWrt connector."""
    connection = get_openwrt_connection(device)
    if connection is None:
        return []
    try:
        connector = connection.connector_instance
        if not getattr(connector, "supports_bssid_scan", False):
            logger.info(
                "Connector for device %s does not support BSSID scanning", device.pk
            )
            return []
        return connector.scan_bssids(max_results=MAX_BSSIDS)
    finally:
        connection.disconnect()


def geolocate_access_points(access_points):
    """Return coordinates for the strongest access points from Google."""
    if len(access_points) < MIN_BSSIDS or not geo_settings.GOOGLE_GEOLOCATION_API_KEY:
        return None
    wifi_access_points = []
    for access_point in access_points[:MAX_BSSIDS]:
        data = {"macAddress": access_point["bssid"]}
        if access_point.get("signal") is not None:
            data["signalStrength"] = access_point["signal"]
        if access_point.get("channel") is not None:
            data["channel"] = access_point["channel"]
        wifi_access_points.append(data)
    payload = {
        "considerIp": False,
        "wifiAccessPoints": wifi_access_points,
    }
    try:
        response = retryable_request(
            "post",
            url=GOOGLE_GEOLOCATION_URL,
            params={"key": geo_settings.GOOGLE_GEOLOCATION_API_KEY},
            json=payload,
            timeout=(4, 8),
            max_retries=API_MAX_RETRIES,
            backoff_factor=1,
            backoff_jitter=0,
        )
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as error:
        logger.warning(
            "Google Geolocation API request failed for device (%s)",
            type(error).__name__,
        )
        return None
    except ValueError:
        logger.warning("Google Geolocation API returned invalid JSON")
        return None
    location = data.get("location") if isinstance(data, dict) else None
    if not isinstance(location, dict):
        return None
    try:
        latitude = float(location["lat"])
        longitude = float(location["lng"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    return Point(longitude, latitude, srid=4326)
