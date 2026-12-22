from django.utils.translation import gettext_lazy as _
from openwisp_notifications.types import register_notification_type
from swapper import load_model

from .bssid import is_bssid_scan_in_progress
from .service import EstimatedLocationService
from .utils import MESSAGE_MAP


def register_estimated_location_notification_types():
    """
    Register the notification types used by the Estimated Location module.
    This is necessary to ensure that the notifications are properly configured.
    """
    if not EstimatedLocationService.is_estimated_location_configured():
        return

    Device = load_model("config", "Device")
    Location = load_model("geo", "Location")

    register_notification_type(
        "estimated_location_info",
        {
            **MESSAGE_MAP["estimated_location_created"],
            "verbose_name": _("Estimated Location INFO"),
            "verb": _("created"),
            "email_subject": _("Estimated location created for {notification.target}"),
            "target_link": (
                "openwisp_controller.geo.estimated_location.utils"
                ".get_device_location_notification_target_url"
            ),
            "email_notification": False,
        },
        models=[Device, Location],
    )


def whois_fetched_handler(sender, whois, updated_fields, device=None, **kwargs):
    """
    Signal handler triggered when WHOIS details are fetched.
    """
    if (
        not updated_fields
        or not device
        or device.is_deactivated()
        or not EstimatedLocationService.check_estimated_location_enabled(
            device.organization_id
        )
    ):
        return
    estimated_location_service = EstimatedLocationService(device)
    force_bssid = "modified" in updated_fields and (
        estimated_location_service.is_bssid_estimated_location_enabled
    )
    # The estimated location task should not run if an old record is updated
    # and location related fields are not updated, unless the update is a
    # WHOIS refresh that should also trigger a BSSID rescan.
    device_location = getattr(device, "devicelocation", None)
    if (
        not force_bssid
        and device_location
        and device_location.location
        and updated_fields
        and not any(
            i in updated_fields for i in ["isp", "asn", "address", "coordinates"]
        )
    ):
        return
    estimated_location_service.trigger_estimated_location_task(
        whois.ip_address, force_bssid=force_bssid
    )


def whois_lookup_skipped_handler(sender, device, **kwargs):
    """
    Handler for skipped WHOIS lookups. If estimated location is enabled for
    the device's organization, trigger an estimated location task.
    """
    # Skip deactivated devices: there is no value in estimating a location for
    # a device that is no longer managed.
    if (
        device.is_deactivated()
        or not EstimatedLocationService.check_estimated_location_enabled(
            device.organization_id
        )
    ):
        return
    estimated_location_service = EstimatedLocationService(device)
    estimated_location_service.trigger_estimated_location_task(device.last_ip)


def device_last_ip_changed_handler(sender, instance, creating=False, **kwargs):
    """Trigger BSSID geolocation when a device IP changes."""
    service = EstimatedLocationService(instance)
    if instance.is_deactivated() or not service.is_bssid_estimated_location_enabled:
        return
    if not creating:
        service.reset_bssid_estimated_location()
    service.trigger_bssid_location_task(notify=True)


def is_working_changed_handler(sender, instance, is_working, **kwargs):
    """Trigger BSSID geolocation when a device connection starts working."""
    if not is_working:
        return
    device = instance.device
    if device.is_deactivated():
        return
    service = EstimatedLocationService(device)
    if not service.is_bssid_estimated_location_enabled:
        return
    if is_bssid_scan_in_progress(device.pk):
        return
    if not service.should_attempt_bssid():
        return
    service.trigger_bssid_location_task()
