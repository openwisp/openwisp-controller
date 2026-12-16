import json
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.contrib.gis.geos import Point
from django.test import TestCase
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.urls import reverse
from django.urls.exceptions import NoReverseMatch
from django_loci.storage import OverwriteStorage
from PIL import Image
from rest_framework.authtoken.models import Token
from swapper import load_model

from openwisp_controller.config import settings as config_app_settings
from openwisp_controller.config.tests.utils import (
    CreateConfigTemplateMixin,
    CreateDeviceMixin,
)
from openwisp_controller.tests.utils import TestAdminMixin
from openwisp_users.tests.test_api import AuthenticationMixin, TestDisabledOrgApiMixin
from openwisp_utils.tests import AssertNumQueriesSubTestMixin, capture_any_output

from .utils import TestGeoMixin

Device = load_model("config", "Device")
Location = load_model("geo", "Location")
FloorPlan = load_model("geo", "FloorPlan")
DeviceLocation = load_model("geo", "DeviceLocation")
OrganizationGeoSettings = load_model("geo", "OrganizationGeoSettings")
OrganizationUser = load_model("openwisp_users", "OrganizationUser")
Group = load_model("openwisp_users", "Group")
User = get_user_model()


class TestApi(TestGeoMixin, TestCase):
    url_name = "geo_api:device_coordinates"
    object_location_model = DeviceLocation
    location_model = Location
    object_model = Device
    floorplan_model = FloorPlan

    def test_permission_404(self):
        url = reverse(self.url_name, args=[self.object_model().pk])
        r = self.client.get(url)
        self.assertEqual(r.status_code, 404)

    def test_permission_403(self):
        user = User.objects.create(
            username="tester",
            password="tester",
        )
        self.client.force_login(user)
        dl = self._create_object_location()
        url = reverse(self.url_name, args=[dl.device.pk])
        r = self.client.get(url)
        self.assertEqual(r.status_code, 403)

    def test_method_not_allowed(self):
        device = self._create_object()
        url = reverse(self.url_name, args=[device.pk])
        r = self.client.post(url, {"key": device.key})
        self.assertEqual(r.status_code, 405)

    def test_get_existing_location(self):
        self.assertEqual(self.location_model.objects.count(), 0)
        dl = self._create_object_location()
        url = reverse(self.url_name, args=[dl.device.pk])
        self.assertEqual(self.location_model.objects.count(), 1)
        r = self.client.get(url, {"key": dl.device.key})
        self.assertEqual(r.status_code, 200)
        self.assertDictEqual(
            r.json(),
            {
                "type": "Feature",
                "geometry": json.loads(dl.location.geometry.geojson),
                "properties": {"name": dl.location.name},
            },
        )
        self.assertEqual(self.location_model.objects.count(), 1)

    def test_get_existing_location_html(self):
        """
        Regression test for browsable web UI bug
        """
        dl = self._create_object_location()
        url = reverse(self.url_name, args=[dl.device.pk])
        r = self.client.get(url, {"key": dl.device.key}, HTTP_ACCEPT="text/html")
        self.assertEqual(r.status_code, 200)

    def test_get_create_location(self):
        self.assertEqual(self.location_model.objects.count(), 0)
        device = self._create_object()
        url = reverse(self.url_name, args=[device.pk])
        r = self.client.get(url, {"key": device.key})
        self.assertEqual(r.status_code, 404)

    def test_put_create_location(self):
        device = self._create_object()
        self.assertEqual(self.location_model.objects.count(), 0)
        url = reverse(self.url_name, args=[device.pk])
        r = self.client.put(f"{url}?key={device.key}")
        self.assertEqual(r.status_code, 200)
        self.assertDictEqual(
            r.json(),
            {"type": "Feature", "geometry": None, "properties": {"name": device.name}},
        )
        self.assertEqual(self.location_model.objects.count(), 1)
        self.assertEqual(r.status_code, 200)

    def test_put_update_coordinates(self):
        self.assertEqual(self.location_model.objects.count(), 0)
        dl = self._create_object_location()
        url = reverse(self.url_name, args=[dl.device.pk])
        url = "{0}?key={1}".format(url, dl.device.key)
        self.assertEqual(self.location_model.objects.count(), 1)
        coords = json.loads(Point(2, 23).geojson)
        feature = json.dumps({"type": "Feature", "geometry": coords})
        r = self.client.put(url, feature, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertDictEqual(
            r.json(),
            {
                "type": "Feature",
                "geometry": coords,
                "properties": {"name": dl.location.name},
            },
        )
        self.assertEqual(self.location_model.objects.count(), 1)

    @capture_any_output()
    def test_bearer_authentication(self):
        user = User.objects.create(
            username="admin", password="password", is_staff=True, is_superuser=True
        )
        token = Token.objects.create(user=user).key
        device = self._create_object()
        location = self._create_location(
            organization=device.organization, type="indoor"
        )
        floor = self._create_floorplan(floor=1, location=location)
        self._create_object_location(
            content_object=device,
            location=location,
            floorplan=floor,
            organization=device.organization,
        )

        with self.subTest("Test DeviceLocationView"):
            response = self.client.get(
                reverse(self.url_name, args=[device.pk]),
                data={"key": device.key},
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test GeoJsonLocationListView"):
            response = self.client.get(
                reverse("geo_api:location_geojson"),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test LocationDeviceList"):
            response = self.client.get(
                reverse("geo_api:location_device_list", args=[location.id]),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test IndoorCoordinatesList"):
            response = self.client.get(
                reverse("geo_api:indoor_coordinates_list", args=[location.id]),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            self.assertEqual(response.status_code, 200)

    def test_deactivated_device(self):
        device = self._create_object_location().device
        url = "{0}?key={1}".format(reverse(self.url_name, args=[device.pk]), device.key)
        device.deactivate()

        with self.subTest("Test retrieving device coordinates"):
            response = self.client.get(
                url,
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test updating device coordinates"):
            response = self.client.put(
                url,
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)

    def test_disabled_org_device(self):
        device = self._create_object_location().device
        url = "{0}?key={1}".format(reverse(self.url_name, args=[device.pk]), device.key)
        device.organization.is_active = False
        device.organization.save(update_fields=["is_active"])

        with self.subTest("Test retrieving device coordinates"):
            response = self.client.get(
                url,
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test updating device coordinates"):
            response = self.client.put(
                url,
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)


class TestMultitenantApi(TestGeoMixin, TestCase, CreateConfigTemplateMixin):
    object_location_model = DeviceLocation
    location_model = Location
    object_model = Device
    floorplan_model = FloorPlan

    def setUp(self):
        super().setUp()
        # create 2 orgs
        self._create_org(name="org_b", slug="org_b")
        org_a = self._create_org(name="org_a", slug="org_a")
        user = self._create_operator()
        admin_group = Group.objects.get(name="Administrator")
        admin_group.user_set.add(user)
        # create an operator for org_a
        ou = OrganizationUser.objects.create(user=user, organization=org_a)
        ou.is_admin = True
        ou.save()
        # create a superuser
        self._create_admin(is_superuser=True)

    def _create_device_location(self, **kwargs):
        options = dict()
        options.update(kwargs)
        device_location = self.object_location_model(**options)
        device_location.full_clean()
        device_location.save()
        return device_location

    @capture_any_output()
    def test_location_device_list(self):
        url = "geo_api:location_device_list"
        # create 2 devices and 2 device location for each org
        device_a = self._create_device(organization=self._get_org("org_a"))
        device_b = self._create_device(organization=self._get_org("org_b"))
        location_a = self._create_location(organization=self._get_org("org_a"))
        location_b = self._create_location(organization=self._get_org("org_b"))
        self._create_device_location(content_object=device_a, location=location_a)
        self._create_device_location(content_object=device_b, location=location_b)
        device_c = self._create_device(
            name="device-c",
            mac_address="00:11:22:33:44:CC",
            organization=self._get_org("org_b"),
        )
        DeviceLocation.objects.create(content_object=device_c, location=location_a)

        with self.subTest("Test location device list for org operator"):
            self.client.login(username="operator", password="tester")
            r = self.client.get(reverse(url, args=[location_a.id]))
            self.assertContains(r, str(device_a.id))
            r = self.client.get(reverse(url, args=[location_b.id]))
            self.assertEqual(r.status_code, 404)

        with self.subTest("Test location device list for org superuser"):
            self.client.login(username="admin", password="tester")
            r = self.client.get(reverse(url, args=[location_a.id]))
            self.assertContains(r, str(device_a.id))
            r = self.client.get(reverse(url, args=[location_b.id]))
            self.assertContains(r, str(device_b.id))

        with self.subTest("Test devices of other organizations are not listed"):
            self.client.login(username="operator", password="tester")
            r = self.client.get(reverse(url, args=[location_a.id]))
            self.assertEqual(r.status_code, 200)
            self.assertEqual(
                [device["id"] for device in r.data["results"]],
                [str(device_a.id)],
                "devices of other organizations were listed",
            )

        with self.subTest("Test device keys are not returned"):
            for username in ["operator", "admin"]:
                self.client.login(username=username, password="tester")
                r = self.client.get(reverse(url, args=[location_a.id]))
                self.assertEqual(r.status_code, 200)
                for device in r.data["results"]:
                    self.assertNotIn(
                        "key", device, f"the device key was returned to {username}"
                    )

        with self.subTest("Test location device list for unauthenticated user"):
            self.client.logout()
            r = self.client.get(reverse(url, args=[location_a.id]))
            self.assertEqual(r.status_code, 401)

    def test_device_location_rejects_other_organization_objects(self):
        org_a = self._get_org("org_a")
        org_b = self._get_org("org_b")
        device = self._create_device(organization=org_a)
        location_a = self._create_location(type="indoor", organization=org_a)
        floorplan_a = self._create_floorplan(location=location_a)
        location_b = self._create_location(type="indoor", organization=org_b)
        floorplan_b = self._create_floorplan(location=location_b)
        url = reverse("geo_api:device_location", args=[device.pk])
        self.client.login(username="operator", password="tester")

        with self.subTest("cannot create with a location of another organization"):
            data = {
                "location": str(location_b.id),
                "floorplan.floor": 2,
                "floorplan.image": self._get_simpleuploadedfile(),
                "indoor": ["12.342,23.541"],
            }
            response = self.client.put(
                url, encode_multipart(BOUNDARY, data), content_type=MULTIPART_CONTENT
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                "Location object with entered ID does not exists",
                str(response.data["location"]),
            )
            self.assertEqual(
                FloorPlan.objects.filter(location=location_b).count(),
                1,
                "a floorplan was created for the location of another organization",
            )
            self.assertFalse(
                DeviceLocation.objects.exists(), "the device location was created"
            )

        device_location = self._create_device_location(
            content_object=device,
            location=location_a,
            floorplan=floorplan_a,
            indoor="1,1",
        )

        with self.subTest("cannot change to a location of another organization"):
            response = self.client.patch(
                url, {"location": str(location_b.id)}, content_type="application/json"
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                "Location object with entered ID does not exists",
                str(response.data["location"]),
            )
            device_location.refresh_from_db()
            self.assertEqual(
                device_location.location,
                location_a,
                "the location of another organization was linked",
            )

        with self.subTest("cannot change to a floorplan of another organization"):
            response = self.client.patch(
                url, {"floorplan": str(floorplan_b.id)}, content_type="application/json"
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                "FloorPlan object with entered ID does not exists",
                str(response.data["floorplan"]),
            )
            device_location.refresh_from_db()
            self.assertEqual(
                device_location.floorplan,
                floorplan_a,
                "the floorplan of another organization was linked",
            )

        with self.subTest("superuser cannot link a location of another organization"):
            self.client.login(username="admin", password="tester")
            response = self.client.patch(
                url, {"location": str(location_b.id)}, content_type="application/json"
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                "Please ensure that the organization of this device "
                "location and the organization of the related location match",
                str(response.data["location"]),
            )
            device_location.refresh_from_db()
            self.assertEqual(
                device_location.location,
                location_a,
                "the location of another organization was linked",
            )

        with self.subTest("can link a location and floorplan of the organization"):
            self.client.login(username="operator", password="tester")
            location = self._create_location(type="indoor", organization=org_a)
            floorplan = self._create_floorplan(location=location)
            response = self.client.patch(
                url,
                {
                    "location": str(location.id),
                    "floorplan": str(floorplan.id),
                    "indoor": "2,2",
                },
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            device_location.refresh_from_db()
            self.assertEqual(
                device_location.floorplan,
                floorplan,
                "the floorplan of the organization was not linked",
            )

    def test_device_location_existing_link_to_other_organization(self):
        org_a = self._get_org("org_a")
        org_b = self._get_org("org_b")
        device_a = self._create_device(organization=org_a)
        location_b = self._create_location(organization=org_b)
        DeviceLocation.objects.create(content_object=device_a, location=location_b)
        url = reverse("geo_api:device_location", args=[device_a.pk])
        data = {
            "location": {
                "name": "transferred-location",
                "type": "outdoor",
                "geometry": "SRID=4326;POINT (12.512124 41.898903)",
            },
        }
        self.client.login(username="operator", password="tester")

        with self.subTest("the location of another organization is not shown"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 404)

        with self.subTest("the location of another organization is not changed"):
            response = self.client.patch(url, data, content_type="application/json")
            self.assertEqual(response.status_code, 404)
            response = self.client.put(url, data, content_type="application/json")
            self.assertEqual(response.status_code, 400)
            self.assertIn("content_object", response.data)
            location_b.refresh_from_db()
            self.assertEqual(
                location_b.organization,
                org_b,
                "the location was transferred to another organization",
            )
            self.assertNotEqual(location_b.name, "transferred-location")

    @capture_any_output()
    def test_geojson_list(self):
        url = "geo_api:location_geojson"
        # create 2 devices and 2 device location for each org
        org_a = self._get_org("org_a")
        org_b = self._get_org("org_b")
        device_a = self._create_device(organization=org_a)
        device_b = self._create_device(organization=org_b)
        location_a = self._create_location(organization=org_a)
        location_b = self._create_location(organization=org_b)
        self._create_device_location(content_object=device_a, location=location_a)
        self._create_device_location(content_object=device_b, location=location_b)

        with self.subTest("Test geojson list for org operator"):
            self.client.login(username="operator", password="tester")
            r = self.client.get(reverse(url))
            self.assertContains(r, str(location_a.pk))
            self.assertNotContains(r, str(location_b.pk))

        with self.subTest("Test geojson list for superuser"):
            self.client.login(username="admin", password="tester")
            r = self.client.get(reverse(url))
            self.assertContains(r, str(location_a.pk))
            self.assertContains(r, str(location_b.pk))

        with self.subTest("Test filtering using organization slug"):
            self.client.login(username="admin", password="tester")
            response = self.client.get(
                reverse(url), data={"organization_slug": org_a.slug}
            )
            response_data = response.data
            self.assertEqual(response_data["count"], 1)
            self.assertEqual(
                response_data["features"][0]["properties"]["organization"], org_a.id
            )
        with self.subTest("Test filtering using organization id"):
            self.client.login(username="admin", password="tester")
            response = self.client.get(reverse(url), data={"organization": org_a.id})
            response_data = response.data
            self.assertEqual(response_data["count"], 1)
            self.assertEqual(
                response_data["features"][0]["properties"]["organization"], org_a.id
            )

        with self.subTest("Test geojson list unauthenticated user"):
            self.client.logout()
            r = self.client.get(reverse(url))
            self.assertEqual(r.status_code, 401)

    def test_indoor_coordinate_list(self):
        url = "geo_api:indoor_coordinates_list"
        org_a = self._get_org("org_a")
        org_b = self._get_org("org_b")
        device_a = self._create_device(organization=org_a)
        device_b = self._create_device(organization=org_b)
        location_a = self._create_location(type="indoor", organization=org_a)
        location_b = self._create_location(type="indoor", organization=org_b)
        floor_a = self._create_floorplan(location=location_a)
        floor_b = self._create_floorplan(location=location_b)
        self._create_object_location(
            content_object=device_a,
            location=location_a,
            floorplan=floor_a,
            organization=org_a,
        )
        device_location_b = self._create_object_location(
            content_object=device_b,
            location=location_b,
            floorplan=floor_b,
            organization=org_b,
        )

        with self.subTest("Test indoor coordinate list for org operator"):
            self.client.login(username="operator", password="tester")
            r = self.client.get(reverse(url, args=[location_a.id]))
            self.assertContains(r, str(device_a.id))
            r = self.client.get(reverse(url, args=[location_b.id]))
            self.assertEqual(r.status_code, 404)

        with self.subTest("Test indoor coordinate list for superuser"):
            self.client.login(username="admin", password="tester")
            r = self.client.get(reverse(url, args=[location_a.id]))
            self.assertContains(r, str(device_a.id))
            r = self.client.get(reverse(url, args=[location_b.id]))
            self.assertContains(r, str(device_b.id))

        with self.subTest("Test indoor coordinate list for org administrator"):
            administrator = self._create_administrator(organizations=[org_a, org_b])
            self.client.force_login(administrator)
            r = self.client.get(reverse(url, args=[location_a.id]))
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, str(device_a.id))
            r = self.client.get(reverse(url, args=[location_b.id]))
            self.assertEqual(r.status_code, 200)
            # Verify all fields in the response
            self.assertEqual(r.data["count"], 1)
            self.assertIsNone(r.data["next"])
            self.assertIsNone(r.data["previous"])
            self.assertEqual(len(r.data["results"]), 1)
            self.assertEqual(r.data["floors"], [floor_b.floor])
            indoor_coordinate = r.data["results"][0]
            self.assertEqual(indoor_coordinate["id"], str(device_location_b.id))
            self.assertEqual(indoor_coordinate["device_id"], str(device_b.id))
            self.assertEqual(indoor_coordinate["floorplan_id"], str(floor_b.id))
            self.assertEqual(indoor_coordinate["device_name"], device_b.name)
            self.assertEqual(indoor_coordinate["mac_address"], device_b.mac_address)
            self.assertEqual(indoor_coordinate["floor_name"], str(floor_b))
            self.assertEqual(indoor_coordinate["floor"], floor_b.floor)
            self.assertEqual(
                indoor_coordinate["admin_edit_url"],
                "http://testserver{}".format(
                    reverse(
                        f"admin:{Device._meta.app_label}_device_change",
                        args=(device_b.id,),
                    )
                ),
            )
            self.assertEqual(
                indoor_coordinate["image"], f"http://testserver{floor_b.image.url}"
            )
            self.assertEqual(
                indoor_coordinate["coordinates"], {"lat": -140.3862, "lng": 40.369227}
            )

        with self.subTest("Test for unauthenticated user"):
            self.client.logout()
            response = self.client.get(reverse(url, args=[location_a.id]))
            self.assertEqual(response.status_code, 401)


class TestGeoApi(
    AssertNumQueriesSubTestMixin,
    TestGeoMixin,
    TestAdminMixin,
    CreateDeviceMixin,
    TestDisabledOrgApiMixin,
    AuthenticationMixin,
    TestCase,
):
    object_model = Device
    location_model = Location
    floorplan_model = FloorPlan
    object_location_model = DeviceLocation

    def setUp(self):
        admin = self._create_admin()
        self.client.force_login(admin)

    def _create_device_location(self, **kwargs):
        options = dict()
        options.update(kwargs)
        device_location = self.object_location_model(**options)
        device_location.full_clean()
        device_location.save()
        return device_location

    def test_get_floorplan_list(self):
        path = reverse("geo_api:list_floorplan")
        with self.assertNumQueries(2):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)

    def test_filter_floorplan_list(self):
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        org1_floorplan = self._create_floorplan(
            location=self._create_location(organization=org1, type="indoor")
        )
        org2_floorplan = self._create_floorplan(
            location=self._create_location(organization=org2, type="indoor")
        )
        path = reverse("geo_api:list_floorplan")

        with self.subTest("Test without organization filtering"):
            with self.assertNumQueries(3):
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 2)
            self.assertContains(response, org1_floorplan.id)
            self.assertContains(response, org2_floorplan.id)

        with self.subTest("Test filtering with organization slug"):
            with self.assertNumQueries(3):
                response = self.client.get(path, {"organization_slug": org1.slug})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertContains(response, org1_floorplan.id)
            self.assertNotContains(response, org2_floorplan.id)

        with self.subTest("Test filtering with organization id"):
            with self.assertNumQueries(4):
                response = self.client.get(path, {"organization": org1.id})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertContains(response, org1_floorplan.id)
            self.assertNotContains(response, org2_floorplan.id)

        with self.subTest("Test multi-tenancy filtering"):
            self.client.logout()
            user = self._create_administrator([org1])
            self.client.force_login(user)
            with self.assertNumQueries(5):
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertContains(response, org1_floorplan.id)
            self.assertNotContains(response, org2_floorplan.id)

    def test_post_floorplan_list(self):
        location = self._create_location(type="indoor")
        path = reverse("geo_api:list_floorplan")
        data = {
            "floor": 1,
            "image": self._get_simpleuploadedfile(),
            "location": location.pk,
        }
        self.assertEqual(self.floorplan_model.objects.count(), 0)
        with self.assertNumQueries(9):
            response = self.client.post(path, data, format="multipart")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.floorplan_model.objects.count(), 1)
        self.assertEqual(response.data["organization"], location.organization_id)
        self.assertEqual(response.data["location"], location.id)

    def test_get_floorplan_detail(self):
        f1 = self._create_floorplan()
        path = reverse("geo_api:detail_floorplan", args=[f1.pk])
        with self.assertNumQueries(2):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)

    def test_put_floorplan_detail(self):
        f1 = self._create_floorplan()
        organization = self._create_organization(name="org2")
        l1 = self._create_location(type="indoor", organization=organization)
        self.assertNotEqual(f1.organization_id, l1.organization_id)
        path = reverse("geo_api:detail_floorplan", args=[f1.pk])
        temporary_image = tempfile.NamedTemporaryFile(suffix=".jpg")
        image = Image.new("RGB", (100, 100))
        image.save(temporary_image.name)
        temporary_image.seek(0)
        data = {"floor": 12, "image": temporary_image, "location": l1.pk}
        with self.assertNumQueries(9):
            response = self.client.put(
                path, encode_multipart(BOUNDARY, data), content_type=MULTIPART_CONTENT
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["floor"], 12)
        self.assertEqual(response.data["location"], l1.pk)
        self.assertEqual(response.data["organization"], l1.organization_id)
        f1.refresh_from_db()
        self.assertEqual(f1.organization_id, l1.organization_id)
        temporary_image.seek(0)
        data["organization"] = str(self._create_organization().pk)
        response = self.client.put(
            path, encode_multipart(BOUNDARY, data), content_type=MULTIPART_CONTENT
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["organization"], l1.organization_id)
        f1.refresh_from_db()
        self.assertEqual(f1.organization_id, l1.organization_id)

    def test_patch_floorplan_detail(self):
        f1 = self._create_floorplan()
        self.assertEqual(f1.floor, 1)
        path = reverse("geo_api:detail_floorplan", args=[f1.pk])
        data = {"floor": 12}
        with self.assertNumQueries(7):
            response = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["floor"], 12)

    def test_delete_floorplan_detail(self):
        f1 = self._create_floorplan()
        path = reverse("geo_api:detail_floorplan", args=[f1.pk])
        with self.assertNumQueries(4):
            response = self.client.delete(path)
        self.assertEqual(response.status_code, 204)

    def test_floorplan_disabled_org_api_crud(self):
        org = self._create_org(name="disabled-org", slug="disabled-org")
        location = self._create_location(
            name="disabled-location", type="indoor", organization=org
        )
        floorplan = self._create_floorplan(location=location, organization=org)
        org.is_active = False
        org.save(update_fields=["is_active"])
        self._test_disabled_org_api_crud(
            floorplan,
            detail_url=reverse("geo_api:detail_floorplan", args=[floorplan.pk]),
            list_url=reverse("geo_api:list_floorplan"),
            update_payload={"floor": 2},
            unchanged_field="floor",
            operations=("list", "retrieve", "update", "delete"),
        )

    def test_post_floorplan_list_disabled_org(self):
        org = self._create_org(name="disabled-org", slug="disabled-org")
        location = self._create_location(
            name="disabled-location", type="indoor", organization=org
        )
        org.is_active = False
        org.save(update_fields=["is_active"])
        path = reverse("geo_api:list_floorplan")
        data = {
            "floor": 1,
            "image": self._get_simpleuploadedfile(),
            "location": location.pk,
        }
        floorplan_count = FloorPlan.objects.count()
        response = self.client.post(path, data, format="multipart")
        # blocked incidentally: FilterSerializerByOrgManaged excludes the
        # disabled organization's location from the "location" field
        # queryset, not by an explicit disabled-org check on this endpoint
        self.assertEqual(response.status_code, 400)
        self.assertEqual(FloorPlan.objects.count(), floorplan_count)

    def test_get_location_list(self):
        path = reverse("geo_api:list_location")
        with self.assertNumQueries(2):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)

    def test_filter_location_list(self):
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        org1_location = self._create_location(
            name="org1-location", organization=org1, type="indoor", is_mobile=True
        )
        org2_location = self._create_location(name="org2-location", organization=org2)
        path = reverse("geo_api:list_location")

        with self.subTest("Test without organization filtering"):
            with self.assertNumQueries(4):
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 2)
            self.assertContains(response, org1_location.id)
            self.assertContains(response, org2_location.id)

        with self.subTest("Test filtering with organization slug"):
            with self.assertNumQueries(4):
                response = self.client.get(path, {"organization_slug": org1.slug})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertContains(response, org1_location.id)
            self.assertNotContains(response, org2_location.id)

        with self.subTest("Test filtering with organization id"):
            with self.assertNumQueries(5):
                response = self.client.get(path, {"organization": org1.id})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertContains(response, org1_location.id)
            self.assertNotContains(response, org2_location.id)

        with self.subTest("Test filtering with location type"):
            with self.assertNumQueries(4):
                response = self.client.get(path, {"type": "indoor"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertContains(response, org1_location.id)
            self.assertNotContains(response, org2_location.id)

        with self.subTest('Test filtering with "is_mobile"'):
            with self.assertNumQueries(4):
                response = self.client.get(path, {"is_mobile": True})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertContains(response, org1_location.id)
            self.assertNotContains(response, org2_location.id)

        with self.subTest("Test multi-tenancy filtering"):
            self.client.logout()
            user = self._create_administrator([org1])
            self.client.force_login(user)
            with self.assertNumQueries(6):
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertContains(response, org1_location.id)
            self.assertNotContains(response, org2_location.id)

    @patch.object(config_app_settings, "WHOIS_CONFIGURED", False)
    def test_post_location_list(self):
        path = reverse("geo_api:list_location")
        coords = json.loads(Point(2, 23).geojson)
        data = {
            "organization": self._get_org().pk,
            "name": "test-location",
            "type": "outdoor",
            "is_mobile": False,
            "address": "Via del Corso, Roma, Italia",
            "geometry": coords,
        }
        with self.assertNumQueries(8):
            response = self.client.post(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 201)

    def test_get_location_detail(self):
        with self.subTest("Test standard behavior"):
            location = self._create_location()
            path = reverse("geo_api:detail_location", args=[location.pk])
            with self.assertNumQueries(3):
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test with invalid pk"):
            try:
                reverse("geo_api:detail_location", args=["wrong-pk"])
            except NoReverseMatch as e:
                self.assertIn("wrong-pk", str(e))
            else:
                self.fail("NoReverseMatch not raised as expected")

    @patch.object(config_app_settings, "WHOIS_CONFIGURED", False)
    def test_put_location_detail(self):
        l1 = self._create_location()
        path = reverse("geo_api:detail_location", args=[l1.pk])
        org1 = self._create_org(name="org1")
        coords = json.loads(Point(2, 23).geojson)
        data = {
            "organization": org1.pk,
            "name": "change-test-location",
            "type": "outdoor",
            "is_mobile": False,
            "address": "Via del Corso, Roma, Italia",
            "geometry": coords,
        }
        with self.assertNumQueries(5):
            response = self.client.put(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["organization"], org1.pk)
        self.assertEqual(response.data["name"], "change-test-location")

    def test_patch_location_detail(self):
        l1 = self._create_location()
        self.assertEqual(l1.name, "test-location")
        path = reverse("geo_api:detail_location", args=[l1.pk])
        data = {"name": "change-test-location"}
        with self.assertNumQueries(4):
            response = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["name"], "change-test-location")

    def test_location_disabled_org_api_crud(self):
        org = self._create_org(name="disabled-org", slug="disabled-org")
        location = self._create_location(
            name="disabled-location", type="indoor", organization=org
        )
        org.is_active = False
        org.save(update_fields=["is_active"])
        coords = json.loads(Point(2, 23).geojson)
        create_payload = {
            "organization": str(org.pk),
            "name": "new-location",
            "type": "outdoor",
            "is_mobile": False,
            "address": "Via del Corso, Roma, Italia",
            "geometry": coords,
        }
        self._test_disabled_org_api_crud(
            location,
            detail_url=reverse("geo_api:detail_location", args=[location.pk]),
            list_url=reverse("geo_api:list_location"),
            create_payload=create_payload,
            update_payload={"name": "renamed-location"},
        )

    def test_organization_geo_settings_disabled_org(self):
        org = self._create_org(name="disabled-org", slug="disabled-org")
        geo_settings = OrganizationGeoSettings.objects.get(organization=org)
        org.is_active = False
        org.save(update_fields=["is_active"])
        url = reverse("geo_api:organization_geo_settings", args=[org.pk])
        auth = self._disabled_org_api_auth(self._get_admin())
        self._test_disabled_org_api_retrieve(url, auth, status=200)
        self._test_disabled_org_api_update(
            url,
            auth,
            {"estimated_location_enabled": False},
            geo_settings,
            unchanged_field="estimated_location_enabled",
        )

    def test_location_geojson_and_device_list_disabled_org(self):
        org = self._create_org(name="disabled-org", slug="disabled-org")
        location = self._create_location(
            name="disabled-location", type="indoor", organization=org
        )
        device = self._create_object(
            name="disabled-device", organization=org, mac_address="00:11:22:33:44:69"
        )
        self._create_object_location(location=location, content_object=device)
        org.is_active = False
        org.save(update_fields=["is_active"])
        with self.subTest("location_geojson stays readable"):
            response = self.client.get(reverse("geo_api:location_geojson"))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, str(location.id))
        with self.subTest("location_device_list stays readable"):
            response = self.client.get(
                reverse("geo_api:location_device_list", args=[location.id])
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, str(device.id))
            self.assertContains(response, device.name)

    def test_create_location_outdoor_with_floorplan(self):
        path = reverse("geo_api:list_location")
        coords = json.loads(Point(2, 23).geojson)
        data = {
            "organization": self._get_org().pk,
            "name": "test-location",
            "type": "outdoor",
            "is_mobile": False,
            "address": "Via del Corso, Roma, Italia",
            "geometry": coords,
            "floorplan": {"floor": 12},
        }
        with self.assertNumQueries(2):
            response = self.client.post(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            "Floorplan can only be added with location of the type indoor",
            str(response.content),
        )

    def test_patch_floorplan_detail_api(self):
        l1 = self._create_location(type="indoor")
        fl = self._create_floorplan(location=l1)
        path = reverse("geo_api:detail_location", args=[l1.pk])
        data = {"floorplan": {"floor": 13}}
        with self.assertNumQueries(11):
            response = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        fl.refresh_from_db()
        self.assertEqual(fl.floor, 13)

    def test_change_location_type_to_outdoor_api(self):
        l1 = self._create_location(type="indoor")
        self._create_floorplan(location=l1)
        path = reverse("geo_api:detail_location", args=[l1.pk])
        data = {"type": "outdoor"}
        with self.assertNumQueries(8):
            response = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["floorplan"], [])

    def test_delete_location_detail(self):
        l1 = self._create_location()
        path = reverse("geo_api:detail_location", args=[l1.pk])
        with self.assertNumQueries(6):
            response = self.client.delete(path)
        self.assertEqual(response.status_code, 204)

    @patch.object(config_app_settings, "WHOIS_CONFIGURED", False)
    def test_create_location_with_floorplan(self):
        path = reverse("geo_api:list_location")
        fl_image = self._get_simpleuploadedfile()
        coords = json.loads(Point(2, 23).geojson)
        data = {
            "organization": self._get_org().pk,
            "name": "GSoC21",
            "type": "indoor",
            "is_mobile": False,
            "address": "Via del Corso, Roma, Italia",
            "geometry": json.dumps(coords),
            "floorplan.floor": ["23"],
            "floorplan.image": [fl_image],
        }
        with self.assertNumQueries(15):
            response = self.client.post(path, data, format="multipart")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(Location.objects.count(), 1)
        self.assertEqual(FloorPlan.objects.count(), 1)

    def test_create_new_floorplan_with_put_location_api(self):
        org1 = self._get_org()
        l1 = self._create_location(
            name="location1org", type="outdoor", organization=org1
        )
        path = reverse("geo_api:detail_location", args=(l1.pk,))
        coords = json.loads(Point(2, 23).geojson)
        fl_image = self._get_simpleuploadedfile()
        data = {
            "organization": self._get_org().pk,
            "name": "GSoC21",
            "type": "indoor",
            "is_mobile": False,
            "address": "Via del Corso, Roma, Italia",
            "geometry": json.dumps(coords),
            "floorplan.floor": "23",
            "floorplan.image": fl_image,
        }
        with self.assertNumQueries(14):
            response = self.client.put(
                path, encode_multipart(BOUNDARY, data), content_type=MULTIPART_CONTENT
            )
        self.assertEqual(response.status_code, 200)

    def test_create_devicelocation_outdoor_location_with_floorplan(self):
        device = self._create_object()
        path = reverse("geo_api:device_location", args=[device.pk])
        data = {
            "location.name": "test-location",
            "location.address": "Via del Corso, Roma, Italia",
            "location.geometry": "SRID=4326;POINT (12.512124 41.898903)",
            "location.type": "outdoor",
            "floorplan.floor": 1,
            "floorplan.image": self._get_simpleuploadedfile(),
        }
        self.assertEqual(self.object_location_model.objects.count(), 0)
        response = self.client.put(
            path, encode_multipart(BOUNDARY, data), content_type=MULTIPART_CONTENT
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            'floorplans can only be associated to locations of type "indoor"',
            response.data["floorplan"]["__all__"][0],
        )
        self.assertEqual(self.object_location_model.objects.count(), 0)

    def test_endpoints_for_non_existent_device(self):
        device_id = uuid.uuid4()
        floorplan = self._create_floorplan()
        location = floorplan.location
        url = reverse("geo_api:device_location", args=[device_id])

        with self.subTest("Retrieve operation"):
            response = self.client.get(
                url,
            )
            self.assertEqual(response.status_code, 404)

        with self.subTest("Update operation"):
            response = self.client.put(
                url,
                data={
                    "location": str(location.id),
                    "floorplan": str(floorplan.id),
                },
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 404)

        with self.subTest("Delete operation"):
            response = self.client.delete(url)
            self.assertEqual(response.status_code, 404)

    def test_create_devicelocation_using_non_existing_related_ids(self):
        device = self._create_object()
        floorplan = self._create_floorplan()
        location = floorplan.location
        url = reverse("geo_api:device_location", args=[device.id])

        with self.subTest("Test non-existing location object"):
            response = self.client.put(
                url,
                data={
                    "location": uuid.uuid4(),
                },
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                "Location object with entered ID does not exists",
                str(response.data["location"]),
            )

        with self.subTest("Test non-existing floorplan object"):
            response = self.client.put(
                url,
                data={
                    "location": str(location.id),
                    "floorplan": uuid.uuid4(),
                },
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                "FloorPlan object with entered ID does not exists",
                str(response.data["floorplan"]),
            )

    def test_create_devicelocation_using_related_ids(self):
        device = self._create_object()
        floorplan = self._create_floorplan()
        location = floorplan.location
        url = reverse("geo_api:device_location", args=[device.id])
        with self.assertNumQueries(19):
            response = self.client.put(
                url,
                data={
                    "location": location.id,
                    "floorplan": floorplan.id,
                    "indoor": "12.342,23.541",
                },
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["location"]["id"], str(location.id))
        self.assertIn("type", response.data["location"].keys())
        self.assertIn("geometry", response.data["location"].keys())
        self.assertIn("properties", response.data["location"].keys())
        self.assertEqual(response.data["floorplan"]["id"], str(floorplan.id))
        self.assertIn("name", response.data["floorplan"].keys())
        self.assertIn("floor", response.data["floorplan"].keys())
        self.assertIn("image", response.data["floorplan"].keys())
        # New location and floorplan objects are not created.
        self.assertEqual(self.location_model.objects.count(), 1)
        self.assertEqual(self.floorplan_model.objects.count(), 1)

    def test_create_devicelocation_disabled_org(self):
        device = self._create_object()
        floorplan = self._create_floorplan()
        location = floorplan.location
        device.organization.is_active = False
        device.organization.save(update_fields=["is_active"])
        url = reverse("geo_api:device_location", args=[device.id])
        response = self.client.put(
            url,
            data={
                "location": location.id,
                "floorplan": floorplan.id,
                "indoor": "12.342,23.541",
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.object_location_model.objects.count(), 0)

    def test_create_devicelocation_location_floorplan(self):
        device = self._create_object()
        self.assertEqual(self.location_model.objects.count(), 0)
        self.assertEqual(self.object_location_model.objects.count(), 0)
        self.assertEqual(self.floorplan_model.objects.count(), 0)
        url = reverse("geo_api:device_location", args=[device.id])
        data = {
            "location.name": "test-location",
            "location.address": "Via del Corso, Roma, Italia",
            "location.geometry": "SRID=4326;POINT (12.512124 41.898903)",
            "location.type": "indoor",
            "floorplan.floor": 1,
            "floorplan.image": self._get_simpleuploadedfile(),
            "indoor": ["12.342,23.541"],
        }
        with self.assertNumQueries(24):
            response = self.client.put(
                url, encode_multipart(BOUNDARY, data), content_type=MULTIPART_CONTENT
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.location_model.objects.count(), 1)
        self.assertEqual(self.object_location_model.objects.count(), 1)
        self.assertEqual(self.floorplan_model.objects.count(), 1)

    def test_create_devicelocation_location_floorplan_validation(self):
        org1 = self._create_org(name="org1", slug="org1")
        org2 = self._create_org(name="org2", slug="org2")
        location = self._create_location(organization=org2, type="indoor")
        device = self._create_object(organization=org1)
        floorplan = self._create_floorplan(
            location=self._create_location(organization=org1, type="indoor")
        )
        url = reverse("geo_api:device_location", args=[device.id])

        with self.subTest("Test location validation"):
            response = self.client.put(
                url,
                data={"location": str(location.id)},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                "Please ensure that the organization of this device "
                "location and the organization of the related location match",
                str(response.data["location"]),
            )

        location.organization = org1
        location.type = "indoor"
        location.full_clean()
        location.save()

        with self.subTest("Test floorplan validation"):
            response = self.client.put(
                url,
                data={
                    "location": str(location.id),
                    "floorplan": str(floorplan.id),
                    "indoor": "1,1",
                },
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                "Invalid floorplan (belongs to a different location)",
                str(response.data["__all__"]),
            )

    def test_devicelocation_rejected_request_leaves_storage_unchanged(self):
        location_data = {
            "location.name": "test-location",
            "location.address": "Via del Corso, Roma, Italia",
            "location.geometry": "SRID=4326;POINT (12.512124 41.898903)",
            "location.type": "indoor",
            "floorplan.floor": 1,
            "indoor": ["invalid"],
        }
        device = self._create_object()
        url = reverse("geo_api:device_location", args=[device.id])
        image_field = self.floorplan_model._meta.get_field("image")
        with tempfile.TemporaryDirectory() as media, patch.object(
            image_field, "storage", OverwriteStorage(location=media)
        ):

            with self.subTest("rejected creation stores nothing"):
                data = {
                    **location_data,
                    "floorplan.image": self._get_simpleuploadedfile(),
                }
                response = self.client.put(
                    url,
                    encode_multipart(BOUNDARY, data),
                    content_type=MULTIPART_CONTENT,
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("indoor", response.data)
                self.assertFalse(
                    self.location_model.objects.exists(),
                    "the location of the rejected request was saved",
                )
                self.assertFalse(
                    self.floorplan_model.objects.exists(),
                    "the floorplan of the rejected request was saved",
                )
                self.assertEqual(
                    list(Path(media).rglob("*.*")),
                    [],
                    "the image of the rejected request was stored",
                )

            with self.subTest("rejected update keeps the existing image"):
                floorplan = self._create_floorplan()
                self._create_object_location(
                    content_object=device,
                    location=floorplan.location,
                    floorplan=floorplan,
                )
                image_path = Path(floorplan.image.path)
                image_content = image_path.read_bytes()
                new_image = tempfile.NamedTemporaryFile(suffix=".jpg")
                Image.new("RGB", (50, 50)).save(new_image.name)
                new_image.seek(0)
                data = {**location_data, "floorplan.image": new_image}
                response = self.client.put(
                    url,
                    encode_multipart(BOUNDARY, data),
                    content_type=MULTIPART_CONTENT,
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("indoor", response.data)
                self.assertEqual(
                    image_path.read_bytes(),
                    image_content,
                    "the existing image was overwritten by the rejected request",
                )
                floorplan.delete()

            with self.subTest("rejected change to outdoor keeps the existing image"):
                floorplan = self._create_floorplan()
                device = self._create_device(
                    name="outdoor-device",
                    mac_address="00:11:22:33:44:88",
                    organization=floorplan.organization,
                )
                self._create_object_location(
                    content_object=device,
                    location=floorplan.location,
                    floorplan=floorplan,
                    indoor="1,1",
                )
                image_path = Path(floorplan.image.path)
                response = self.client.put(
                    reverse("geo_api:device_location", args=[device.id]),
                    {
                        "location": {
                            "name": "test-location",
                            "type": "outdoor",
                            "geometry": "SRID=4326;POINT (12.512124 41.898903)",
                        }
                    },
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("indoor", response.data)
                self.assertTrue(
                    image_path.exists(),
                    "the existing image was deleted by the rejected request",
                )
                floorplan.delete()

    def test_create_devicelocation_only_location(self):
        device = self._create_object()
        self.assertEqual(self.location_model.objects.count(), 0)
        self.assertEqual(self.object_location_model.objects.count(), 0)
        self.assertEqual(self.floorplan_model.objects.count(), 0)
        url = reverse("geo_api:device_location", args=[device.id])
        data = {
            "location": {
                "name": "test-location",
                "address": "Via del Corso, Roma, Italia",
                "geometry": "SRID=4326;POINT (12.512124 41.898903)",
                "type": "indoor",
            }
        }
        with self.assertNumQueries(21):
            response = self.client.put(url, data=data, content_type="application/json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.location_model.objects.count(), 1)
        self.assertEqual(self.object_location_model.objects.count(), 1)
        self.assertEqual(self.floorplan_model.objects.count(), 0)

    def test_create_devicelocation_only_floorplan(self):
        device = self._create_object()
        self.assertEqual(self.location_model.objects.count(), 0)
        self.assertEqual(self.object_location_model.objects.count(), 0)
        self.assertEqual(self.floorplan_model.objects.count(), 0)
        url = reverse("geo_api:device_location", args=[device.id])
        data = {
            "floorplan.floor": 1,
            "floorplan.image": self._get_simpleuploadedfile(),
        }
        with self.assertNumQueries(10):
            response = self.client.put(
                url, encode_multipart(BOUNDARY, data), content_type=MULTIPART_CONTENT
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("This field is required.", response.data["location"][0])
        self.assertEqual(self.location_model.objects.count(), 0)
        self.assertEqual(self.object_location_model.objects.count(), 0)
        self.assertEqual(self.floorplan_model.objects.count(), 0)

    def test_create_devicelocation_existing_location_new_floorplan(self):
        device = self._create_object()
        location = self._create_location(type="indoor")
        self.assertEqual(self.location_model.objects.count(), 1)
        self.assertEqual(self.object_location_model.objects.count(), 0)
        self.assertEqual(self.floorplan_model.objects.count(), 0)
        url = reverse("geo_api:device_location", args=[device.id])
        data = {
            "location": str(location.id),
            "floorplan.floor": 1,
            "floorplan.image": self._get_simpleuploadedfile(),
            "indoor": ["12.342,23.541"],
        }
        with self.assertNumQueries(22):
            response = self.client.put(
                url, encode_multipart(BOUNDARY, data), content_type=MULTIPART_CONTENT
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.location_model.objects.count(), 1)
        self.assertEqual(self.object_location_model.objects.count(), 1)
        self.assertEqual(self.floorplan_model.objects.count(), 1)

    def test_update_devicelocation_change_location_outdoor_to_indoor(self):
        device_location = self._create_object_location()
        path = reverse("geo_api:device_location", args=[device_location.device.pk])
        data = {
            "location.type": "indoor",
            "location.name": "test-location",
            "location.address": "Via del Corso, Roma, Italia",
            "location.geometry": "SRID=4326;POINT (12.512124 41.898903)",
            "floorplan.floor": ["21"],
            "floorplan.image": self._get_simpleuploadedfile(),
            "indoor": ["12.342,23.541"],
        }
        self.assertEqual(device_location.location.type, "outdoor")
        self.assertEqual(device_location.floorplan, None)
        with self.assertNumQueries(19):
            response = self.client.put(
                path, encode_multipart(BOUNDARY, data), content_type=MULTIPART_CONTENT
            )
        self.assertEqual(response.status_code, 200)
        device_location.refresh_from_db()
        self.assertEqual(device_location.location.type, "indoor")
        self.assertNotEqual(device_location.floorplan, None)

    def test_update_devicelocation_change_location_indoor_to_outdoor(self):
        floorplan = self._create_floorplan()
        device_location = self._create_object_location(
            floorplan=floorplan, location=floorplan.location, indoor="1,1"
        )
        image_path = Path(floorplan.image.path)
        path = reverse("geo_api:device_location", args=[device_location.device.pk])
        data = {
            "location": {
                "name": "test-location",
                "type": "outdoor",
                "geometry": "SRID=4326;POINT (12.512124 41.898903)",
            },
            "indoor": "",
        }
        response = self.client.put(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        device_location.refresh_from_db()
        self.assertEqual(device_location.location.type, "outdoor")
        self.assertIsNone(device_location.floorplan)
        self.assertFalse(
            self.floorplan_model.objects.filter(location=floorplan.location).exists(),
            "the floorplans of the outdoor location were not deleted",
        )
        self.assertFalse(
            image_path.exists(), "the floorplan image of the outdoor location was kept"
        )

    def test_update_devicelocation_patch_indoor(self):
        floorplan = self._create_floorplan()
        device_location = self._create_object_location(
            floorplan=floorplan, location=floorplan.location
        )
        path = reverse("geo_api:device_location", args=[device_location.device.pk])
        data = {
            "indoor": "0,0",
        }
        indoor = device_location.indoor

        def reset():
            device_location.location = floorplan.location
            device_location.floorplan = floorplan
            device_location.indoor = indoor
            device_location.save(update_fields=["location", "floorplan", "indoor"])

        with self.subTest("preserves omitted relationships"):
            reset()
            with self.assertNumQueries(13):
                response = self.client.patch(
                    path, data, content_type="application/json"
                )
            self.assertEqual(response.status_code, 200)
            device_location.refresh_from_db()
            self.assertEqual(device_location.indoor, "0,0")
            self.assertEqual(
                device_location.location,
                floorplan.location,
                "PATCH requests that omit location must preserve the assigned "
                "location.",
            )
            self.assertEqual(
                device_location.floorplan,
                floorplan,
                "PATCH requests that omit floorplan must preserve the assigned "
                "floorplan.",
            )

        with self.subTest("invalid indoor coordinates"):
            reset()
            response = self.client.patch(
                path, {"indoor": "invalid"}, content_type="application/json"
            )
            self.assertEqual(
                response.status_code,
                400,
                "PATCH requests must validate indoor coordinates against the assigned "
                "location and floorplan.",
            )
            self.assertIn("invalid value", response.data["indoor"][0])
            device_location.refresh_from_db()
            self.assertEqual(device_location.indoor, indoor)

        with self.subTest("explicitly null relationships"):
            reset()
            response = self.client.patch(
                path,
                {"location": None, "floorplan": None},
                content_type="application/json",
            )
            self.assertEqual(
                response.status_code,
                200,
                "PATCH requests must clear relationships when null is sent explicitly.",
            )
            device_location.refresh_from_db()
            self.assertIsNone(device_location.location)
            self.assertIsNone(device_location.floorplan)

    def test_update_devicelocation_patch_floorplan(self):
        floorplan = self._create_floorplan()
        device_location = self._create_object_location(
            floorplan=floorplan, location=floorplan.location, indoor="1,1"
        )
        path = reverse("geo_api:device_location", args=[device_location.device.pk])
        image = floorplan.image.name

        with self.subTest("floorplan is updated without image"):
            response = self.client.patch(
                path,
                {
                    "location": str(floorplan.location.pk),
                    "floorplan": {"floor": 3},
                    "indoor": "1,1",
                },
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            floorplan.refresh_from_db()
            self.assertEqual(floorplan.floor, 3)
            self.assertEqual(
                floorplan.image.name, image, "the existing image was replaced"
            )

        with self.subTest("floorplan with null location is rejected"):
            response = self.client.patch(
                path,
                {"location": None, "floorplan": {"floor": 4}},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn("location", response.data["floorplan"])
            floorplan.refresh_from_db()
            self.assertEqual(floorplan.floor, 3)

    def test_update_devicelocation_floorplan_related_id(self):
        location = self._create_location(type="indoor")
        floor1 = self._create_floorplan(floor=1, location=location)
        floor2 = self._create_floorplan(floor=2, location=location)
        device_location = self._create_object_location(
            location=location, floorplan=floor1
        )
        path = reverse("geo_api:device_location", args=[device_location.device.pk])
        data = {
            "floorplan": str(floor2.id),
        }
        with self.assertNumQueries(14):
            response = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        device_location.refresh_from_db()
        self.assertEqual(device_location.floorplan, floor2)

    def test_update_devicelocation_location_related_id(self):
        location1 = self._create_location(name="test-location-1")
        location2 = self._create_location(name="test-location-2")
        device_location = self._create_object_location(location=location1)
        path = reverse("geo_api:device_location", args=[device_location.device.pk])
        data = {
            "location": str(location2.id),
        }
        with self.assertNumQueries(12):
            response = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        device_location.refresh_from_db()
        self.assertEqual(device_location.location, location2)

    def test_retrieve_devicelocation(self):
        floorplan = self._create_floorplan()
        device_location = self._create_object_location(
            location=floorplan.location, floorplan=floorplan
        )
        url = reverse("geo_api:device_location", args=[device_location.device.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["location"]["id"], str(device_location.location.id)
        )
        self.assertIn("type", response.data["location"].keys())
        self.assertIn("geometry", response.data["location"].keys())
        self.assertIn("properties", response.data["location"].keys())
        self.assertEqual(
            response.data["floorplan"]["id"], str(device_location.floorplan.id)
        )
        self.assertIn("id", response.data["floorplan"].keys())
        self.assertIn("name", response.data["floorplan"].keys())
        self.assertIn("floor", response.data["floorplan"].keys())
        self.assertIn("image", response.data["floorplan"].keys())
        self.assertIn("created", response.data["floorplan"].keys())
        self.assertIn("modified", response.data["floorplan"].keys())

    def test_device_list_api_with_geo_filter(self):
        org_a = self._create_org()
        org_b = self._create_org(name="test org b")
        device_a = self._create_device(organization=org_a)
        device_b = self._create_device(organization=org_b)
        location_b = self._create_location(organization=org_b)
        # create device location for device_b
        self._create_device_location(content_object=device_b, location=location_b)
        path = reverse("config_api:device_list")

        def _assert_device_list_with_geo_filter(response=None, device=None):
            self.assertEqual(response.status_code, 200)
            data = response.data
            self.assertEqual(data["count"], 1)
            self.assertEqual(len(data["results"][0]), 15)
            self.assertEqual(data["results"][0]["id"], str(device.pk))
            self.assertEqual(data["results"][0]["name"], str(device.name))
            self.assertEqual(data["results"][0]["organization"], device.organization.pk)
            self.assertEqual(data["results"][0]["config"], None)
            self.assertIn("created", data["results"][0].keys())

        with self.subTest("Test filtering using device location"):
            # make sure device_a is in the api response
            r1 = self.client.get(f"{path}?with_geo=false")
            _assert_device_list_with_geo_filter(response=r1, device=device_a)
            # make sure device_b is in the api response
            r2 = self.client.get(f"{path}?with_geo=true")
            _assert_device_list_with_geo_filter(response=r2, device=device_b)

    def test_filter_devices_by_location(self):
        org = self._create_org()
        device_1 = self._create_device(
            name="device-1", mac_address="00:11:22:33:44:55", organization=org
        )
        device_2 = self._create_device(
            name="device-2", mac_address="00:11:22:33:44:66", organization=org
        )
        location_1 = self._create_location(name="location-1 findme", organization=org)
        location_2 = self._create_location(name="location-2", organization=org)
        self._create_device_location(content_object=device_1, location=location_1)
        self._create_device_location(content_object=device_2, location=location_2)
        path = reverse("config_api:device_list")
        with self.subTest("filter by location UUID"):
            response = self.client.get(f"{path}?location={location_1.pk}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertEqual(response.data["results"][0]["id"], str(device_1.pk))
        with self.subTest("filter by location name"):
            response = self.client.get(f"{path}?location__name=FIND")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertEqual(response.data["results"][0]["id"], str(device_1.pk))
        with self.subTest("filter by wrong location name, expect zero results"):
            response = self.client.get(f"{path}?location__name=WRONG")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 0)

    def test_filter_devices_by_floorplan_uuid(self):
        org = self._create_org()
        device_1 = self._create_device(
            name="device-1", mac_address="00:11:22:33:44:55", organization=org
        )
        device_2 = self._create_device(
            name="device-2", mac_address="00:11:22:33:44:66", organization=org
        )
        location = self._create_location(
            name="location", type="indoor", organization=org
        )
        floorplan_1 = self._create_floorplan(location=location, floor=1)
        floorplan_2 = self._create_floorplan(location=location, floor=2)
        self._create_device_location(
            content_object=device_1,
            location=location,
            floorplan=floorplan_1,
            indoor="-1,-2",
        )
        self._create_device_location(
            content_object=device_2,
            location=location,
            floorplan=floorplan_2,
            indoor="-3,-4",
        )
        path = reverse("config_api:device_list")
        response = self.client.get(f"{path}?floorplan={floorplan_1.pk}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], str(device_1.pk))

    def test_deactivated_device(self):
        floorplan = self._create_floorplan()
        device_location = self._create_object_location(
            location=floorplan.location, floorplan=floorplan
        )
        device_location.device.deactivate()
        url = reverse("geo_api:device_location", args=[device_location.device.pk])

        with self.subTest("Test retrieving DeviceLocation"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test updating DeviceLocation"):
            data = {
                "location": {
                    "name": "test-location",
                    "address": "Via del Corso, Roma, Italia",
                    "geometry": "SRID=4326;POINT (12.512124 41.898903)",
                    "type": "indoor",
                }
            }
            response = self.client.put(
                url,
                data,
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)

            response = self.client.patch(url, data, content_type="application/json")
            self.assertEqual(response.status_code, 403)

        with self.subTest("Test deleting DeviceLocation"):
            response = self.client.delete(url)
            self.assertEqual(response.status_code, 403)

    def test_indoor_coordinates_list_api(self):
        org = self._create_org(name="Test org")
        location = self._create_location(type="indoor", organization=org)
        floor1 = self._create_floorplan(floor=1, location=location)
        floor2 = self._create_floorplan(floor=2, location=location)
        device1 = self._create_device(
            name="device1", mac_address="00:00:00:00:00:01", organization=org
        )
        device2 = self._create_device(
            name="device2", mac_address="00:00:00:00:00:02", organization=org
        )
        self._create_object_location(
            content_object=device1,
            location=location,
            floorplan=floor1,
            organization=org,
        )
        self._create_object_location(
            content_object=device2,
            location=location,
            floorplan=floor2,
            organization=org,
        )
        path = reverse("geo_api:indoor_coordinates_list", args=[location.id])
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(response.data["results"][0]["device_name"], "device1")
        self.assertEqual(response.data["results"][0]["floor"], 1)

        with self.subTest("Test filter by floor"):
            response = self.client.get(f"{path}?floor=2")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.data["results"]), 1)
            self.assertEqual(response.data["results"][0]["device_name"], "device2")
            self.assertEqual(response.data["results"][0]["floor"], 2)

        with self.subTest("Test default floor with all positive floor"):
            location2 = self._create_location(type="indoor", organization=org)
            floor0 = self._create_floorplan(floor=0, location=location2)
            floor5 = self._create_floorplan(floor=5, location=location2)
            floor9 = self._create_floorplan(floor=9, location=location2)
            device0 = self._create_device(
                name="device", mac_address="00:00:00:00:00:00", organization=org
            )
            device5 = self._create_device(
                name="device5", mac_address="00:00:00:00:00:05", organization=org
            )
            device9 = self._create_device(
                name="device9", mac_address="00:00:00:00:00:09", organization=org
            )
            self._create_object_location(
                content_object=device0,
                location=location2,
                floorplan=floor0,
                organization=org,
            )
            self._create_object_location(
                content_object=device5,
                location=location2,
                floorplan=floor5,
                organization=org,
            )
            self._create_object_location(
                content_object=device9,
                location=location2,
                floorplan=floor9,
                organization=org,
            )
            path = reverse("geo_api:indoor_coordinates_list", args=[location2.id])
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.data["results"]), 1)
            self.assertEqual(response.data["results"][0]["device_name"], "device")
            self.assertEqual(response.data["results"][0]["floor"], 0)

        with self.subTest("Test default floor with all negative floor"):
            location3 = self._create_location(type="indoor", organization=org)
            floor_1 = self._create_floorplan(floor=-1, location=location3)
            floor_2 = self._create_floorplan(floor=-2, location=location3)
            floor_3 = self._create_floorplan(floor=-3, location=location3)
            device_1 = self._create_device(
                name="device-1", mac_address="00:00:00:00:10:01", organization=org
            )
            device_2 = self._create_device(
                name="device-2", mac_address="00:00:00:00:10:02", organization=org
            )
            device_3 = self._create_device(
                name="device-3", mac_address="00:00:00:00:10:03", organization=org
            )
            self._create_object_location(
                content_object=device_1,
                location=location3,
                floorplan=floor_1,
                organization=org,
            )
            self._create_object_location(
                content_object=device_2,
                location=location3,
                floorplan=floor_2,
                organization=org,
            )
            self._create_object_location(
                content_object=device_3,
                location=location3,
                floorplan=floor_3,
                organization=org,
            )
            path = reverse("geo_api:indoor_coordinates_list", args=[location3.id])
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.data["results"]), 1)
            self.assertEqual(response.data["results"][0]["device_name"], "device-1")
            self.assertEqual(response.data["results"][0]["floor"], -1)

        with self.subTest("Test default floor with positive and negative floor"):
            location4 = self._create_location(type="indoor", organization=org)
            floor_4 = self._create_floorplan(floor=-4, location=location4)
            floor0 = self._create_floorplan(floor=0, location=location4)
            floor22 = self._create_floorplan(floor=22, location=location4)
            device_3 = self._create_device(
                name="device-4", mac_address="00:00:00:10:10:03", organization=org
            )
            device0 = self._create_device(
                name="device-0", mac_address="00:00:00:00:10:00", organization=org
            )
            device22 = self._create_device(
                name="device22", mac_address="00:00:00:00:10:22", organization=org
            )
            self._create_object_location(
                content_object=device_3,
                location=location4,
                floorplan=floor_4,
                organization=org,
            )
            self._create_object_location(
                content_object=device0,
                location=location4,
                floorplan=floor0,
                organization=org,
            )
            self._create_object_location(
                content_object=device22,
                location=location4,
                floorplan=floor22,
                organization=org,
            )
            path = reverse("geo_api:indoor_coordinates_list", args=[location4.id])
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.data["results"]), 1)
            self.assertEqual(response.data["results"][0]["device_name"], "device-0")
            self.assertEqual(response.data["results"][0]["floor"], 0)

    def _add_model_permission(self, user, model, perms):
        content_type = ContentType.objects.get_for_model(model)
        for perm in perms:
            user.user_permissions.add(
                content_type.permission_set.get(
                    codename=f"{perm}_{model._meta.model_name}"
                )
            )

    def test_organization_geo_settings_retrieve(self):
        org1 = self._create_org(name="Org 1")
        org2 = self._create_org(name="Org 2")
        admin_user = self._create_user(username="admin_user", email="admin@test.com")
        OrganizationUser.objects.create(
            user=admin_user, organization=org1, is_admin=True
        )
        org1_geo_settings = OrganizationGeoSettings.objects.get(organization=org1)
        url = reverse("geo_api:organization_geo_settings", args=[org1.pk])
        org2_url = reverse("geo_api:organization_geo_settings", args=[org2.pk])

        with self.subTest("Unauthenticated access"):
            self.client.logout()
            response = self.client.get(url)
            self.assertEqual(response.status_code, 401)
            response = self.client.put(
                url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 401)
            response = self.client.patch(
                url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 401)

        self.client.force_login(user=admin_user)
        with self.subTest("Access without permission"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 403)
            response = self.client.put(
                url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)
            response = self.client.patch(
                url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)

        self._add_model_permission(admin_user, OrganizationGeoSettings, ["view"])
        with self.subTest("Retrieve organization geo settings"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            data = response.data
            self.assertEqual(str(data["organization"]), str(org1.pk))
            self.assertEqual(
                data["estimated_location_enabled"],
                org1_geo_settings.estimated_location_enabled,
            )

        with self.subTest("Cannot access geo settings from other organization"):
            response = self.client.get(org2_url)
            self.assertEqual(response.status_code, 404)

        with self.subTest("Cannot update without change permission"):
            response = self.client.put(
                url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)
            response = self.client.patch(
                url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)

        with self.subTest("Superuser can access any organization's geo settings"):
            superuser = self._get_admin()
            self.client.force_login(user=superuser)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            response = self.client.get(org2_url)
            self.assertEqual(response.status_code, 200)

    @patch.object(config_app_settings, "WHOIS_CONFIGURED", True)
    def test_organization_geo_settings_update(self):
        org1 = self._create_org(name="Org 1")
        org2 = self._create_org(name="Org 2")
        admin_user = self._create_user(username="admin_user", email="admin@test.com")
        OrganizationUser.objects.create(
            user=admin_user, organization=org1, is_admin=True
        )
        org1_geo_settings = OrganizationGeoSettings.objects.get(organization=org1)
        url = reverse("geo_api:organization_geo_settings", args=[org1.pk])
        org2_url = reverse("geo_api:organization_geo_settings", args=[org2.pk])

        self.client.force_login(user=admin_user)
        self._add_model_permission(
            admin_user, OrganizationGeoSettings, ["view", "change"]
        )

        with self.subTest("PUT operation"):
            response = self.client.put(
                url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            org1_geo_settings.refresh_from_db()
            self.assertEqual(org1_geo_settings.estimated_location_enabled, False)

        with self.subTest("PATCH operation"):
            response = self.client.patch(
                url,
                {"estimated_location_enabled": True},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            org1_geo_settings.refresh_from_db()
            self.assertEqual(org1_geo_settings.estimated_location_enabled, True)

        with self.subTest("PUT with organization field should be ignored"):
            response = self.client.put(
                url,
                {"estimated_location_enabled": False, "organization": str(org2.pk)},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            org1_geo_settings.refresh_from_db()
            self.assertEqual(org1_geo_settings.organization, org1)
            self.assertEqual(org1_geo_settings.estimated_location_enabled, False)

        with self.subTest("Cannot update geo settings of other organization"):
            response = self.client.put(
                org2_url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 404)
            response = self.client.patch(
                org2_url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 404)

        with self.subTest("Validation error when WHOIS not configured"):
            with patch.object(config_app_settings, "WHOIS_CONFIGURED", False):
                response = self.client.put(
                    url,
                    {"estimated_location_enabled": True},
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("estimated_location_enabled", response.data)
                org1_geo_settings.refresh_from_db()
                self.assertEqual(org1_geo_settings.estimated_location_enabled, False)

                response = self.client.patch(
                    url,
                    {"estimated_location_enabled": True},
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("estimated_location_enabled", response.data)
                org1_geo_settings.refresh_from_db()
                self.assertEqual(org1_geo_settings.estimated_location_enabled, False)

        with self.subTest("Superuser can update any organization's geo settings"):
            superuser = self._get_admin()
            self.client.force_login(user=superuser)
            org2_geo_settings = OrganizationGeoSettings.objects.get(organization=org2)
            response = self.client.put(
                org2_url,
                {"estimated_location_enabled": True},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            org2_geo_settings.refresh_from_db()
            self.assertEqual(org2_geo_settings.estimated_location_enabled, True)

    def test_organization_geo_settings_multi_tenancy(self):
        org1 = self._create_org(name="Org 1")
        org2 = self._create_org(name="Org 2")
        admin_user = self._create_user(username="admin_user", email="admin@test.com")
        OrganizationUser.objects.create(
            user=admin_user, organization=org1, is_admin=True
        )
        self._add_model_permission(
            admin_user, OrganizationGeoSettings, ["view", "change"]
        )
        url = reverse("geo_api:organization_geo_settings", args=[org1.pk])
        org2_url = reverse("geo_api:organization_geo_settings", args=[org2.pk])

        with self.subTest("User cannot access organization they don't manage"):
            self.client.force_login(user=admin_user)
            response = self.client.get(org2_url)
            self.assertEqual(response.status_code, 404)
            response = self.client.put(
                org2_url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 404)

        with self.subTest("User can access organization they manage"):
            self.client.force_login(user=admin_user)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)

        with self.subTest("User managing multiple organizations can access both"):
            OrganizationUser.objects.create(
                user=admin_user, organization=org2, is_admin=True
            )
            self.client.force_login(user=admin_user)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            response = self.client.get(org2_url)
            self.assertEqual(response.status_code, 200)

    def test_organization_geo_settings_user_access_levels(self):
        org1 = self._create_org(name="Org 1")
        regular_member = self._create_user(
            username="regular_member", email="member@test.com"
        )
        OrganizationUser.objects.create(user=regular_member, organization=org1)
        url = reverse("geo_api:organization_geo_settings", args=[org1.pk])

        with self.subTest("Regular organization member cannot access"):
            self.client.force_login(user=regular_member)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 403)

        with self.subTest("Organization admin can access"):
            org_admin = self._create_user(
                username="org_admin", email="orgadmin@test.com"
            )
            OrganizationUser.objects.create(
                user=org_admin, organization=org1, is_admin=True
            )
            self._add_model_permission(org_admin, OrganizationGeoSettings, ["view"])
            self.client.force_login(user=org_admin)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)

        with self.subTest("Superuser can access without explicit permissions"):
            superuser = self._get_admin()
            self.client.force_login(user=superuser)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)

    def test_organization_geo_settings_non_existent_organization(self):
        org = self._create_org(name="Org 1")
        admin_user = self._create_user(username="admin_user", email="admin@test.com")
        OrganizationUser.objects.create(
            user=admin_user, organization=org, is_admin=True
        )
        self._add_model_permission(
            admin_user, OrganizationGeoSettings, ["view", "change"]
        )
        self.client.force_login(user=admin_user)
        fake_uuid = uuid.uuid4()
        url = reverse("geo_api:organization_geo_settings", args=[fake_uuid])

        with self.subTest("GET returns 404"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 404)

        with self.subTest("PUT returns 404"):
            response = self.client.put(
                url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 404)

        with self.subTest("PATCH returns 404"):
            response = self.client.patch(
                url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 404)

        with self.subTest("Cannot update without change permission"):
            # remove change permission for this user and attempt update on a
            # real organization's geo settings URL so the request fails with
            # HTTP 403 (forbidden) instead of 404 (not found).
            content_type = ContentType.objects.get_for_model(OrganizationGeoSettings)
            change_perm = content_type.permission_set.get(
                codename=f"change_{OrganizationGeoSettings._meta.model_name}"
            )
            admin_user.user_permissions.remove(change_perm)
            real_url = reverse("geo_api:organization_geo_settings", args=[org.pk])
            response = self.client.put(
                real_url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)
            response = self.client.patch(
                real_url,
                {"estimated_location_enabled": False},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)

    def test_floorplan_create_rejects_unmanaged_location(self):
        managed = self._create_org(name="managed")
        other = self._create_org(name="other")
        location = self._create_location(organization=other, type="indoor")
        self.client.force_login(self._create_administrator([managed]))
        response = self.client.post(
            reverse("geo_api:list_floorplan"),
            {
                "floor": 1,
                "image": self._get_simpleuploadedfile(),
                "location": location.pk,
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("location", response.data)
        self.assertFalse(
            self.floorplan_model.objects.filter(location=location).exists()
        )
