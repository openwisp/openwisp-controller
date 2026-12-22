from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TestCase
from django_loci.tests.base.test_models import BaseTestModels
from swapper import load_model

from .utils import TestGeoMixin

Device = load_model("config", "Device")
DeviceGroup = load_model("config", "DeviceGroup")
Location = load_model("geo", "Location")
FloorPlan = load_model("geo", "FloorPlan")
DeviceLocation = load_model("geo", "DeviceLocation")
DeviceGroupLocation = load_model("geo", "DeviceGroupLocation")


class TestModels(TestGeoMixin, BaseTestModels, TestCase):
    object_model = Device
    location_model = Location
    floorplan_model = FloorPlan
    object_location_model = DeviceLocation

    def test_floorplan_location_validation(self):
        fl = self._create_floorplan()
        fl.location = None
        self.assertFalse(hasattr(fl, "location"))
        try:
            fl.full_clean()
        except ValidationError as e:
            self.assertIn("location", e.message_dict)
        else:
            self.fail("ValidationError not raised")

    def test_device_group_location_org_validation(self):
        org1 = self._create_organization(name="org1")
        org2 = self._create_organization(name="org2")
        group = DeviceGroup.objects.create(name="group-org1", organization=org1)
        loc = self._create_location(organization=org2)
        dgl = DeviceGroupLocation(content_object=group, location=loc)
        with self.assertRaises(ValidationError) as ctx:
            dgl.full_clean()
        self.assertIn("location", ctx.exception.message_dict)

    def test_device_group_location_auto_assigned_on_device_create_and_update(self):
        org = self._create_organization()
        loc = self._create_location(organization=org, type="indoor")
        floorplan = self._create_floorplan(location=loc)
        group = DeviceGroup.objects.create(name="group-with-loc", organization=org)
        DeviceGroupLocation.objects.create(
            content_object=group,
            location=loc,
            floorplan=floorplan,
            indoor="-140.38620,40.369227",
        )

        # Assigned on device creation
        device1 = Device.objects.create(
            name="device-create",
            mac_address="00:11:22:33:44:01",
            hardware_id="1111",
            organization=org,
            group=group,
        )
        dl1 = DeviceLocation.objects.get(content_object=device1)
        self.assertEqual(dl1.location, loc)
        self.assertEqual(dl1.floorplan, floorplan)
        self.assertEqual(dl1.indoor, "-140.38620,40.369227")

        # Assigned on device group update
        device2 = Device.objects.create(
            name="device-update",
            mac_address="00:11:22:33:44:02",
            hardware_id="2222",
            organization=org,
        )
        self.assertFalse(DeviceLocation.objects.filter(content_object=device2).exists())
        device2.group = group
        device2.save()
        dl2 = DeviceLocation.objects.get(content_object=device2)
        self.assertEqual(dl2.location, loc)
        self.assertEqual(dl2.floorplan, floorplan)

    def test_device_group_location_assigned_with_deferred_group_field(self):
        org = self._create_organization()
        loc = self._create_location(organization=org)
        group = DeviceGroup.objects.create(name="group-with-loc", organization=org)
        DeviceGroupLocation.objects.create(content_object=group, location=loc)
        device = Device.objects.create(
            name="deferred",
            mac_address="00:11:22:33:44:09",
            hardware_id="9999",
            organization=org,
        )
        device = Device.objects.only("id").get(pk=device.pk)
        device.group = group
        device.save(update_fields=["group"])
        self.assertEqual(
            DeviceLocation.objects.get(content_object=device).location, loc
        )

    def test_device_group_location_preserves_existing_device_location(self):
        org = self._create_organization()
        manual_loc = self._create_location(name="manual-loc", organization=org)
        group_loc = self._create_location(name="group-loc", organization=org)
        group = DeviceGroup.objects.create(name="group-with-loc", organization=org)
        DeviceGroupLocation.objects.create(content_object=group, location=group_loc)
        device = Device.objects.create(
            name="device-manual",
            mac_address="00:11:22:33:44:03",
            hardware_id="3333",
            organization=org,
        )
        DeviceLocation.objects.create(content_object=device, location=manual_loc)

        device.group = group
        device.save()
        dl = DeviceLocation.objects.get(content_object=device)
        self.assertEqual(dl.location, manual_loc)

    def test_device_group_location_populates_null_device_location(self):
        org = self._create_organization()
        group_loc = self._create_location(name="group-loc", organization=org)
        group = DeviceGroup.objects.create(name="group-with-loc", organization=org)
        DeviceGroupLocation.objects.create(content_object=group, location=group_loc)
        device = Device.objects.create(
            name="device-null-loc",
            mac_address="00:11:22:33:44:05",
            hardware_id="5555",
            organization=org,
        )
        DeviceLocation.objects.create(content_object=device, location=None)

        device.group = group
        device.save()
        dl = DeviceLocation.objects.get(content_object=device)
        self.assertEqual(dl.location, group_loc)

    def test_device_group_location_preserves_concurrent_manual_location(self):
        org = self._create_organization()
        group_loc = self._create_location(name="group-loc", organization=org)
        manual_loc = self._create_location(name="manual-loc", organization=org)
        group = DeviceGroup.objects.create(name="group-with-loc", organization=org)
        DeviceGroupLocation.objects.create(content_object=group, location=group_loc)
        device = Device.objects.create(
            name="device-concurrent-loc",
            mac_address="00:11:22:33:44:06",
            hardware_id="6666",
            organization=org,
        )
        DeviceLocation.objects.create(content_object=device, location=None)

        orig_get_or_create = DeviceLocation.objects.get_or_create

        def get_or_create_with_concurrent_update(*args, **kwargs):
            dl, created = orig_get_or_create(*args, **kwargs)
            DeviceLocation.objects.filter(pk=dl.pk).update(location=manual_loc)
            return dl, created

        with mock.patch.object(
            DeviceLocation.objects,
            "get_or_create",
            side_effect=get_or_create_with_concurrent_update,
        ):
            device.group = group
            device.save()

        dl = DeviceLocation.objects.get(content_object=device)
        self.assertEqual(dl.location, manual_loc)

    def test_device_group_location_not_assigned_when_group_not_persisted(self):
        org = self._create_organization()
        group_loc = self._create_location(name="group-loc", organization=org)
        group = DeviceGroup.objects.create(name="group-with-loc", organization=org)
        DeviceGroupLocation.objects.create(content_object=group, location=group_loc)
        device = Device.objects.create(
            name="device-unpersisted-group",
            mac_address="00:11:22:33:44:07",
            hardware_id="7777",
            organization=org,
        )

        device.group = group
        device.name = "device-unpersisted-group-renamed"
        device.save(update_fields=["name"])
        self.assertFalse(DeviceLocation.objects.filter(content_object=device).exists())

    def test_device_group_without_location_does_not_create_device_location(self):
        org = self._create_organization()
        group = DeviceGroup.objects.create(name="group-no-loc", organization=org)
        device = Device.objects.create(
            name="device-no-loc",
            mac_address="00:11:22:33:44:04",
            hardware_id="4444",
            organization=org,
            group=group,
        )
        self.assertFalse(DeviceLocation.objects.filter(content_object=device).exists())
