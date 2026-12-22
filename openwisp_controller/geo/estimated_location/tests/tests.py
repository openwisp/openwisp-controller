import contextlib
import importlib
import json
import socket
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from django.contrib.contenttypes.models import ContentType
from django.contrib.gis.geos import GEOSGeometry, Point
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.db.models.query import QuerySet
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openwisp_notifications.types import unregister_notification_type
from swapper import load_model

from openwisp_controller.config.whois.handlers import connect_whois_handlers
from openwisp_controller.config.whois.tests.utils import WHOISTransactionMixin
from openwisp_controller.connection.connectors.exceptions import WifiScanError
from openwisp_controller.connection.connectors.openwrt.ssh import OpenWrt
from openwisp_controller.connection.exceptions import NoWorkingDeviceConnectionError

from ....tests.utils import LOCAL_MEMORY_CACHE, TestAdminMixin
from ... import estimated_location
from ... import settings as geo_settings
from ...tests.utils import TestGeoMixin
from .. import bssid as bssid_module
from ..handlers import (
    is_working_changed_handler,
    register_estimated_location_notification_types,
)
from ..service import EstimatedLocationService, config_app_settings
from ..tasks import (
    BSSID_MAX_RETRIES,
    manage_bssid_estimated_location,
    manage_estimated_locations,
)
from ..utils import MESSAGE_MAP, send_estimated_location_notification
from .utils import TestEstimatedLocationMixin

Config = load_model("config", "Config")
Device = load_model("config", "Device")
Location = load_model("geo", "Location")
DeviceLocation = load_model("geo", "DeviceLocation")
WHOISInfo = load_model("config", "WHOISInfo")
Notification = load_model("openwisp_notifications", "Notification")
OrganizationConfigSettings = load_model("config", "OrganizationConfigSettings")
OrganizationGeoSettings = load_model("geo", "OrganizationGeoSettings")
Command = load_model("connection", "Command")


def _notification_qs():
    return Notification.objects.all()


@override_settings(CACHES=LOCAL_MEMORY_CACHE)
class TestEstimatedLocation(
    TestEstimatedLocationMixin, TestAdminMixin, TestGeoMixin, TestCase
):
    def setUp(self):
        cache.clear()
        super().setUp()

    @override_settings(
        OPENWISP_CONTROLLER_WHOIS_GEOIP_ACCOUNT="test_account",
        OPENWISP_CONTROLLER_WHOIS_GEOIP_KEY="test_key",
    )
    def test_configuration_setting(self):
        # reload app_settings to apply the overridden settings
        self.addCleanup(importlib.reload, config_app_settings)
        importlib.reload(config_app_settings)
        with self.subTest(
            "Test WHOIS not configured does not allow enabling Estimated Location"
        ):
            org = self._get_org()
            geo_settings = org.geo_settings
            geo_settings.estimated_location_enabled = True
            with mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", False):
                with self.assertRaises(ValidationError) as context_manager:
                    geo_settings.full_clean()
                self.assertIn(
                    "estimated_location_enabled",
                    context_manager.exception.message_dict,
                )

        with self.subTest("Estimated location can be enabled when WHOIS is configured"):
            geo_settings = org.geo_settings
            geo_settings.estimated_location_enabled = True
            # Should not raise
            geo_settings.full_clean()

        with self.subTest(
            "Estimated location cannot be enabled when WHOIS is disabled for the org"
        ):
            org.config_settings.whois_enabled = False
            org.config_settings.save()
            geo_settings = org.geo_settings
            geo_settings.estimated_location_enabled = True
            with self.assertRaises(ValidationError) as context_manager:
                geo_settings.full_clean()
            self.assertIn(
                "estimated_location_enabled",
                context_manager.exception.message_dict,
            )

        with self.subTest(
            "Test Estimated Location field visible on admin when "
            "WHOIS_CONFIGURED is True"
        ):
            self._login()
            org = self._get_org()
            url = reverse(
                "admin:openwisp_users_organization_change",
                args=[org.pk],
            )
            response = self.client.get(url)
            self.assertContains(
                response, 'name="geo_settings-0-estimated_location_enabled"'
            )

        with mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", False):
            with self.subTest(
                "Test Estimated Location field hidden on admin when "
                "WHOIS_CONFIGURED is False"
            ):
                self._login()
                org = self._get_org()
                url = reverse(
                    "admin:openwisp_users_organization_change",
                    args=[org.pk],
                )
                response = self.client.get(url)
                self.assertNotContains(
                    response, 'name="geo_settings-0-estimated_location_enabled"'
                )

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_organization_geo_settings_validation(self):
        """Test OrganizationGeoSettings model validation."""
        org = self._get_org()

        with self.subTest("WHOIS must be configured to enable estimated location"):
            geo_settings = org.geo_settings
            geo_settings.estimated_location_enabled = True
            with mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", False):
                with self.assertRaises(ValidationError) as context_manager:
                    geo_settings.full_clean()
                self.assertIn(
                    "estimated_location_enabled",
                    context_manager.exception.message_dict,
                )

    @mock.patch("openwisp_controller.geo.estimated_location.utils.notify.send")
    def test_notifications_deduplicated_by_provider_and_area(self, mock_notify):
        cache.clear()
        ip_a = "172.217.22.50"
        ip_b = "172.217.22.51"
        ip_c = "172.217.22.52"
        whois_a = self._create_whois_info(ip_address=ip_a)
        whois_b = self._create_whois_info(ip_address=ip_b)
        whois_c = self._create_whois_info(
            ip_address=ip_c,
            isp="Example ISP",
        )
        whois_d = self._create_whois_info(
            ip_address="172.217.22.53",
            address={
                "city": "New York",
                "country": "United States",
                "postal": "10001",
            },
            coordinates=Point(-74, 40, srid=4326),
        )
        device = self._create_device(last_ip=ip_a)
        # Record the initial provider-area state before testing subsequent changes.
        with self.captureOnCommitCallbacks(execute=True):
            send_estimated_location_notification(
                device, "estimated_location_created", whois=whois_a, ip_address=ip_a
            )
        mock_notify.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            send_estimated_location_notification(
                device, "estimated_location_updated", whois=whois_b, ip_address=ip_b
            )
            send_estimated_location_notification(
                device, "estimated_location_updated", whois=whois_c, ip_address=ip_c
            )
            send_estimated_location_notification(
                device,
                "estimated_location_updated",
                whois=whois_d,
                ip_address=whois_d.ip_address,
            )
            send_estimated_location_notification(
                device,
                "estimated_location_updated",
                whois=whois_d,
                ip_address=whois_d.ip_address,
            )
        notified_ips = [
            call.kwargs["ip_address"] for call in mock_notify.call_args_list
        ]
        self.assertEqual(mock_notify.call_count, 2)
        self.assertEqual(
            notified_ips,
            [ip_c, whois_d.ip_address],
            "Expected notifications only for provider or area changes.",
        )
        for call in mock_notify.call_args_list:
            self.assertEqual(
                call.kwargs["message"],
                MESSAGE_MAP["estimated_location_updated"]["message"],
            )

    @mock.patch("openwisp_controller.geo.estimated_location.utils.notify.send")
    def test_notification_is_sent_only_after_transaction_commit(self, mock_notify):
        whois = self._create_whois_info()
        device = self._create_device(last_ip=whois.ip_address)
        cache.clear()
        with transaction.atomic():
            send_estimated_location_notification(
                device,
                "estimated_location_created",
                whois=whois,
            )
            transaction.set_rollback(True)
        mock_notify.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                send_estimated_location_notification(
                    device,
                    "estimated_location_created",
                    whois=whois,
                )
        mock_notify.assert_called_once()

    @mock.patch("openwisp_controller.geo.estimated_location.utils.notify.send")
    def test_notification_uses_current_location_name(self, mock_notify):
        whois = self._create_whois_info()
        device = self._create_device(last_ip=whois.ip_address)
        location = self._create_location(
            name="Asuncion, Paraguay: 181.126.36.10",
            organization=device.organization,
        )
        location.name = "Mountain View, United States: 172.217.22.13"
        location.save()
        guidance = (
            "Edit the coordinates or address to increase accuracy and clear the "
            "estimated flag."
        )
        for notify_type in (
            "estimated_location_created",
            "estimated_location_updated",
        ):
            with self.subTest(notify_type=notify_type):
                cache.clear()
                with self.captureOnCommitCallbacks(execute=True):
                    send_estimated_location_notification(
                        device,
                        notify_type,
                        actor=location,
                        whois=whois,
                    )
                notification = mock_notify.call_args.kwargs
                self.assertEqual(notification["location_name"], location.name)
                self.assertNotIn(guidance, notification["message"])
                self.assertIn(guidance, notification["description"])

    location_model = Location

    def test_field(self):
        org = self._get_org()
        # Disable estimated_location_enabled via OrganizationGeoSettings
        org.geo_settings.estimated_location_enabled = False
        org.geo_settings.save()
        with self.assertRaises(ValidationError) as context_manager:
            self._create_location(organization=org, is_estimated=True)
        self.assertEqual(
            context_manager.exception.message_dict["is_estimated"][0],
            "Estimated Location feature required to be configured.",
        )

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_admin(self):
        connect_whois_handlers()
        admin = self._get_admin()
        self.client.force_login(admin)
        org = self._get_org()
        location = self._create_location(organization=org, is_estimated=True)
        change_path = reverse("admin:geo_location_change", args=[location.pk])
        add_path = reverse("admin:geo_location_add")

        with self.subTest(
            "is-estimated field visible when estimated location is enabled"
        ):
            response = self.client.get(change_path)
            self.assertContains(response, "field-is_estimated")
            self.assertContains(
                response, "Whether the location's coordinates are estimated."
            )
        with self.subTest(
            "is-estimated field not visible in add pages because auto-managed"
        ):
            response = self.client.get(add_path)
            self.assertNotContains(response, "field-is_estimated")

        org.geo_settings.estimated_location_enabled = False
        org.geo_settings.save()
        org.geo_settings.refresh_from_db()

        with self.subTest(
            "is-estimated field hidden when estimated location is disabled"
        ):
            response = self.client.get(change_path)
            self.assertNotContains(response, "field-is_estimated")
            self.assertNotContains(
                response, "Whether the location's coordinates are estimated."
            )
        with self.subTest(
            "double-check is-estimated field is not "
            "leaking if estimated location is disabled"
        ):
            response = self.client.get(add_path)
            self.assertNotContains(response, "field-is_estimated")

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", False)
    def test_admin_add_when_whois_disabled(self):
        admin = self._get_admin()
        self.client.force_login(admin)
        path = reverse("admin:geo_location_add")
        response = self.client.get(path)
        self.assertNotContains(response, "field-is_estimated")

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    @mock.patch(
        "openwisp_controller.geo.estimated_location.service.current_app.send_task"
    )
    def test_trigger_task_skips_when_deactivated(self, mock_send_task):
        org = self._get_org()
        org.geo_settings.estimated_location_enabled = True
        org.geo_settings.save()
        device = self._create_device(last_ip="172.217.22.14")
        device.deactivate()
        service = EstimatedLocationService(device)
        service.trigger_estimated_location_task(device.last_ip)
        mock_send_task.assert_not_called()

    @mock.patch("openwisp_controller.geo.estimated_location.service.logger.error")
    @mock.patch(
        "openwisp_controller.geo.estimated_location.service.current_app.send_task",
        side_effect=ConnectionError("Broker unavailable"),
    )
    def test_trigger_task_logs_broker_failure(self, mock_send_task, mock_error):
        device = self._create_device(last_ip="172.217.22.14")
        service = EstimatedLocationService(device)
        with self.captureOnCommitCallbacks(execute=True):
            service.trigger_estimated_location_task(device.last_ip)
        mock_send_task.assert_called_once()
        mock_error.assert_called_once_with(
            "Failed to enqueue estimated location task for device %s ip %s: %s",
            device.pk,
            device.last_ip,
            mock.ANY,
        )

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_update_from_whois_passes_resolved_device_location(self):
        whois = self._create_whois_info()
        device = self._create_device(last_ip=whois.ip_address)
        service = EstimatedLocationService(device)
        with mock.patch.object(
            service, "_create_or_update_estimated_location"
        ) as mock_create_or_update:
            service.update_from_whois(whois.ip_address, whois)
        device_location = mock_create_or_update.call_args.args[0]
        self.assertEqual(device_location.content_object, device)


@override_settings(CACHES=LOCAL_MEMORY_CACHE)
class TestEstimatedLocationTransaction(
    TestEstimatedLocationMixin, WHOISTransactionMixin, TestGeoMixin, TransactionTestCase
):
    location_model = Location
    object_location_model = DeviceLocation

    _WHOIS_GEOIP_CLIENT = (
        "openwisp_controller.config.whois.service.geoip2_webservice.Client"
    )
    _ESTIMATED_LOCATION_INFO_LOGGER = (
        "openwisp_controller.geo.estimated_location.tasks.logger.info"
    )
    _ESTIMATED_LOCATION_WARNING_LOGGER = (
        "openwisp_controller.geo.estimated_location.tasks.logger.warning"
    )
    _ESTIMATED_LOCATION_ERROR_LOGGER = (
        "openwisp_controller.geo.estimated_location.tasks.logger.error"
    )
    _ESTIMATED_LOCATION_SERVICE_INFO_LOGGER = (
        "openwisp_controller.geo.estimated_location.service.logger.info"
    )
    _WHOIS_TASK_NAME = "openwisp_controller.config.whois.tasks.fetch_whois_details"

    def setUp(self):
        cache.clear()
        super().setUp()
        self.admin = self._get_admin()
        # Unregister the notification type if it was previously registered
        with contextlib.suppress(ImproperlyConfigured):
            unregister_notification_type("estimated_location_info")
        with mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True):
            register_estimated_location_notification_types()

    def _warm_org_geo_settings_cache(self, device):
        """
        Keep the OrganizationGeoSettings cache warm so the
        manage_estimated_locations query count stays deterministic: other tests
        (e.g. whois) call cache.clear() on the shared cache, which can drop the
        cached entry between subtests, adding one geo_organizationgeosettings
        query and breaking assertNumQueries.
        """
        EstimatedLocationService.check_estimated_location_enabled(
            device.organization_id
        )

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_manage_locations_locks_only_device(self):
        whois = self._create_whois_info()
        device = self._create_device(last_ip=whois.ip_address)
        select_for_update = QuerySet.select_for_update
        with mock.patch.object(
            QuerySet, "select_for_update", autospec=True, side_effect=select_for_update
        ) as mocked_select_for_update:
            manage_estimated_locations(device.pk, device.last_ip)
        mocked_select_for_update.assert_called_once_with(mock.ANY, of=("self",))
        self.assertEqual(mocked_select_for_update.call_args.args[0].model, Device)

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    @mock.patch.object(EstimatedLocationService, "trigger_estimated_location_task")
    @mock.patch(_WHOIS_GEOIP_CLIENT)
    def test_task_called(self, mocked_client, mocked_estimated_location_task):
        connect_whois_handlers()
        mocked_response = self._mocked_client_response()
        mocked_client.return_value.city.return_value = mocked_response
        threshold = config_app_settings.WHOIS_REFRESH_THRESHOLD_DAYS + 1

        self._task_called(
            mocked_estimated_location_task, task_name="Estimated location"
        )

        Device.objects.all().delete()
        WHOISInfo.objects.all().delete()
        org = self._get_org()
        org.config_settings.whois_enabled = True
        org.config_settings.save()
        org.geo_settings.estimated_location_enabled = True
        org.geo_settings.save()

        with self.subTest("Estimated location task called when last_ip is public"):
            with (
                mock.patch(
                    "django.core.cache.cache.get", return_value=None
                ) as mocked_get,
                mock.patch("django.core.cache.cache.set") as mocked_set,
            ):
                device = self._create_device(last_ip="172.217.22.14")
                mocked_estimated_location_task.assert_called()
                expected_cache_set_calls = [
                    mock.call(
                        f"organization_config_{org.pk}",
                        org.config_settings,
                        timeout=Config._CHECKSUM_CACHE_TIMEOUT,
                    ),
                    mock.call(
                        f"organization_geo_{org.pk}",
                        org.geo_settings,
                        timeout=604800,
                    ),
                    mock.call(
                        f"{self._WHOIS_TASK_NAME}_last_operation", "success", None
                    ),
                ]
                mocked_set.assert_has_calls(expected_cache_set_calls)
                mocked_get.assert_called()
        mocked_estimated_location_task.reset_mock()

        with self.subTest(
            "Estimated location task called when last_ip is changed and is public"
        ):
            with (
                mock.patch(
                    "django.core.cache.cache.get", return_value=None
                ) as mocked_get,
                mock.patch("django.core.cache.cache.set") as mocked_set,
            ):
                device.last_ip = "172.217.22.10"
                device.save()
                device.refresh_from_db()
                mocked_estimated_location_task.assert_called()
                expected_cache_set_calls = [
                    mock.call(
                        f"{self._WHOIS_TASK_NAME}_last_operation", "success", None
                    ),
                ]
                mocked_set.assert_has_calls(expected_cache_set_calls)
                mocked_get.assert_called()
        mocked_estimated_location_task.reset_mock()

        with self.subTest(
            "Estimated location task called when last_ip has related WhoIsInfo"
        ):
            with (
                mock.patch("django.core.cache.cache.get") as mocked_get,
                mock.patch("django.core.cache.cache.set") as mocked_set,
            ):
                self._create_config(device=device)
                device.last_ip = "172.217.22.14"
                WHOISInfo.objects.get_or_create(
                    ip_address=device.last_ip,
                    defaults={
                        "address": {"city": "Mountain View", "country": "United States"}
                    },
                )
                device.save()
                device.refresh_from_db()
                device.organization.config_settings.refresh_from_db()
                mocked_set.assert_not_called()
                # The cache `get` is called twice, once for `whois_enabled` and
                # once for `estimated_location_enabled`
                mocked_get.assert_called()
                mocked_estimated_location_task.assert_called()
        mocked_estimated_location_task.reset_mock()

        with self.subTest(
            "Estimated location task not called via DeviceChecksumView when "
            "last_ip already has related WhoIsInfo"
        ):
            WHOISInfo.objects.all().delete()
            self._create_whois_info(ip_address=device.last_ip)
            response = self.client.get(
                reverse("controller:device_checksum", args=[device.pk]),
                {"key": device.key},
                REMOTE_ADDR=device.last_ip,
            )
            self.assertEqual(response.status_code, 200)
            mocked_estimated_location_task.assert_not_called()
        mocked_estimated_location_task.reset_mock()

        with self.subTest(
            "Estimate location task not called when address/coordinates not updated"
        ):
            WHOISInfo.objects.all().delete()
            whois_obj = self._create_whois_info(ip_address=device.last_ip)
            WHOISInfo.objects.filter(pk=whois_obj.pk).update(
                modified=timezone.now() - timedelta(days=threshold)
            )
            self._create_object_location(content_object=device)
            device.save()
            device.refresh_from_db()
            mocked_estimated_location_task.assert_not_called()
            mocked_estimated_location_task.reset_mock()
            response = self.client.get(
                reverse("controller:device_checksum", args=[device.pk]),
                {"key": device.key},
                REMOTE_ADDR=device.last_ip,
            )
            self.assertEqual(response.status_code, 200)
            mocked_estimated_location_task.assert_not_called()
        mocked_estimated_location_task.reset_mock()

        with self.subTest(
            "Estimate location task called when address/coordinates updated"
        ):
            WHOISInfo.objects.all().delete()
            whois_obj = self._create_whois_info(ip_address=device.last_ip)
            WHOISInfo.objects.filter(pk=whois_obj.pk).update(
                modified=timezone.now() - timedelta(days=threshold)
            )
            mocked_response.city.name = "New city"
            mocked_client.return_value.city.return_value = mocked_response
            device.save()
            device.refresh_from_db()
            mocked_estimated_location_task.assert_called()
        mocked_estimated_location_task.reset_mock()

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    @mock.patch.object(
        estimated_location.service, "send_estimated_location_notification"
    )
    @mock.patch.object(EstimatedLocationService, "trigger_estimated_location_task")
    @mock.patch(_ESTIMATED_LOCATION_SERVICE_INFO_LOGGER)
    @mock.patch(_WHOIS_GEOIP_CLIENT)
    def test_creation_and_update(self, mock_client, mock_info, *args):
        connect_whois_handlers()

        def _verify_location_details(device, mocked_response):
            location = device.devicelocation.location
            mocked_location = mocked_response.location
            mock_address = {
                "city": mocked_response.city.name,
                "country": mocked_response.country.name,
                "continent": mocked_response.continent.name,
                "postal": mocked_response.postal.code,
            }
            address = WHOISInfo(address=mock_address).formatted_address
            ip_address = mocked_response.ip_address or device.last_ip
            location_name = WHOISInfo(
                address=mock_address, ip_address=ip_address
            )._location_name
            self.assertEqual(location.name, location_name)
            self.assertEqual(location.address, address)
            self.assertEqual(
                location.geometry,
                GEOSGeometry(
                    f"POINT({mocked_location.longitude} {mocked_location.latitude})",
                    srid=4326,
                ),
            )

        mocked_response = self._mocked_client_response()
        mock_client.return_value.city.return_value = mocked_response

        with self.subTest("Test Estimated location created when device is created"):
            device = self._create_device(last_ip="172.217.22.14")
            with self.assertNumQueries(15):
                manage_estimated_locations(device.pk, device.last_ip)
            location = device.devicelocation.location
            mocked_response.ip_address = device.last_ip
            self.assertEqual(location.is_estimated, True)
            self.assertEqual(location.is_mobile, False)
            self.assertEqual(location.type, "outdoor")
            _verify_location_details(device, mocked_response)
            mock_info.assert_called_once_with(
                f"Estimated location saved successfully for {device.pk}"
                f" for IP: {device.last_ip}"
            )
        mock_info.reset_mock()

        with self.subTest("Test Estimated location updated when last ip is updated"):
            device.last_ip = "172.217.22.10"
            mocked_response.location.latitude = 50
            mocked_response.location.longitude = 150
            mocked_response.city.name = "New City"
            mock_client.return_value.city.return_value = mocked_response
            device.save()
            device.refresh_from_db()
            self._warm_org_geo_settings_cache(device)
            with self.assertNumQueries(10):
                manage_estimated_locations(device.pk, device.last_ip)

            location = device.devicelocation.location
            mocked_response.ip_address = device.last_ip
            self.assertEqual(location.is_estimated, True)
            self.assertEqual(location.is_mobile, False)
            self.assertEqual(location.type, "outdoor")
            _verify_location_details(device, mocked_response)
            mock_info.assert_called_once_with(
                f"Estimated location saved successfully for {device.pk}"
                f" for IP: {device.last_ip}"
            )
        mock_info.reset_mock()

        with self.subTest("Test Estimated location Name when address not available"):
            device.last_ip = "172.217.22.11"
            mocked_response.city.name = ""
            mocked_response.country.name = ""
            mocked_response.continent.name = ""
            mocked_response.postal.code = ""
            mock_client.return_value.city.return_value = mocked_response
            device.save()
            device.refresh_from_db()
            self._warm_org_geo_settings_cache(device)
            with self.assertNumQueries(10):
                manage_estimated_locations(device.pk, device.last_ip)

            location = device.devicelocation.location
            mocked_response.ip_address = device.last_ip
            self.assertEqual(location.is_estimated, True)
            self.assertEqual(location.is_mobile, False)
            _verify_location_details(device, mocked_response)
            mock_info.assert_called_once_with(
                f"Estimated location saved successfully for {device.pk}"
                f" for IP: {device.last_ip}"
            )
        mock_info.reset_mock()

        with self.subTest(
            "Test Non Estimated Location not updated when last ip is updated"
        ):
            mocked_response.ip_address = device.last_ip
            device.last_ip = "172.217.22.12"
            device.devicelocation.location.is_estimated = False
            mock_client.return_value.city.return_value = self._mocked_client_response()
            device.devicelocation.location.save(_set_estimated=True)
            device.save()
            device.refresh_from_db()
            self._warm_org_geo_settings_cache(device)
            with self.assertNumQueries(5):
                manage_estimated_locations(device.pk, device.last_ip)

            location = device.devicelocation.location
            self.assertEqual(location.is_estimated, False)
            self.assertEqual(location.is_mobile, False)
            self.assertEqual(location.type, "outdoor")
            _verify_location_details(device, mocked_response)
            mock_info.assert_called_once_with(
                f"Non Estimated location already set for {device.pk}. Update"
                f" location manually as per IP: {device.last_ip}"
            )
        mock_info.reset_mock()

        with self.subTest(
            "Test location shared for same IP when new device's location does not exist"
        ):
            Device.objects.all().delete()
            device1 = self._create_device(last_ip="172.217.22.10")
            manage_estimated_locations(device1.pk, device1.last_ip)
            mock_info.reset_mock()
            device2 = self._create_device(
                name="11:22:33:44:55:66",
                mac_address="11:22:33:44:55:66",
                last_ip="172.217.22.10",
            )
            with self.assertNumQueries(10):
                manage_estimated_locations(device2.pk, device2.last_ip)

            self.assertEqual(
                device1.devicelocation.location.pk, device2.devicelocation.location.pk
            )
            mock_info.assert_called_once_with(
                f"Estimated location saved successfully for {device2.pk}"
                f" for IP: {device2.last_ip}"
            )
        mock_info.reset_mock()

        with self.subTest(
            "Test location shared for same IP when new device's location is estimated"
        ):
            Device.objects.all().delete()
            device1 = self._create_device(last_ip="172.217.22.10")
            manage_estimated_locations(device1.pk, device1.last_ip)
            device2 = self._create_device(
                name="11:22:33:44:55:66",
                mac_address="11:22:33:44:55:66",
                last_ip="172.217.22.11",
            )
            manage_estimated_locations(device2.pk, device2.last_ip)
            mock_info.reset_mock()
            old_location = device2.devicelocation.location
            device2.last_ip = "172.217.22.10"
            device2.save()
            # 3 queries related to notifications cleanup,
            # 1 to set BatchCommand.location to NULL when the location is deleted
            device2.refresh_from_db()
            # Keep the notification cleanup query count independent of
            # content type caching done by earlier tests.
            ContentType.objects.clear_cache()
            with self.assertNumQueries(17):
                manage_estimated_locations(device2.pk, device2.last_ip)
            mock_info.assert_called_once_with(
                f"Estimated location saved successfully for {device2.pk}"
                f" for IP: {device2.last_ip}"
            )

            self.assertEqual(
                device1.devicelocation.location.pk, device2.devicelocation.location.pk
            )
            self.assertEqual(Location.objects.filter(pk=old_location.pk).count(), 0)
        mock_info.reset_mock()

        with self.subTest(
            "Test location not shared for same IP when new "
            "device's location is not estimated"
        ):
            Device.objects.all().delete()
            device1 = self._create_device(last_ip="172.217.22.10")
            manage_estimated_locations(device1.pk, device1.last_ip)
            device2 = self._create_device(
                name="11:22:33:44:55:66",
                mac_address="11:22:33:44:55:66",
                last_ip="172.217.22.11",
            )
            manage_estimated_locations(device2.pk, device2.last_ip)
            mock_info.reset_mock()
            old_location = device2.devicelocation.location
            old_location.is_estimated = False
            old_location.save()
            device2.last_ip = "172.217.22.10"
            device2.save()
            device2.refresh_from_db()
            with self.assertNumQueries(5):
                manage_estimated_locations(device2.pk, device2.last_ip)
            mock_info.assert_called_once_with(
                f"Non Estimated location already set for {device2.pk}. Update"
                f" location manually as per IP: {device2.last_ip}"
            )

            self.assertNotEqual(
                device1.devicelocation.location.pk, device2.devicelocation.location.pk
            )
            self.assertEqual(Location.objects.filter(pk=old_location.pk).count(), 1)
        mock_info.reset_mock()

        with self.subTest(
            "Shared location not updated when either device's last_ip changes. "
            "New location created for device with updated last_ip"
        ):
            Device.objects.all().delete()
            device1 = self._create_device(last_ip="172.217.22.10")
            manage_estimated_locations(device1.pk, device1.last_ip)
            device2 = self._create_device(
                name="11:22:33:44:55:66",
                mac_address="11:22:33:44:55:66",
                last_ip="172.217.22.10",
            )
            manage_estimated_locations(device2.pk, device2.last_ip)
            mock_info.reset_mock()
            self.assertEqual(
                device1.devicelocation.location.pk, device2.devicelocation.location.pk
            )
            device2.last_ip = "172.217.22.11"
            device2.save()
            device2.refresh_from_db()
            with self.assertNumQueries(15):
                manage_estimated_locations(device2.pk, device2.last_ip)
            mock_info.assert_called_once_with(
                f"Estimated location saved successfully for {device2.pk}"
                f" for IP: {device2.last_ip}"
            )
            self.assertNotEqual(
                device1.devicelocation.location.pk, device2.devicelocation.location.pk
            )
        mock_info.reset_mock()

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    @mock.patch(_ESTIMATED_LOCATION_WARNING_LOGGER)
    def test_manage_locations_device_not_found(self, mock_warn):
        invalid_pk = uuid4()
        manage_estimated_locations(device_pk=invalid_pk, ip_address="10.0.0.1")
        mock_warn.assert_called_once_with(
            f"Device {invalid_pk} not found, skipping manage_estimated_locations"
        )

    @mock.patch(
        "openwisp_controller.geo.estimated_location.service.current_app.send_task",
        side_effect=TestEstimatedLocationMixin.run_task,
    )
    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    @mock.patch(_WHOIS_GEOIP_CLIENT)
    def test_handling_on_whois_update(self, mock_client, mock_send_task):
        mocked_response = self._mocked_client_response()
        mock_client.return_value.city.return_value = mocked_response
        threshold = config_app_settings.WHOIS_REFRESH_THRESHOLD_DAYS + 1
        new_time = timezone.now() - timedelta(days=threshold)
        org = self._get_org()
        org.geo_settings.estimated_location_enabled = False
        org.geo_settings.save()
        device = self._create_device(last_ip="172.217.22.10")
        with self.assertRaises(Device.devicelocation.RelatedObjectDoesNotExist):
            # Accessing devicelocation to verify it doesn't exist (raises if not)
            device.devicelocation
        org.geo_settings.estimated_location_enabled = True
        org.geo_settings.save()
        whois_obj = device.whois_service.get_device_whois_info()
        WHOISInfo.objects.filter(pk=whois_obj.pk).update(modified=new_time)
        device.name = "test.new.name"
        device.save()
        device.refresh_from_db()
        # location created so can safely access devicelocation
        # Accessing devicelocation to verify it exists (raises if not)
        device.devicelocation

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    @mock.patch(
        "openwisp_controller.geo.estimated_location.service.current_app.send_task",
        side_effect=TestEstimatedLocationMixin.run_task,
    )
    @mock.patch(_WHOIS_GEOIP_CLIENT)
    def test_unchanged_whois_data_no_location_recreation(self, mock_client, _):
        """Ensure identical WHOIS results do not recreate a shared Location when
        devices reuse the same IP."""
        connect_whois_handlers()
        mocked_response = self._mocked_client_response()
        mock_client.return_value.city.return_value = mocked_response
        shared_ip = "20.49.19.19"
        device1 = self._create_device(
            name="device-a",
            mac_address="00:11:22:33:44:55",
            last_ip=shared_ip,
        )
        device2 = self._create_device(
            name="device-b",
            mac_address="00:11:22:33:44:66",
            last_ip=shared_ip,
        )
        original_location = device1.devicelocation.location
        self.assertEqual(original_location.pk, device2.devicelocation.location.pk)
        location_count = Location.objects.count()
        notification_count = _notification_qs().count()
        # Clear the last ip for both devices, so setting them again
        # will trigger the WHOIS lookup flow.
        for device in (device1, device2):
            device.last_ip = ""
            device.save(update_fields=["last_ip"])
            device.refresh_from_db()
        # We set the same shared IP again. This simulates device fetching checksum.
        for device in (device1, device2):
            device.last_ip = shared_ip
            device.save(update_fields=["last_ip"])
            device.refresh_from_db()
        # The location object should remain unchanged since the WHOIS data is the same.
        self.assertEqual(original_location.pk, device1.devicelocation.location.pk)
        self.assertEqual(
            device1.devicelocation.location.pk, device2.devicelocation.location.pk
        )
        self.assertEqual(Location.objects.count(), location_count)
        self.assertTrue(Location.objects.filter(pk=original_location.pk).exists())
        self.assertEqual(_notification_qs().count(), notification_count)

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    @mock.patch("openwisp_controller.geo.estimated_location.utils.notify.send")
    def test_flapping_locations_are_notified_once_per_provider_and_area(
        self, mock_notify
    ):
        cache.clear()
        whois_a = self._create_whois_info(ip_address="20.49.19.19")
        whois_b = self._create_whois_info(
            ip_address="20.49.19.20",
            isp="Example ISP",
            address={"city": "New York", "country": "United States"},
            coordinates=Point(-74, 40, srid=4326),
        )
        device = self._create_device(last_ip=whois_a.ip_address)
        manage_estimated_locations(device.pk, whois_a.ip_address)
        mock_notify.reset_mock()
        for whois in (whois_b, whois_a, whois_b):
            device.last_ip = whois.ip_address
            device.save()
            manage_estimated_locations(device.pk, whois.ip_address)
        self.assertEqual(mock_notify.call_count, 1)

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    @mock.patch(
        "openwisp_controller.geo.estimated_location.service.current_app.send_task"
    )
    @mock.patch(_ESTIMATED_LOCATION_SERVICE_INFO_LOGGER)
    @mock.patch("openwisp_controller.geo.estimated_location.service.logger.error")
    @mock.patch(_WHOIS_GEOIP_CLIENT)
    @mock.patch("openwisp_controller.geo.estimated_location.utils.notify.send")
    def test_notification(self, mock_notify, mock_client, mock_error, mock_info, _):
        cache.clear()

        def _verify_notification(device, messages, notify_level="info"):
            device_location = getattr(device, "devicelocation", None)
            actor = device
            if device_location:
                actor = device_location.location
            mock_notify.assert_called_once()
            notification = mock_notify.call_args.kwargs
            self.assertEqual(notification["sender"], actor)
            self.assertEqual(notification["target"], device)
            self.assertEqual(notification["type"], "estimated_location_info")
            self.assertEqual(notification["level"], notify_level)
            for message in messages:
                self.assertIn(message, notification["message"])
            self.assertEqual(notification["ip_address"], device.last_ip)

        with self.subTest("Test Notification for location create"):
            mocked_response = self._mocked_client_response()
            mock_client.return_value.city.return_value = mocked_response
            self._create_whois_info(ip_address="172.217.22.10")
            device1 = self._create_device(last_ip="172.217.22.10")
            manage_estimated_locations(device1.pk, device1.last_ip)
            messages = ["Estimated location"]
            _verify_notification(device1, messages)

        with self.subTest("Test Notification for location update"):
            mock_notify.reset_mock()
            # will have same location as first device
            device2 = self._create_device(
                name="11:22:33:44:55:66",
                mac_address="11:22:33:44:55:66",
                last_ip="172.217.22.10",
            )
            manage_estimated_locations(device2.pk, device2.last_ip)
            messages = ["Estimated location", "updated successfully"]
            _verify_notification(device2, messages)

        with self.subTest("Test devices sharing one location are not ambiguous"):
            mock_notify.reset_mock()
            mock_info.reset_mock()
            mock_error.reset_mock()
            device3 = self._create_device(
                name="11:22:33:44:55:77",
                mac_address="11:22:33:44:55:77",
                last_ip=device2.last_ip,
            )
            manage_estimated_locations(device3.pk, device3.last_ip)
            mock_info.assert_called_once_with(
                f"Estimated location saved successfully for {device3.pk}"
                f" for IP: {device3.last_ip}"
            )
            mock_error.assert_not_called()
            _verify_notification(
                device3, ["Estimated location", "updated successfully"]
            )

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    @mock.patch.object(
        estimated_location.service, "send_estimated_location_notification"
    )
    @mock.patch.object(
        EstimatedLocationService,
        "trigger_estimated_location_task",
    )
    @mock.patch(_WHOIS_GEOIP_CLIENT)
    def test_manage_locations_no_coordinates_warning(
        self, mock_client, _mocked_task, _mocked_notify
    ):
        with mock.patch.object(
            estimated_location.service.logger, "warning"
        ) as mock_warn:
            connect_whois_handlers()
            mock_client.return_value.city.return_value = self._mocked_client_response()
            device = self._create_device(last_ip="172.217.22.14")
            WHOISInfo.objects.filter(ip_address=device.last_ip).delete()
            WHOISInfo.objects.create(
                ip_address=device.last_ip,
                address={
                    "city": "Mountain View",
                    "country": "United States",
                    "postal": "94043",
                },
            )
            manage_estimated_locations(device.pk, device.last_ip)
            mock_warn.assert_called_once_with(
                f"Coordinates not available for {device.pk} for IP: {device.last_ip}. "
                "Estimated location cannot be determined."
            )

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    @mock.patch(_ESTIMATED_LOCATION_INFO_LOGGER)
    def test_manage_locations_skips_when_deactivated(self, mock_info):
        # Create WHOIS info first to prevent eager task from attempting
        # a real WHOIS lookup during device creation.
        whois_obj = self._create_whois_info(ip_address="172.217.22.14")
        device = self._create_device(last_ip=whois_obj.ip_address)
        device.deactivate()
        manage_estimated_locations(device.pk, device.last_ip)
        mock_info.assert_called_once_with(
            f"Device {device.pk} no longer needs estimated location "
            f"for {device.last_ip}"
        )

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    @mock.patch(
        "openwisp_controller.geo.estimated_location.service.current_app.send_task",
        side_effect=TestEstimatedLocationMixin.run_task,
    )
    @mock.patch(_WHOIS_GEOIP_CLIENT)
    def test_status_removed(self, mock_client, _):
        mocked_response = self._mocked_client_response()
        mock_client.return_value.city.return_value = mocked_response
        device = self._create_device(last_ip="172.217.22.10")
        location = device.devicelocation.location
        self.assertTrue(location.is_estimated)
        org = self._get_org()
        connect_whois_handlers()

        with self.subTest(
            "Test Estimated Status unchanged if Estimated feature is disabled"
        ):
            org.geo_settings.estimated_location_enabled = False
            org.geo_settings.save()
            org.geo_settings.refresh_from_db()
            location.geometry = GEOSGeometry("POINT(12.512124 41.898903)", srid=4326)
            location.save()
            location.refresh_from_db()
            self.assertTrue(location.is_estimated)
            self.assertIn(f": {device.last_ip}", location.name)

        with self.subTest(
            "Test Estimated Status unchanged if Estimated feature is enabled"
            " and desired fields not changed"
        ):
            org.geo_settings.estimated_location_enabled = True
            org.geo_settings.save()
            org.geo_settings.refresh_from_db()
            location._set_initial_values_for_changed_checked_fields()
            location.type = "outdoor"
            location.is_mobile = True
            location.save()
            location.refresh_from_db()
            self.assertTrue(location.is_estimated)

        with self.subTest(
            "Test Estimated Status changed if Estimated feature is enabled"
            " and desired fields changed"
        ):
            location.geometry = GEOSGeometry("POINT(15.512124 45.898903)", srid=4326)
            location.save(update_fields=["geometry"])
            location.refresh_from_db()
            self.assertFalse(location.is_estimated)
            # Note: Name is no longer automatically cleaned up when
            # is_estimated becomes False. Users must update the name manually
            # if desired


class TestEstimatedLocationFieldFilters(
    TestEstimatedLocationMixin, TestGeoMixin, TestCase
):
    location_model = Location
    object_location_model = DeviceLocation

    def setUp(self):
        super().setUp()
        admin = self._get_admin()
        self.client.force_login(admin)

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_api_status_when_configured(self):
        org1 = self._get_org()
        org2 = self._create_org(name="org2")
        OrganizationConfigSettings.objects.create(
            organization=org2,
            whois_enabled=False,
        )
        org1_location = self._create_location(
            name="org1-location", organization=org1, is_estimated=True
        )
        org2_location = self._create_location(name="org2-location", organization=org2)
        org1_device = self._create_device(organization=org1)
        org2_device = self._create_device(organization=org2)
        self._create_object_location(content_object=org1_device, location=org1_location)
        self._create_object_location(content_object=org2_device, location=org2_location)

        with self.subTest("Test Estimated Location in Locations List"):
            path = reverse("geo_api:list_location")
            with self.assertNumQueries(4):
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 2)
            self.assertContains(response, org1_location.id)
            self.assertContains(response, org2_location.id)
            results_by_id = {item["id"]: item for item in response.data["results"]}
            self.assertIn("is_estimated", results_by_id[str(org1_location.id)])
            self.assertNotIn("is_estimated", results_by_id[str(org2_location.id)])

        with self.subTest("Test Estimated Location in Device Locations List"):
            path = reverse("geo_api:device_location", args=[org1_device.pk])
            with self.assertNumQueries(4):
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn("is_estimated", response.data["location"]["properties"])
            path = reverse("geo_api:device_location", args=[org2_device.pk])
            with self.assertNumQueries(4):
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("is_estimated", response.data["location"]["properties"])

        with self.subTest("Test Estimated Location in GeoJSON List"):
            path = reverse("geo_api:location_geojson")
            with self.assertNumQueries(3):
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 2)
            results_by_id = {item["id"]: item for item in response.data["features"]}
            location1_result = results_by_id[str(org1_location.id)]
            location2_result = results_by_id[str(org2_location.id)]
            self.assertIn("is_estimated", location1_result["properties"])
            self.assertTrue(location1_result["properties"]["is_estimated"])
            self.assertNotIn("is_estimated", location2_result["properties"])

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", False)
    def test_api_status_when_not_configured(self):
        org = self._get_org()
        location = self._create_location(name="org1-location", organization=org)
        device = self._create_device(organization=org)
        self._create_object_location(content_object=device, location=location)

        with self.subTest("Test Estimated status not in Locations List"):
            path = reverse("geo_api:list_location")
            with self.assertNumQueries(4):
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertContains(response, location.id)
            api_location = response.data["results"][0]
            self.assertNotIn("is_estimated", api_location)

        with self.subTest("Test Estimated status not in Device Locations List"):
            path = reverse("geo_api:device_location", args=[device.pk])
            with self.assertNumQueries(4):
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("is_estimated", response.data["location"]["properties"])

        with self.subTest("Test Estimated status not in GeoJSON Location List"):
            path = reverse("geo_api:location_geojson")
            with self.assertNumQueries(3):
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            location_features = response.data["features"][0]
            self.assertNotIn("is_estimated", location_features["properties"])

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_filter_list_api(self):
        org = self._get_org()
        location1 = self._create_location(
            name="location1", is_estimated=True, organization=org
        )
        location2 = self._create_location(
            name="location2", is_estimated=False, organization=org
        )
        location3 = self._create_location(
            name="location3", is_estimated=False, organization=org
        )
        device1 = self._create_device()
        device2 = self._create_device(
            name="11:22:33:44:55:66", mac_address="11:22:33:44:55:66"
        )
        self._create_object_location(content_object=device1, location=location1)
        self._create_object_location(content_object=device2, location=location2)
        path = reverse("geo_api:list_location")

        with self.subTest(
            "Test Estimated Location filter available in location list "
            "when WHOIS is configured"
        ):
            with self.assertNumQueries(4):
                response = self.client.get(path, {"is_estimated": True})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertContains(response, location1.id)
            self.assertNotContains(response, location2.id)
            self.assertNotContains(response, location3.id)

        with mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", False):
            with self.subTest(
                "Test Estimated Location filter not available in location list "
                "when WHOIS not configured"
            ):
                with self.assertNumQueries(4):
                    response = self.client.get(path, {"is_estimated": True})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["count"], 3)
                self.assertContains(response, location1.id)
                self.assertContains(response, location2.id)

        path = reverse("config_api:device_list")

        with self.subTest(
            "Test Estimated Location filter available in device list "
            "when WHOIS is configured"
        ):
            with self.assertNumQueries(3):
                response = self.client.get(path, {"geo_is_estimated": True})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertContains(response, device1.id)
            self.assertNotContains(response, device2.id)

        with mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", False):
            with self.subTest(
                "Test Estimated Location filter not available in device list "
                "when WHOIS not configured"
            ):
                with self.assertNumQueries(3):
                    response = self.client.get(path, {"geo_is_estimated": True})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["count"], 2)
                self.assertContains(response, device1.id)
                self.assertContains(response, device2.id)

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_location_admin_estimated_field(self):
        org = self._get_org()
        estimated_location = self._create_location(
            name="location1", is_estimated=True, organization=org
        )
        estimated_device = self._create_device()
        self._create_object_location(
            content_object=estimated_device, location=estimated_location
        )
        path = reverse("admin:geo_location_changelist")
        response = self.client.get(path)

        with self.subTest("Test location Admin estimated field displayed"):
            self.assertContains(response, "column-is_estimated")

        with self.subTest("Test location admin estimated field sorting enabled"):
            self.assertContains(response, "sortable column-is_estimated")

        with mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", False):
            response = self.client.get(path)
            with self.subTest(
                "Test location admin estimated field not displayed "
                "when WHOIS not configured"
            ):
                self.assertNotContains(response, "column-is_estimated")

            with self.subTest(
                "Test location admin estimated field sorting not enabled "
                "when WHOIS not configured"
            ):
                self.assertNotContains(response, "sortable column-is_estimated")

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_filter_admin(self):
        org = self._get_org()
        estimated_location = self._create_location(
            name="location1", is_estimated=True, organization=org
        )
        outdoor_location = self._create_location(name="location2", organization=org)
        indoor_location = self._create_location(
            name="location3", organization=org, type="indoor"
        )
        estimated_device = self._create_device()
        outdoor_device = self._create_device(
            name="11:22:33:44:55:66", mac_address="11:22:33:44:55:66"
        )
        indoor_device = self._create_device(
            name="11:22:33:44:55:77", mac_address="11:22:33:44:55:77"
        )
        self._create_object_location(
            content_object=estimated_device, location=estimated_location
        )
        self._create_object_location(
            content_object=outdoor_device, location=outdoor_location
        )
        self._create_object_location(
            content_object=indoor_device, location=indoor_location
        )
        path = reverse("admin:config_device_changelist")

        with self.subTest("Test All Locations Filter"):
            response = self.client.get(path)
            self.assertContains(response, estimated_device.id)
            self.assertContains(response, outdoor_device.id)
            self.assertContains(response, indoor_device.id)
            self.assertContains(response, "3 Devices")

        with self.subTest("Test Estimated Location Filter"):
            response = self.client.get(path, {"with_geo": "estimated"})
            self.assertContains(response, estimated_device.id)
            self.assertNotContains(response, outdoor_device.id)
            self.assertNotContains(response, indoor_device.id)
            self.assertContains(response, "1 Device")

        with self.subTest("Test Outdoor Location Filter"):
            response = self.client.get(path, {"with_geo": "outdoor"})
            self.assertContains(response, outdoor_device.id)
            self.assertNotContains(response, estimated_device.id)
            self.assertNotContains(response, indoor_device.id)
            self.assertContains(response, "1 Device")

        with self.subTest("Test Indoor Location Filter"):
            response = self.client.get(path, {"with_geo": "indoor"})
            self.assertContains(response, indoor_device.id)
            self.assertNotContains(response, outdoor_device.id)
            self.assertNotContains(response, estimated_device.id)
            self.assertContains(response, "1 Device")

        with self.subTest("Test No Location Filter"):
            response = self.client.get(path, {"with_geo": "false"})
            self.assertNotContains(response, indoor_device.id)
            self.assertNotContains(response, outdoor_device.id)
            self.assertNotContains(response, estimated_device.id)
            self.assertContains(response, "0 Devices")

        with mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", False):
            with self.subTest(
                "Test Estimated Location Admin specific filters not available"
                " when WHOIS not configured"
            ):
                for filter_value in ["estimated", "outdoor", "indoor"]:
                    with self.subTest(filter_value=filter_value):
                        response = self.client.get(path, {"with_geo": filter_value})
                        self.assertContains(response, estimated_device.id)
                        self.assertContains(response, outdoor_device.id)
                        self.assertContains(response, indoor_device.id)
                        self.assertContains(response, "3 Devices")


class TestEstimatedLocationCache(TestEstimatedLocationMixin, TestGeoMixin, TestCase):
    """Tests for caching behavior of OrganizationGeoSettings used by
    EstimatedLocationService.check_estimated_location_enabled."""

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_check_estimated_location_enabled_caches_result(self):
        org = self._get_org()
        cache_key = EstimatedLocationService.get_cache_key(org.pk)

        # When cache is empty, the function should fetch from DB and set cache
        with (
            mock.patch("django.core.cache.cache.get", return_value=None) as mocked_get,
            mock.patch("django.core.cache.cache.set") as mocked_set,
        ):
            result = EstimatedLocationService.check_estimated_location_enabled(org.pk)
            mocked_get.assert_called_with(cache_key)
            # cache.set should be called to store the org settings
            mocked_set.assert_called()
            self.assertEqual(result, org.geo_settings.estimated_location_enabled)

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_check_estimated_location_enabled_uses_cache(self):
        org = self._get_org()
        cache_key = EstimatedLocationService.get_cache_key(org.pk)

        # If cache.get returns an instance, no DB lookup should occur
        with (
            mock.patch(
                "django.core.cache.cache.get", return_value=org.geo_settings
            ) as mocked_get,
            mock.patch.object(
                OrganizationGeoSettings.objects,
                "get",
                side_effect=AssertionError("DB hit"),
            ),
        ):
            result = EstimatedLocationService.check_estimated_location_enabled(org.pk)
            mocked_get.assert_called_with(cache_key)
            self.assertEqual(result, org.geo_settings.estimated_location_enabled)

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_cache_invalidation_on_org_geo_settings_change(self):
        org = self._get_org()
        cache_key = EstimatedLocationService.get_cache_key(org.pk)

        with mock.patch("django.core.cache.cache.delete") as mocked_delete:
            # Save should invalidate cache
            org.geo_settings.estimated_location_enabled = (
                not org.geo_settings.estimated_location_enabled
            )
            org.geo_settings.save()
            mocked_delete.assert_called_with(cache_key)
            mocked_delete.reset_mock()
            # Delete should also invalidate cache
            org.geo_settings.delete()
            mocked_delete.assert_called_with(cache_key)


@override_settings(CACHES=LOCAL_MEMORY_CACHE)
class TestBSSIDEstimatedLocation(TestEstimatedLocationMixin, TestGeoMixin, TestCase):
    location_model = Location
    object_location_model = DeviceLocation

    def setUp(self):
        cache.clear()
        super().setUp()
        self.addCleanup(ContentType.objects.clear_cache)
        self.admin = self._get_admin()
        self.org = self._get_org()
        self.api_key = mock.patch.object(
            geo_settings, "GOOGLE_GEOLOCATION_API_KEY", "test-key"
        )
        self.api_key.start()
        self.addCleanup(self.api_key.stop)
        self.org.geo_settings.estimated_location_enabled = False
        self.org.geo_settings.bssid_estimated_location_enabled = True
        self.org.geo_settings.save()
        cache.clear()

    def test_organization_setting_requires_google_api_key(self):
        self.org.geo_settings.bssid_estimated_location_enabled = True
        with mock.patch.object(geo_settings, "GOOGLE_GEOLOCATION_API_KEY", ""):
            with self.assertRaises(ValidationError) as context_manager:
                self.org.geo_settings.full_clean()
        self.assertIn(
            "bssid_estimated_location_enabled",
            context_manager.exception.message_dict,
        )
        self.org.geo_settings.full_clean()

    @mock.patch("openwisp_controller.geo.estimated_location.utils.notify.send")
    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.geolocate_access_points"
    )
    @mock.patch(
        "openwisp_controller.geo.estimated_location.bssid.get_openwrt_connection"
    )
    def test_task_creates_estimated_location_without_command_history(
        self, mocked_connection, mocked_geolocate, mocked_notify
    ):
        connector = OpenWrt({"username": "root", "password": "password"}, ["127.0.0.1"])
        status = {"radio0": {"up": True, "disabled": False, "config": {}}}
        scan = {
            "results": [
                {"bssid": "94:65:2D:AA:BB:01", "signal": -45, "channel": 6},
                {"bssid": "94:65:2D:AA:BB:02", "signal": -50, "channel": 36},
                {"bssid": "94:65:2D:AA:BB:03", "signal": -60, "channel": 40},
            ]
        }

        def exec_command(command, **kwargs):
            if command == "ubus call network.wireless status":
                return json.dumps(status), 0
            if command == 'ubus call iwinfo scan \'{"device":"radio0"}\'':
                return json.dumps(scan), 0
            raise AssertionError(f"Unexpected command: {command}")

        with mock.patch.object(connector, "exec_command", side_effect=exec_command):
            connection = SimpleNamespace(
                connector_instance=connector, disconnect=lambda: None
            )
            mocked_connection.return_value = connection
            mocked_geolocate.return_value = Point(12.5, 45.5, srid=4326)
            device = self._create_device(
                name="bssid-device",
                mac_address="00:11:22:33:44:55",
                last_ip="10.0.0.10",
            )
            with self.captureOnCommitCallbacks(execute=True):
                manage_bssid_estimated_location(device.pk)

        device_location = DeviceLocation.objects.get(content_object=device)
        location = device_location.location
        self.assertTrue(location.is_estimated)
        self.assertEqual(location.geometry, Point(12.5, 45.5, srid=4326))
        self.assertEqual(location.name, "Estimated Location: bssid-device")
        self.assertTrue(device_location.bssid_estimated)
        self.assertEqual(Command.objects.count(), 0)
        mocked_notify.assert_called_once()
        notification = mocked_notify.call_args.kwargs
        self.assertEqual(notification["type"], "estimated_location_info")
        self.assertEqual(notification["level"], "info")
        self.assertIn("Estimated location", notification["message"])
        self.assertIn("estimated automatically", notification["description"])

    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.scan_bssid_access_points"
    )
    def test_task_skips_when_feature_disabled_or_missing_key(self, mocked_scan):
        device = self._create_device(
            name="disabled-device",
            mac_address="00:11:22:33:44:66",
            last_ip="10.0.0.11",
        )
        with self.subTest("Disabled for organization"):
            self.org.geo_settings.bssid_estimated_location_enabled = False
            self.org.geo_settings.save()
            manage_bssid_estimated_location(device.pk)
            mocked_scan.assert_not_called()
        with self.subTest("Missing Google API key"):
            self.org.geo_settings.bssid_estimated_location_enabled = True
            self.org.geo_settings.save()
            with mock.patch.object(geo_settings, "GOOGLE_GEOLOCATION_API_KEY", ""):
                manage_bssid_estimated_location(device.pk)
            mocked_scan.assert_not_called()
        self.assertFalse(DeviceLocation.objects.filter(content_object=device).exists())

    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.scan_bssid_access_points"
    )
    def test_task_skips_deactivated_device_and_manual_location(self, mocked_scan):
        with self.subTest("Deactivated device"):
            device = self._create_device(
                name="deactivated-device",
                mac_address="00:11:22:33:44:77",
                last_ip="10.0.0.12",
            )
            device.deactivate()
            manage_bssid_estimated_location(device.pk)
            mocked_scan.assert_not_called()
        with self.subTest("Manually set location"):
            device = self._create_device(
                name="manual-device",
                mac_address="00:11:22:33:44:88",
                last_ip="10.0.0.13",
            )
            manual_point = Point(1, 2, srid=4326)
            location = self._create_location(
                name="Manual location",
                organization=self.org,
                geometry=manual_point,
            )
            self._create_object_location(content_object=device, location=location)
            manage_bssid_estimated_location(device.pk)
            mocked_scan.assert_not_called()
            location.refresh_from_db()
            self.assertEqual(location.geometry, manual_point)
            self.assertFalse(location.is_estimated)

    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.geolocate_access_points"
    )
    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.scan_bssid_access_points"
    )
    def test_task_exits_with_too_few_access_points(self, mocked_scan, mocked_geolocate):
        mocked_scan.return_value = [
            {"bssid": "AA:BB:CC:DD:EE:01", "signal": -45},
            {"bssid": "AA:BB:CC:DD:EE:02", "signal": -50},
        ]
        mocked_geolocate.return_value = None
        device = self._create_device(
            name="few-bssids-device",
            mac_address="00:11:22:33:44:99",
            last_ip="10.0.0.14",
        )
        manage_bssid_estimated_location(device.pk)
        self.assertFalse(DeviceLocation.objects.filter(content_object=device).exists())

    @mock.patch.object(manage_bssid_estimated_location, "retry")
    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.scan_bssid_access_points"
    )
    def test_task_retries_scan_failures_up_to_ten_times(
        self, mocked_scan, mocked_retry
    ):
        mocked_scan.side_effect = WifiScanError("scan failed")
        mocked_retry.side_effect = WifiScanError("retry")
        device = self._create_device(
            name="retry-device",
            mac_address="00:11:22:33:44:aa",
            last_ip="10.0.0.15",
        )
        with self.assertRaises(WifiScanError):
            manage_bssid_estimated_location(device.pk)
        mocked_retry.assert_called_once()
        self.assertIsInstance(mocked_retry.call_args.kwargs["exc"], WifiScanError)
        self.assertEqual(mocked_retry.call_args.kwargs["countdown"], 60)
        self.assertEqual(manage_bssid_estimated_location.max_retries, 10)

    @mock.patch("openwisp_controller.geo.estimated_location.utils.notify.send")
    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.geolocate_access_points"
    )
    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.scan_bssid_access_points"
    )
    def test_bssid_improves_shared_estimated_location(
        self, mocked_scan, mocked_geolocate, mocked_notify
    ):
        mocked_scan.return_value = [
            {"bssid": "AA:BB:CC:DD:EE:01", "signal": -45, "channel": 6},
            {"bssid": "AA:BB:CC:DD:EE:02", "signal": -50, "channel": 36},
            {"bssid": "AA:BB:CC:DD:EE:03", "signal": -60, "channel": 40},
        ]
        new_point = Point(11.1, 46.2, srid=4326)
        mocked_geolocate.return_value = new_point
        device1 = self._create_device(
            name="shared-device-1",
            mac_address="00:11:22:33:44:bb",
            last_ip="172.217.22.14",
        )
        device2 = self._create_device(
            name="shared-device-2",
            mac_address="00:11:22:33:44:cc",
            last_ip="172.217.22.14",
        )
        shared_location = self._create_location(
            name="Shared estimated location",
            organization=self.org,
            geometry=Point(1, 2, srid=4326),
            is_estimated=True,
        )
        self._create_object_location(content_object=device1, location=shared_location)
        self._create_object_location(content_object=device2, location=shared_location)

        with self.captureOnCommitCallbacks(execute=True):
            manage_bssid_estimated_location(device1.pk)

        shared_location.refresh_from_db()
        self.assertEqual(shared_location.geometry, new_point)
        self.assertEqual(Location.objects.count(), 1)
        self.assertEqual(device2.devicelocation.location_id, shared_location.pk)
        mocked_notify.assert_not_called()

    @mock.patch("openwisp_controller.geo.estimated_location.utils.notify.send")
    @mock.patch.object(EstimatedLocationService, "update_from_whois", autospec=True)
    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.geolocate_access_points"
    )
    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.scan_bssid_access_points"
    )
    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_whois_flow_uses_bssid_first_when_both_enabled(
        self,
        mocked_scan,
        mocked_geolocate,
        mocked_whois_update,
        mocked_notify,
    ):
        self.org.geo_settings.estimated_location_enabled = True
        self.org.geo_settings.save()
        whois = self._create_whois_info(
            ip_address="172.217.22.15", coordinates=Point(2, 3, srid=4326)
        )
        device = self._create_device(
            name="both-features-device",
            mac_address="00:11:22:33:44:dd",
            last_ip=whois.ip_address,
        )
        mocked_scan.return_value = [
            {"bssid": "AA:BB:CC:DD:EE:01", "signal": -45, "channel": 6},
            {"bssid": "AA:BB:CC:DD:EE:02", "signal": -50, "channel": 36},
            {"bssid": "AA:BB:CC:DD:EE:03", "signal": -60, "channel": 40},
        ]
        bssid_point = Point(12, 45, srid=4326)
        mocked_geolocate.return_value = bssid_point
        with self.captureOnCommitCallbacks(execute=True):
            manage_estimated_locations(device.pk, device.last_ip)
        location = device.devicelocation.location
        self.assertEqual(location.geometry, bssid_point)
        self.assertTrue(device.devicelocation.bssid_estimated)
        mocked_notify.assert_called_once()
        mocked_whois_update.assert_not_called()

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.scan_bssid_access_points"
    )
    def test_whois_fallback_keeps_geoip_location_and_sharing(self, mocked_scan):
        self.org.geo_settings.estimated_location_enabled = True
        self.org.geo_settings.save()
        mocked_scan.return_value = []
        whois = self._create_whois_info(
            ip_address="172.217.22.16", coordinates=Point(2, 3, srid=4326)
        )
        device1 = self._create_device(
            name="fallback-device-1",
            mac_address="00:11:22:33:44:ee",
            last_ip=whois.ip_address,
        )
        device2 = self._create_device(
            name="fallback-device-2",
            mac_address="00:11:22:33:44:ff",
            last_ip=whois.ip_address,
        )
        with self.captureOnCommitCallbacks(execute=True):
            manage_estimated_locations(device1.pk, device1.last_ip)
        location = device1.devicelocation.location
        self.assertEqual(location.geometry, Point(2, 3, srid=4326))
        self.assertFalse(device1.devicelocation.bssid_estimated)
        with self.captureOnCommitCallbacks(execute=True):
            manage_estimated_locations(device2.pk, device2.last_ip)
        self.assertEqual(
            device2.devicelocation.location_id, device1.devicelocation.location_id
        )

    @mock.patch.object(EstimatedLocationService, "trigger_bssid_location_task")
    def test_device_creation_triggers_bssid_task(self, mocked_trigger):
        device = self._create_device(
            name="trigger-device",
            mac_address="00:11:22:33:44:ab",
            last_ip="10.0.0.16",
        )
        mocked_trigger.assert_called_once_with(notify=True)
        mocked_trigger.reset_mock()
        device.last_ip = "10.0.0.17"
        device.save()
        mocked_trigger.assert_called_once_with(notify=True)

    @mock.patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_connection_working_triggers_bssid_when_whois_enabled(self):
        with mock.patch.object(
            EstimatedLocationService, "trigger_bssid_location_task"
        ) as mocked_trigger:
            device = self._create_device(
                name="working-connection-device",
                mac_address="00:11:22:33:44:bc",
                last_ip="172.217.22.17",
            )
            mocked_trigger.reset_mock()
            service = EstimatedLocationService(device)
            self.assertTrue(service.should_defer_to_whois())
            is_working_changed_handler(
                None,
                instance=SimpleNamespace(device=device),
                is_working=True,
            )
            mocked_trigger.assert_called_once_with()

    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.current_app.send_task"
    )
    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.scan_bssid_access_points"
    )
    def test_forced_bssid_retry_preserves_force(self, mocked_scan, mocked_send):
        self.org.geo_settings.estimated_location_enabled = False
        self.org.geo_settings.save()
        device = self._create_device(
            name="forced-retry-device",
            mac_address="00:11:22:33:44:bd",
            last_ip="172.217.22.18",
        )
        location = self._create_location(
            name="Existing estimated location",
            organization=self.org,
            geometry=Point(1, 2, srid=4326),
            is_estimated=True,
        )
        self._create_object_location(content_object=device, location=location)
        DeviceLocation.objects.filter(content_object=device).update(
            bssid_estimated=True
        )
        mocked_scan.side_effect = WifiScanError("scan failed")
        manage_estimated_locations(device.pk, device.last_ip, force_bssid=True)
        mocked_send.assert_called_once()
        kwargs = mocked_send.call_args.kwargs
        self.assertEqual(kwargs["kwargs"]["force"], True)
        self.assertEqual(kwargs["kwargs"]["retry_count"], 1)
        self.assertEqual(kwargs["countdown"], 60)

    @mock.patch.object(manage_bssid_estimated_location, "retry")
    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.scan_bssid_access_points"
    )
    def test_transport_error_is_retried(self, mocked_scan, mocked_retry):
        mocked_scan.side_effect = socket.timeout("ssh read timed out")
        mocked_retry.side_effect = socket.timeout("retry")
        device = self._create_device(
            name="transport-error-device",
            mac_address="00:11:22:33:44:be",
            last_ip="10.0.0.18",
        )
        with self.assertRaises(socket.timeout):
            manage_bssid_estimated_location(device.pk)
        mocked_retry.assert_called_once()
        self.assertIsInstance(mocked_retry.call_args.kwargs["exc"], socket.timeout)

    @mock.patch.object(manage_bssid_estimated_location, "retry")
    @mock.patch(
        "openwisp_controller.geo.estimated_location.tasks.scan_bssid_access_points"
    )
    def test_task_stops_when_retry_budget_is_exhausted(self, mocked_scan, mocked_retry):
        mocked_scan.side_effect = WifiScanError("scan failed")
        device = self._create_device(
            name="exhausted-retry-device",
            mac_address="00:11:22:33:44:c1",
            last_ip="10.0.0.19",
        )
        manage_bssid_estimated_location(device.pk, retry_count=BSSID_MAX_RETRIES)
        mocked_retry.assert_not_called()

    def test_bssid_joins_shared_location_after_ip_change(self):
        shared_ip = "172.217.22.19"
        device1 = self._create_device(
            name="shared-bssid-device-1",
            mac_address="00:11:22:33:44:bf",
            last_ip=shared_ip,
        )
        device2 = self._create_device(
            name="shared-bssid-device-2",
            mac_address="00:11:22:33:44:c0",
            last_ip="172.217.22.20",
        )
        shared_location = self._create_location(
            name="Shared BSSID location",
            organization=self.org,
            geometry=Point(7, 8, srid=4326),
            is_estimated=True,
        )
        old_location = self._create_location(
            name="Old BSSID location",
            organization=self.org,
            geometry=Point(3, 4, srid=4326),
            is_estimated=True,
        )
        self._create_object_location(content_object=device1, location=shared_location)
        self._create_object_location(content_object=device2, location=old_location)
        DeviceLocation.objects.filter(content_object__in=[device1, device2]).update(
            bssid_estimated=True
        )
        device2.last_ip = shared_ip
        device2.save()
        EstimatedLocationService(device2).update_from_bssid(
            Point(7, 8, srid=4326), notify=False, force=True
        )
        device2.refresh_from_db()
        self.assertEqual(device2.devicelocation.location_id, shared_location.pk)
        self.assertFalse(Location.objects.filter(pk=old_location.pk).exists())

    def test_bssid_result_discarded_when_ip_changed_during_scan(self):
        device = self._create_device(
            name="scan-ip-device",
            mac_address="00:11:22:33:44:d1",
            last_ip="10.0.0.10",
        )
        result = EstimatedLocationService(device).update_from_bssid(
            Point(1, 2, srid=4326), notify=False, force=True, scan_ip="10.0.0.9"
        )
        self.assertFalse(result)
        self.assertFalse(
            DeviceLocation.objects.filter(content_object_id=device.pk).exists()
        )

    def test_bssid_result_discarded_when_none_ip_becomes_set_during_scan(self):
        device = self._create_device(
            name="none-ip-device",
            mac_address="00:11:22:33:44:e1",
            last_ip=None,
        )
        device.last_ip = "10.0.0.11"
        device.save()
        # scan_ip is a captured None (the device had no IP when the scan began),
        # not an omitted argument; a None-to-IP change must also discard the result.
        result = EstimatedLocationService(device).update_from_bssid(
            Point(1, 2, srid=4326), notify=False, force=True, scan_ip=None
        )
        self.assertFalse(result)
        self.assertFalse(
            DeviceLocation.objects.filter(content_object_id=device.pk).exists()
        )

    def test_moved_device_detaches_from_shared_location(self):
        staying_device = self._create_device(
            name="staying-device",
            mac_address="00:11:22:33:44:d2",
            last_ip="172.217.22.31",
        )
        moved_device = self._create_device(
            name="moved-device",
            mac_address="00:11:22:33:44:d3",
            last_ip="172.217.22.32",
        )
        shared_location = self._create_location(
            name="Previously shared location",
            organization=self.org,
            geometry=Point(1, 2, srid=4326),
            is_estimated=True,
        )
        self._create_object_location(
            content_object=staying_device, location=shared_location
        )
        self._create_object_location(
            content_object=moved_device, location=shared_location
        )
        DeviceLocation.objects.filter(
            content_object_id__in=[staying_device.pk, moved_device.pk]
        ).update(bssid_estimated=True)
        result = EstimatedLocationService(moved_device).update_from_bssid(
            Point(3, 4, srid=4326), notify=False, force=True
        )
        self.assertTrue(result)
        moved_location_id = DeviceLocation.objects.get(
            content_object_id=moved_device.pk
        ).location_id
        self.assertNotEqual(moved_location_id, shared_location.pk)
        shared_location.refresh_from_db()
        self.assertEqual(shared_location.geometry, Point(1, 2, srid=4326))
        self.assertEqual(
            DeviceLocation.objects.get(content_object_id=staying_device.pk).location_id,
            shared_location.pk,
        )

    @mock.patch("openwisp_controller.geo.estimated_location.utils.notify.send")
    def test_bssid_conflict_with_distinct_peer_locations(self, mocked_notify):
        shared_ip = "172.217.22.33"
        device = self._create_device(
            name="conflict-device",
            mac_address="00:11:22:33:44:d4",
            last_ip=shared_ip,
        )
        locations = [
            self._create_location(
                name=f"Peer location {index}",
                organization=self.org,
                geometry=Point(index, index, srid=4326),
                is_estimated=True,
            )
            for index in (1, 2)
        ]
        peers = [
            self._create_device(
                name=f"peer-device-{index}",
                mac_address=f"00:11:22:33:44:d{index + 5}",
                last_ip=shared_ip,
            )
            for index in (1, 2, 3)
        ]
        self._create_object_location(content_object=peers[0], location=locations[0])
        self._create_object_location(content_object=peers[1], location=locations[0])
        self._create_object_location(content_object=peers[2], location=locations[1])
        result = EstimatedLocationService(device).update_from_bssid(
            Point(5, 6, srid=4326), notify=False, force=True
        )
        self.assertFalse(result)
        self.assertFalse(
            DeviceLocation.objects.filter(content_object_id=device.pk).exists()
        )

    def test_shared_manual_location_replaces_estimated_location(self):
        shared_ip = "172.217.22.34"
        peer = self._create_device(
            name="manual-peer-device",
            mac_address="00:11:22:33:44:d8",
            last_ip=shared_ip,
        )
        device = self._create_device(
            name="estimated-device",
            mac_address="00:11:22:33:44:d9",
            last_ip=shared_ip,
        )
        manual_location = self._create_location(
            name="Shared manual location",
            organization=self.org,
            geometry=Point(7, 8, srid=4326),
            is_estimated=False,
        )
        estimated_location = self._create_location(
            name="Own estimated location",
            organization=self.org,
            geometry=Point(1, 2, srid=4326),
            is_estimated=True,
        )
        self._create_object_location(content_object=peer, location=manual_location)
        self._create_object_location(content_object=device, location=estimated_location)
        DeviceLocation.objects.filter(content_object_id=device.pk).update(
            bssid_estimated=True
        )
        result = EstimatedLocationService(device).update_from_bssid(
            Point(9, 9, srid=4326), notify=False, force=True
        )
        self.assertFalse(result)
        device_location = DeviceLocation.objects.get(content_object_id=device.pk)
        self.assertEqual(device_location.location_id, manual_location.pk)
        self.assertFalse(device_location.bssid_estimated)
        self.assertFalse(Location.objects.filter(pk=estimated_location.pk).exists())


class TestBSSIDGeolocationHelpers(TestCase):
    def test_global_bssid_setting_requires_google_api_key(self):
        with override_settings(
            OPENWISP_CONTROLLER_BSSID_ESTIMATED_LOCATION_ENABLED=True,
            OPENWISP_CONTROLLER_GOOGLE_GEOLOCATION_API_KEY="",
        ):
            with self.assertRaises(ImproperlyConfigured):
                importlib.reload(geo_settings)
        importlib.reload(geo_settings)

    def test_google_request_payload_and_response(self):
        access_points = [
            {"bssid": "AA:BB:CC:DD:EE:01", "signal": -45, "channel": 6},
            {"bssid": "AA:BB:CC:DD:EE:02", "signal": -50, "channel": 36},
            {"bssid": "AA:BB:CC:DD:EE:03", "signal": -60},
        ]
        response = mock.MagicMock()
        response.json.return_value = {
            "location": {"lat": 45.5, "lng": 12.5},
            "accuracy": 25,
        }
        with (
            mock.patch.object(geo_settings, "GOOGLE_GEOLOCATION_API_KEY", "test-key"),
            mock.patch.object(
                bssid_module, "retryable_request", return_value=response
            ) as mocked_request,
        ):
            coordinates = bssid_module.geolocate_access_points(access_points)
        self.assertEqual(coordinates, Point(12.5, 45.5, srid=4326))
        response.raise_for_status.assert_called_once_with()
        request_kwargs = mocked_request.call_args.kwargs
        self.assertEqual(request_kwargs["url"], bssid_module.GOOGLE_GEOLOCATION_URL)
        self.assertEqual(request_kwargs["params"], {"key": "test-key"})
        self.assertEqual(request_kwargs["max_retries"], 10)
        self.assertEqual(request_kwargs["backoff_factor"], 1)
        self.assertFalse(request_kwargs["json"]["considerIp"])
        self.assertEqual(
            request_kwargs["json"]["wifiAccessPoints"],
            [
                {
                    "macAddress": "AA:BB:CC:DD:EE:01",
                    "signalStrength": -45,
                    "channel": 6,
                },
                {
                    "macAddress": "AA:BB:CC:DD:EE:02",
                    "signalStrength": -50,
                    "channel": 36,
                },
                {"macAddress": "AA:BB:CC:DD:EE:03", "signalStrength": -60},
            ],
        )
        self.assertNotIn("ssid", str(request_kwargs["json"]).lower())

    def test_google_request_skipped_with_too_few_access_points(self):
        with mock.patch.object(bssid_module, "retryable_request") as mocked_request:
            result = bssid_module.geolocate_access_points(
                [
                    {"bssid": "AA:BB:CC:DD:EE:01"},
                    {"bssid": "AA:BB:CC:DD:EE:02"},
                ]
            )
        self.assertIsNone(result)
        mocked_request.assert_not_called()

    def test_scan_disconnects_after_scanning(self):
        device = mock.MagicMock(pk="device-pk")
        connection = mock.MagicMock()
        connection.connector_instance.supports_bssid_scan = True
        connection.connector_instance.scan_bssids.return_value = [
            {"bssid": "AA:BB:CC:DD:EE:01", "signal": -45},
            {"bssid": "AA:BB:CC:DD:EE:02", "signal": -50},
            {"bssid": "AA:BB:CC:DD:EE:03", "signal": -60},
        ]
        with mock.patch.object(
            bssid_module, "get_openwrt_connection", return_value=connection
        ):
            results = bssid_module.scan_bssid_access_points(device)
        self.assertEqual(len(results), 3)
        connection.connector_instance.scan_bssids.assert_called_once_with(
            max_results=bssid_module.MAX_BSSIDS
        )
        connection.disconnect.assert_called_once_with()

    @mock.patch.object(bssid_module, "get_openwrt_update_strategy", return_value=None)
    def test_get_openwrt_connection_none_without_strategy(self, mocked_strategy):
        device = mock.MagicMock(pk="device-pk")
        self.assertIsNone(bssid_module.get_openwrt_connection(device))

    @mock.patch.object(bssid_module, "load_model")
    @mock.patch.object(
        bssid_module, "get_openwrt_update_strategy", return_value="strategy"
    )
    def test_get_openwrt_connection_returns_working_connection(
        self, mocked_strategy, mocked_load
    ):
        device = mock.MagicMock(pk="device-pk")
        connection = object()
        DeviceConnection = mock.Mock()
        DeviceConnection.get_working_connection.return_value = connection
        mocked_load.return_value = DeviceConnection
        result = bssid_module.get_openwrt_connection(device)
        self.assertIs(result, connection)
        DeviceConnection.get_working_connection.assert_called_once_with(
            device, update_strategy="strategy"
        )

    @mock.patch.object(bssid_module, "load_model")
    @mock.patch.object(
        bssid_module, "get_openwrt_update_strategy", return_value="strategy"
    )
    def test_get_openwrt_connection_handles_no_connection_error(
        self, mocked_strategy, mocked_load
    ):
        device = mock.MagicMock(pk="device-pk")
        DeviceConnection = mock.Mock()
        DeviceConnection.get_working_connection.side_effect = (
            NoWorkingDeviceConnectionError(None)
        )
        mocked_load.return_value = DeviceConnection
        self.assertIsNone(bssid_module.get_openwrt_connection(device))
        DeviceConnection.get_working_connection.side_effect = (
            NoWorkingDeviceConnectionError(object())
        )
        with self.assertRaises(NoWorkingDeviceConnectionError):
            bssid_module.get_openwrt_connection(device)
