from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django_loci.tests.base.test_admin_inline import BaseTestAdminInline
from swapper import load_model

from ...config.tests.utils import TestDeviceAdminMixin
from .utils import TestGeoMixin

Device = load_model("config", "Device")
DeviceGroup = load_model("config", "DeviceGroup")
Location = load_model("geo", "Location")
FloorPlan = load_model("geo", "FloorPlan")
DeviceLocation = load_model("geo", "DeviceLocation")
DeviceGroupLocation = load_model("geo", "DeviceGroupLocation")


class TestAdminInline(
    TestDeviceAdminMixin, TestGeoMixin, BaseTestAdminInline, TestCase
):
    app_label = "geo"
    object_model = Device
    location_model = Location
    floorplan_model = FloorPlan
    object_location_model = DeviceLocation
    user_model = get_user_model()

    inline_field_prefix = "devicelocation"

    def setUp(self):
        self.organization = self._create_organization()

    @classmethod
    def _get_prefix(cls):
        return cls.inline_field_prefix

    @property
    def params(self):
        params = self.__class__._get_params()
        device_params = self._device_params.copy()
        device_params["config-TOTAL_FORMS"] = 0
        device_params["organization"] = self.organization.pk
        for key in list(device_params):
            if key.startswith("config-0-"):
                del device_params[key]
        params.update(device_params)
        return params

    @mock.patch("openwisp_controller.config.settings.HARDWARE_ID_AS_NAME", False)
    def test_add_mobile(self):
        self._login_as_admin()
        prefix = self._get_prefix()
        params = self.params
        params.update(
            {
                "name": "test-add-mobile",
                "{0}-0-type".format(prefix): "outdoor",
                "{0}-0-is_mobile".format(prefix): True,
                "{0}-0-location_selection".format(prefix): "new",
                "{0}-0-name".format(prefix): "",
                "{0}-0-address".format(prefix): "",
                "{0}-0-geometry".format(prefix): "",
            }
        )
        self.assertEqual(self.location_model.objects.count(), 0)
        res = self.client.post(reverse(self.add_url), params, follow=True)
        self.assertNotContains(res, "errors")
        self.assertEqual(self.location_model.objects.filter(is_mobile=True).count(), 1)
        self.assertEqual(self.object_location_model.objects.count(), 1)
        loc = self.location_model.objects.first()
        self.assertEqual(
            loc.objectlocation_set.first().content_object.name, params["name"]
        )
        self.assertEqual(loc.name, params["name"])

    def test_device_group_location_admin_inline(self):
        self._login_as_admin()
        loc = self._create_location(organization=self.organization)
        add_url = reverse(f"admin:{DeviceGroup._meta.app_label}_devicegroup_add")
        res = self.client.get(add_url)
        self.assertContains(res, "devicegrouplocation")
        params = {
            "name": "group-with-geo",
            "organization": self.organization.pk,
            "description": "",
            "context": "{}",
            "meta_data": "{}",
            "devicegrouplocation-TOTAL_FORMS": 1,
            "devicegrouplocation-INITIAL_FORMS": 0,
            "devicegrouplocation-MIN_NUM_FORMS": 0,
            "devicegrouplocation-MAX_NUM_FORMS": 1,
            "devicegrouplocation-0-location_selection": "existing",
            "devicegrouplocation-0-type": "outdoor",
            "devicegrouplocation-0-location": loc.pk,
            "devicegrouplocation-0-name": loc.name,
            "devicegrouplocation-0-address": loc.address,
            "devicegrouplocation-0-geometry": loc.geometry.geojson,
        }
        res = self.client.post(add_url, params, follow=True)
        self.assertNotContains(res, "errors")
        group = DeviceGroup.objects.get(name="group-with-geo")
        dgl = DeviceGroupLocation.objects.get(content_object=group)
        self.assertEqual(dgl.location, loc)

    def test_add_device_with_group_location_and_manual_inline(self):
        self._login_as_admin()
        group_loc = self._create_location(
            name="group-loc", organization=self.organization
        )
        manual_loc = self._create_location(
            name="manual-loc", organization=self.organization
        )
        group = DeviceGroup.objects.create(
            name="group-with-loc", organization=self.organization
        )
        DeviceGroupLocation.objects.create(content_object=group, location=group_loc)
        params = self.params
        params.update(
            {
                "name": "device-with-group-and-manual",
                "group": group.pk,
                "devicelocation-0-location_selection": "existing",
                "devicelocation-0-type": "outdoor",
                "devicelocation-0-location": manual_loc.pk,
                "devicelocation-0-name": manual_loc.name,
                "devicelocation-0-address": manual_loc.address,
                "devicelocation-0-geometry": manual_loc.geometry.geojson,
            }
        )
        res = self.client.post(reverse(self.add_url), params, follow=True)
        self.assertNotContains(res, "errors")
        device = Device.objects.get(name="device-with-group-and-manual")
        dl = DeviceLocation.objects.get(content_object=device)
        self.assertEqual(dl.location, manual_loc)

    def test_add_device_with_group_location_and_empty_inline(self):
        self._login_as_admin()
        group_loc = self._create_location(
            name="group-loc-empty", organization=self.organization
        )
        group = DeviceGroup.objects.create(
            name="group-with-loc-empty", organization=self.organization
        )
        DeviceGroupLocation.objects.create(content_object=group, location=group_loc)
        params = self.params
        params.update(
            {
                "name": "device-with-group-only",
                "group": group.pk,
                "devicelocation-0-location_selection": "",
                "devicelocation-0-type": "",
                "devicelocation-0-is_mobile": False,
                "devicelocation-0-location": "",
                "devicelocation-0-name": "",
                "devicelocation-0-address": "",
                "devicelocation-0-geometry": "",
            }
        )
        res = self.client.post(reverse(self.add_url), params, follow=True)
        self.assertNotContains(res, "errors")
        device = Device.objects.get(name="device-with-group-only")
        dl = DeviceLocation.objects.get(content_object=device)
        self.assertEqual(dl.location, group_loc)

    def test_device_group_location_admin_inline_administrator(self):
        Group = load_model("openwisp_users", "Group")
        OrganizationUser = load_model("openwisp_users", "OrganizationUser")
        admin = self.user_model.objects.create_user(
            username="org-admin",
            password="password",
            email="org-admin@example.com",
            is_staff=True,
        )
        admin.groups.add(Group.objects.get(name="Administrator"))
        OrganizationUser.objects.create(
            user=admin, organization=self.organization, is_admin=True
        )
        self.client.force_login(admin)
        add_url = reverse(f"admin:{DeviceGroup._meta.app_label}_devicegroup_add")
        res = self.client.get(add_url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "devicegrouplocation")


del BaseTestAdminInline
