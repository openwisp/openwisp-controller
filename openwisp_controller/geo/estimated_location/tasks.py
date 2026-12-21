import logging
import socket

import paramiko
from celery import current_app, shared_task
from django.db import transaction
from swapper import load_model

from openwisp_controller.config.whois.service import WHOISService
from openwisp_controller.connection.connectors.exceptions import (
    CommandFailedException,
    CommandTimeoutException,
    WifiScanError,
)
from openwisp_controller.connection.exceptions import NoWorkingDeviceConnectionError

from .bssid import bssid_scan_lock, geolocate_access_points, scan_bssid_access_points
from .service import EstimatedLocationService

logger = logging.getLogger(__name__)

BSSID_SCAN_ERRORS = (
    CommandFailedException,
    CommandTimeoutException,
    NoWorkingDeviceConnectionError,
    WifiScanError,
    OSError,
    socket.timeout,
    paramiko.SSHException,
    EOFError,
)
BSSID_MAX_RETRIES = 10

# Celery tasks validate queued work and coordinate transactions.
# Keep estimated-location decisions in EstimatedLocationService.


def _schedule_bssid_retry(device_pk, force=False, notify=None, retry_count=1):
    try:
        current_app.send_task(
            "bssid_estimated_location_task",
            kwargs={
                "device_pk": device_pk,
                "force": force,
                "notify": notify,
                "retry_count": retry_count,
            },
            countdown=60 * (2 ** (retry_count - 1)),
        )
    except Exception as error:
        logger.error(
            "Failed to enqueue BSSID estimated location retry for device %s: %s",
            device_pk,
            error,
        )


def _scan_and_geolocate(device):
    access_points = scan_bssid_access_points(device)
    if not access_points:
        logger.info("No usable BSSIDs found for device %s", device.pk)
        return None
    coordinates = geolocate_access_points(access_points)
    if not coordinates:
        logger.warning(
            "Unable to estimate location from BSSIDs for device %s", device.pk
        )
    return coordinates


@shared_task(name="whois_estimated_location_task")
def manage_estimated_locations(device_pk, ip_address, force_bssid=False):
    """Update a device's estimated location from BSSID and current WHOIS data."""
    Device = load_model("config", "Device")
    WHOISInfo = load_model("config", "WHOISInfo")
    normalize_ip = WHOISService.normalize_ip_address
    ip_address = normalize_ip(ip_address)
    try:
        with transaction.atomic():
            # DeviceLocation and Location are optional, so lock only the Device row.
            # (PostgreSQL cannot lock nullable joined rows).
            device = (
                Device.objects.select_for_update(of=("self",))
                .select_related("devicelocation__location")
                .get(pk=device_pk)
            )
            if device.is_deactivated() or normalize_ip(device.last_ip) != ip_address:
                logger.info(
                    f"Device {device_pk} no longer needs estimated location "
                    f"for {ip_address}"
                )
                return
            service = EstimatedLocationService(device)
            bssid_enabled = service.check_bssid_estimated_location_enabled(
                device.organization_id
            )
            geoip_enabled = service.check_whois_estimated_location_enabled(
                device.organization_id
            )
            if not (bssid_enabled or geoip_enabled):
                return
            device_location = getattr(device, "devicelocation", None)
            current_location = (
                device_location.location if device_location is not None else None
            )
            if (
                bssid_enabled
                and not force_bssid
                and device_location
                and device_location.bssid_estimated
                and current_location
                and current_location.is_estimated
            ):
                return
            attempt_bssid = bssid_enabled and service.should_attempt_bssid(force_bssid)
            if not attempt_bssid:
                if not geoip_enabled:
                    return
                whois_obj = WHOISInfo.objects.filter(ip_address=ip_address).first()
                service.update_from_whois(ip_address, whois_obj)
                return
            scan_ip = device.last_ip
        # Perform network requests outside the transaction and row lock.
        with bssid_scan_lock(device.pk) as scan_acquired:
            if scan_acquired:
                try:
                    coordinates = _scan_and_geolocate(device)
                except BSSID_SCAN_ERRORS as error:
                    logger.warning(
                        "BSSID scan failed for device %s: %s", device.pk, error
                    )
                    _schedule_bssid_retry(
                        device.pk,
                        force=force_bssid,
                        retry_count=1,
                    )
                    coordinates = None
                else:
                    if coordinates:
                        EstimatedLocationService(device).update_from_bssid(
                            coordinates, force=force_bssid, scan_ip=scan_ip
                        )
                        return
            else:
                logger.info("BSSID scan already in progress for device %s", device.pk)
                coordinates = None
        if not geoip_enabled:
            return
        with transaction.atomic():
            device = (
                Device.objects.select_for_update(of=("self",))
                .select_related("devicelocation__location")
                .get(pk=device_pk)
            )
            if device.is_deactivated() or normalize_ip(device.last_ip) != ip_address:
                logger.info(
                    f"Device {device_pk} no longer needs estimated location "
                    f"for {ip_address}"
                )
                return
            service = EstimatedLocationService(device)
            if not service.check_whois_estimated_location_enabled(
                device.organization_id
            ):
                return
            device_location = getattr(device, "devicelocation", None)
            if (
                bssid_enabled
                and not force_bssid
                and device_location
                and device_location.bssid_estimated
                and device_location.location
                and device_location.location.is_estimated
            ):
                return
            if bssid_enabled:
                service.reset_bssid_estimated_location()
            whois_obj = WHOISInfo.objects.filter(ip_address=ip_address).first()
            service.update_from_whois(ip_address, whois_obj)
    except Device.DoesNotExist:
        logger.warning(
            f"Device {device_pk} not found, skipping manage_estimated_locations"
        )


@shared_task(
    bind=True,
    name="bssid_estimated_location_task",
    max_retries=BSSID_MAX_RETRIES,
)
def manage_bssid_estimated_location(
    self, device_pk, notify=None, force=False, retry_count=0
):
    """Update a device's estimated location using nearby BSSIDs."""
    Device = load_model("config", "Device")
    device = (
        Device.objects.select_related("devicelocation__location")
        .filter(pk=device_pk)
        .first()
    )
    if not device:
        logger.warning(
            "Device %s not found, skipping BSSID estimated location", device_pk
        )
        return
    if device.is_deactivated():
        return
    service = EstimatedLocationService(device)
    if not service.should_attempt_bssid(force):
        return
    scan_ip = device.last_ip
    with bssid_scan_lock(device.pk) as scan_acquired:
        if not scan_acquired:
            logger.info("BSSID scan already in progress for device %s", device.pk)
            return
        try:
            coordinates = _scan_and_geolocate(device)
        except BSSID_SCAN_ERRORS as error:
            retry_index = retry_count + self.request.retries
            if retry_index < self.max_retries:
                raise self.retry(exc=error, countdown=60 * (2**retry_index))
            logger.error(
                "BSSID scan failed for device %s after %s retries: %s",
                device.pk,
                retry_index,
                error,
            )
            return
    if not coordinates:
        return
    service.update_from_bssid(coordinates, notify=notify, force=force, scan_ip=scan_ip)
