import logging

from celery import current_app
from django.core.cache import cache
from django.db import transaction
from swapper import load_model

from openwisp_controller.config import settings as config_app_settings
from openwisp_controller.config.whois.service import WHOISService

from .. import settings as geo_settings
from .utils import (
    get_location_defaults_from_bssid,
    get_location_defaults_from_whois,
    send_estimated_location_notification,
)

logger = logging.getLogger(__name__)

# Sentinel that lets callers distinguish "no scan_ip captured" from a captured
# None (a device whose last_ip was unset when the scan started).
_UNSET = object()


class EstimatedLocationService:
    def __init__(self, device):
        self.device = device

    @staticmethod
    def _get_org_geo_settings(org_id):
        OrganizationGeoSettings = load_model("geo", "OrganizationGeoSettings")
        cache_key = EstimatedLocationService.get_cache_key(org_id)
        org_settings = cache.get(cache_key)
        if org_settings is None:
            try:
                org_settings = OrganizationGeoSettings.objects.get(
                    organization_id=org_id
                )
            except OrganizationGeoSettings.DoesNotExist:
                # Cache a sentinel object (empty settings instance) so subsequent
                # calls do not hit the database repeatedly.
                org_settings = OrganizationGeoSettings(organization_id=org_id)
            cache.set(cache_key, org_settings, timeout=24 * 7 * 3600)
        return org_settings

    @staticmethod
    def check_whois_estimated_location_enabled(org_id):
        """
        Return whether WHOIS-based estimated location is enabled for the
        given organization.
        """
        if not org_id or not config_app_settings.WHOIS_CONFIGURED:
            return False
        return EstimatedLocationService._get_org_geo_settings(
            org_id
        ).estimated_location_enabled

    @staticmethod
    def check_bssid_estimated_location_enabled(org_id):
        """
        Return whether BSSID-based estimated location is enabled for the
        given organization.
        """
        if not org_id or not geo_settings.GOOGLE_GEOLOCATION_API_KEY:
            return False
        return EstimatedLocationService._get_org_geo_settings(
            org_id
        ).bssid_estimated_location_enabled

    @staticmethod
    def check_estimated_location_enabled(org_id):
        """
        Return whether any estimated location feature is enabled for the
        given organization.
        """
        return EstimatedLocationService.check_whois_estimated_location_enabled(
            org_id
        ) or EstimatedLocationService.check_bssid_estimated_location_enabled(org_id)

    @staticmethod
    def is_bssid_estimated_location_configured():
        return bool(geo_settings.GOOGLE_GEOLOCATION_API_KEY)

    @staticmethod
    def is_estimated_location_configured():
        return bool(
            config_app_settings.WHOIS_CONFIGURED
            or geo_settings.GOOGLE_GEOLOCATION_API_KEY
        )

    @staticmethod
    def get_cache_key(org_id):
        """Return cache key used for caching OrganizationGeoSettings."""
        return f"organization_geo_{org_id}"

    @classmethod
    def invalidate_org_settings_cache(cls, instance, **kwargs):
        """
        Invalidate the cache for Organization geo settings on update/delete of
        OrganizationGeoSettings instance.
        """
        cache.delete(cls.get_cache_key(instance.organization_id))

    def trigger_estimated_location_task(self, ip_address, force_bssid=False):
        # Do not re-derive estimated location for deactivated devices.
        if self.device.is_deactivated():
            return

        def _send():
            try:
                kwargs = {"device_pk": self.device.pk, "ip_address": ip_address}
                if force_bssid:
                    kwargs["force_bssid"] = True
                current_app.send_task(
                    "whois_estimated_location_task",
                    kwargs=kwargs,
                )
            except Exception as e:
                logger.error(
                    "Failed to enqueue estimated location task for device %s ip %s: %s",
                    self.device.pk,
                    ip_address,
                    e,
                )

        transaction.on_commit(_send)

    @property
    def is_estimated_location_enabled(self):
        return self.check_estimated_location_enabled(self.device.organization_id)

    @property
    def is_bssid_estimated_location_enabled(self):
        return self.check_bssid_estimated_location_enabled(self.device.organization_id)

    def trigger_bssid_location_task(self, notify=None):
        if self.device.is_deactivated():
            return
        kwargs = {"device_pk": self.device.pk}
        if notify is not None:
            kwargs["notify"] = notify

        def _send():
            try:
                current_app.send_task(
                    "bssid_estimated_location_task",
                    kwargs=kwargs,
                )
            except Exception as e:
                logger.error(
                    "Failed to enqueue BSSID estimated location task for device %s: %s",
                    self.device.pk,
                    e,
                )

        transaction.on_commit(_send)

    def should_attempt_bssid(self, force=False):
        if self.device.is_deactivated():
            return False
        if not self.is_bssid_estimated_location_enabled:
            return False
        device_location = getattr(self.device, "devicelocation", None)
        current_location = (
            device_location.location if device_location is not None else None
        )
        if current_location and not current_location.is_estimated:
            return False
        if (
            not force
            and device_location
            and device_location.bssid_estimated
            and current_location
            and current_location.is_estimated
        ):
            return False
        return True

    def should_defer_to_whois(self):
        if not config_app_settings.WHOIS_CONFIGURED:
            return False
        if not WHOISService.is_valid_public_ip_address(self.device.last_ip):
            return False
        return self.device.whois_service.is_whois_enabled

    def reset_bssid_estimated_location(self):
        DeviceLocation = load_model("geo", "DeviceLocation")
        DeviceLocation.objects.filter(
            content_object_id=self.device.pk, bssid_estimated=True
        ).update(bssid_estimated=False)

    def update_from_bssid(self, coordinates, notify=None, force=False, scan_ip=_UNSET):
        """Create, update, or share an estimated location from BSSID data."""
        if not coordinates or self.device.is_deactivated():
            return False
        if not self.is_bssid_estimated_location_enabled:
            return False
        Device = load_model("config", "Device")
        DeviceLocation = load_model("geo", "DeviceLocation")
        Location = load_model("geo", "Location")
        with transaction.atomic():
            device = (
                Device.objects.select_for_update(of=("self",))
                .select_related("devicelocation__location")
                .get(pk=self.device.pk)
            )
            if scan_ip is not _UNSET and device.last_ip != scan_ip:
                logger.info(
                    "Device %s IP changed during BSSID scan, discarding result.",
                    device.pk,
                )
                return False
            if (
                device.is_deactivated()
                or not self.check_bssid_estimated_location_enabled(
                    device.organization_id
                )
            ):
                return False
            device_location = getattr(device, "devicelocation", None)
            if device_location is not None and device_location.location_id:
                # Lock the Location row so a concurrent manual edit cannot
                # interleave between the estimated check and the write below.
                current_location = Location.objects.select_for_update().get(
                    pk=device_location.location_id
                )
            else:
                current_location = None
            if current_location and not current_location.is_estimated:
                logger.info(
                    "Non Estimated location already set for %s. "
                    "BSSID estimated location skipped.",
                    device.pk,
                )
                return False
            if (
                not force
                and device_location
                and device_location.bssid_estimated
                and current_location
                and current_location.is_estimated
            ):
                return False
            existing_location = current_location
            location_changed = False
            if WHOISService.is_valid_public_ip_address(device.last_ip):
                shared_location, multiple_locations = self._find_shared_location(device)
                if multiple_locations:
                    send_estimated_location_notification(
                        device=device, notify_type="estimated_location_error"
                    )
                    logger.error(
                        "Multiple devices with locations found with same "
                        "last_ip %s. Please resolve the conflict manually.",
                        device.last_ip,
                    )
                    return False
                if shared_location is not None:
                    existing_location = shared_location
            if existing_location is not None and (
                current_location is None or existing_location.pk != current_location.pk
            ):
                # Lock a peer's shared location too before checking/writing it.
                existing_location = Location.objects.select_for_update().get(
                    pk=existing_location.pk
                )
            notify_type = None
            create_new = existing_location is None
            if existing_location and not existing_location.is_estimated:
                # Attach the device to a peer's shared manual location, even
                # when that replaces an estimated location.
                if current_location is None or current_location.is_estimated:
                    if device_location is None:
                        device_location = DeviceLocation(content_object=device)
                    device_location.location = existing_location
                    device_location.bssid_estimated = False
                    device_location.full_clean()
                    device_location.save()
                    if (
                        current_location is not None
                        and not Device.objects.filter(
                            devicelocation__location_id=current_location.pk
                        )
                        .exclude(pk=device.pk)
                        .exists()
                    ):
                        current_location.delete()
                return False
            if existing_location and existing_location.is_estimated:
                # Detach the device when other devices still use this location
                # from a different IP: updating it in place would move them too.
                if (
                    Device.objects.filter(
                        devicelocation__location_id=existing_location.pk
                    )
                    .exclude(pk=device.pk)
                    .exclude(last_ip=device.last_ip)
                    .exists()
                ):
                    create_new = True
                else:
                    if existing_location.geometry != coordinates:
                        existing_location.geometry = coordinates
                        existing_location.full_clean()
                        existing_location.save(
                            update_fields=["geometry"], _set_estimated=True
                        )
                        location_changed = True
                    result_location = existing_location
                    if current_location is None or location_changed:
                        notify_type = "estimated_location_updated"
            if create_new:
                defaults = get_location_defaults_from_bssid(device, coordinates)
                result_location = Location(
                    **defaults,
                    organization_id=device.organization_id,
                    is_estimated=True,
                )
                result_location.full_clean()
                result_location.save(_set_estimated=True)
                notify_type = "estimated_location_created"
            if device_location is None:
                device_location = DeviceLocation(content_object=device)
            device_location.location = result_location
            device_location.bssid_estimated = True
            device_location.full_clean()
            device_location.save()
            if (
                current_location is not None
                and current_location.pk != result_location.pk
                and not Device.objects.filter(
                    devicelocation__location_id=current_location.pk
                )
                .exclude(pk=device.pk)
                .exists()
            ):
                current_location.delete()
            if notify is None:
                notify = current_location is None
            if notify and notify_type:
                send_estimated_location_notification(
                    device=device,
                    notify_type=f"{notify_type}_bssid",
                    actor=result_location,
                )
            return True

    def _find_shared_location(self, device):
        Device = load_model("config", "Device")
        Location = load_model("geo", "Location")
        location_ids = list(
            Device.objects.filter(
                organization_id=device.organization_id,
                _is_deactivated=False,
                last_ip=device.last_ip,
                devicelocation__location__isnull=False,
            )
            .exclude(pk=device.pk)
            .values_list("devicelocation__location_id", flat=True)
            .distinct()[:2]
        )
        if len(location_ids) > 1:
            return None, True
        if location_ids:
            return Location.objects.get(pk=location_ids[0]), False
        return None, False

    def update_from_whois(self, ip_address, whois):
        """Create, update, or share an estimated location from WHOIS data."""
        Device = load_model("config", "Device")
        DeviceLocation = load_model("geo", "DeviceLocation")
        devices_with_location = list(
            Device.objects.only("id", "devicelocation", "devicelocation__location")
            .select_related("devicelocation__location")
            .filter(
                organization_id=self.device.organization_id,
                _is_deactivated=False,
                last_ip=ip_address,
                devicelocation__location__isnull=False,
            )
            .exclude(pk=self.device.pk)[:2]
        )
        location_ids = {
            device.devicelocation.location_id for device in devices_with_location
        }
        if len(location_ids) > 1:
            send_estimated_location_notification(
                device=self.device, notify_type="estimated_location_error"
            )
            logger.error(
                "Multiple devices with locations found with same "
                f"last_ip {ip_address}. Please resolve the conflict manually."
            )
            return
        if not (device_location := getattr(self.device, "devicelocation", None)):
            device_location = DeviceLocation(content_object=self.device)
        current_location = device_location.location
        if not current_location or current_location.is_estimated:
            existing_device_location = None
            if devices_with_location:
                existing_device_location = devices_with_location[0].devicelocation
            self._handle_attach_existing_location(
                device_location, ip_address, existing_device_location, whois
            )
        else:
            logger.info(
                f"Non Estimated location already set for {self.device.pk}. Update"
                f" location manually as per IP: {ip_address}"
            )

    def _handle_attach_existing_location(
        self, device_location, ip_address, existing_device_location, whois
    ):
        """Attach a shared location or create or update an estimated location."""
        Device = load_model("config", "Device")
        current_location = device_location.location
        attached_devices_exists = None
        if current_location is not None:
            attached_devices_exists = (
                Device.objects.filter(devicelocation__location_id=current_location.pk)
                .exclude(pk=self.device.pk)
                .exists()
            )
        if (
            existing_device_location
            and existing_device_location.location != device_location.location
        ):
            existing_location = existing_device_location.location
            device_location.location = existing_location
            device_location.full_clean()
            device_location.save()
            logger.info(
                f"Estimated location saved successfully for {self.device.pk}"
                f" for IP: {ip_address}"
            )
            # Delete the previous estimated location only when this device did
            # not share it.
            if attached_devices_exists is False:
                current_location.delete()
            send_estimated_location_notification(
                device=self.device,
                notify_type="estimated_location_updated",
                actor=existing_location,
                ip_address=ip_address,
                whois=whois,
            )
            return
        # No peer location is available, so derive an estimated location from WHOIS.
        if not whois or not whois.coordinates:
            logger.warning(
                f"Coordinates not available for {self.device.pk} for IP: {ip_address}."
                " Estimated location cannot be determined."
            )
            return
        location_defaults = {
            **get_location_defaults_from_whois(whois),
            "organization_id": self.device.organization_id,
        }
        # Do not replace a shared estimated location with equivalent WHOIS data.
        if (
            attached_devices_exists
            and current_location
            and current_location.geometry == location_defaults.get("geometry")
            and current_location.name == location_defaults.get("name")
        ):
            logger.debug(
                f"Estimated location unchanged for {self.device.pk}"
                f" for IP: {ip_address}, keeping existing location"
            )
            return
        self._create_or_update_estimated_location(
            device_location, location_defaults, attached_devices_exists, whois
        )
        logger.info(
            f"Estimated location saved successfully for {self.device.pk}"
            f" for IP: {ip_address}"
        )

    def _create_or_update_estimated_location(
        self, device_location, location_defaults, attached_devices_exists, whois
    ):
        """
        Create or update estimated location for the device based on the
        given location defaults.
        """
        Location = load_model("geo", "Location")
        current_location = device_location.location
        # Re-check whether estimated locations are enabled for the device's
        # organization. The check is needed here so the celery worker
        # honors current org settings and avoids persisting estimated
        # locations when the feature has been disabled since the task was
        # enqueued.
        if not self.check_estimated_location_enabled(self.device.organization_id):
            return current_location
        if not current_location or (
            attached_devices_exists and current_location.is_estimated
        ):
            with transaction.atomic():
                current_location = Location(**location_defaults, is_estimated=True)
                current_location.full_clean()
                current_location.save(_set_estimated=True)
                device_location.location = current_location
                device_location.full_clean()
                device_location.save()

                send_estimated_location_notification(
                    device=self.device,
                    notify_type="estimated_location_created",
                    actor=current_location,
                    ip_address=whois.ip_address,
                    whois=whois,
                )
        elif current_location.is_estimated:
            update_fields = []
            for attr, value in location_defaults.items():
                if getattr(current_location, attr) != value:
                    setattr(current_location, attr, value)
                    update_fields.append(attr)
            if update_fields:
                current_location.full_clean()
                with transaction.atomic():
                    current_location.save(
                        update_fields=update_fields, _set_estimated=True
                    )
                send_estimated_location_notification(
                    device=self.device,
                    notify_type="estimated_location_updated",
                    actor=current_location,
                    ip_address=whois.ip_address,
                    whois=whois,
                )
        return current_location
