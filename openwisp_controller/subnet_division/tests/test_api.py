from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from openwisp_controller.config import settings as config_app_settings
from openwisp_utils.tests import AssertNumQueriesSubTestMixin

from .helpers import SubnetDivisionTestMixin


class TestSubnetDivisionDeviceApi(
    AssertNumQueriesSubTestMixin,
    SubnetDivisionTestMixin,
    TestCase,
):
    @patch.object(config_app_settings, "WHOIS_CONFIGURED", False)
    def test_device_list_filter_by_provisioned_ip_and_subnet(self):
        admin = self._get_admin()
        self.client.force_login(admin)
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")

        master1 = self._get_master_subnet(subnet="10.40.0.0/16", organization=org1)
        rule1 = self._get_device_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            organization=org1,
            master_subnet=master1,
            label="LAN1",
        )
        d1 = self._create_device_config(
            device_opts={
                "name": "sd-device-1",
                "mac_address": "00:11:22:33:44:55",
                "organization": org1,
            }
        )
        self._mock_subnet_division_rule(d1.config, master1, rule1)
        child1 = (
            d1.config.subnetdivisionindex_set.filter(ip__isnull=True).first().subnet
        )
        ip1 = d1.config.subnetdivisionindex_set.filter(ip__isnull=False).first().ip

        master2 = self._get_master_subnet(subnet="10.50.0.0/16", organization=org2)
        rule2 = self._get_device_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            organization=org2,
            master_subnet=master2,
            label="LAN2",
        )
        d2 = self._create_device_config(
            device_opts={
                "name": "sd-device-2",
                "mac_address": "00:11:22:33:44:66",
                "organization": org2,
            }
        )
        self._mock_subnet_division_rule(d2.config, master2, rule2)
        ip2 = d2.config.subnetdivisionindex_set.filter(ip__isnull=False).first().ip

        path = reverse("config_api:device_list")

        def _assert_single(response, device):
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["count"], 1)
            self.assertEqual(response.data["results"][0]["id"], str(device.pk))

        with self.subTest("Filter by SubnetDivisionIndex ip_address"):
            with self.assertNumQueries(3):
                r = self.client.get(f"{path}?ip_address={ip1.ip_address}")
            _assert_single(r, d1)
            with self.assertNumQueries(3):
                r = self.client.get(f"{path}?ip_address={ip1.pk}")
            _assert_single(r, d1)

        with self.subTest("Filter by SubnetDivisionIndex subnet (child and master)"):
            for param in (child1.subnet, child1.pk, master1.subnet, master1.pk):
                with self.assertNumQueries(3):
                    r = self.client.get(f"{path}?subnet={param}")
                _assert_single(r, d1)

        with self.subTest("Org-scoped isolation for SubnetDivisionIndex filters"):
            administrator = self._create_administrator(organizations=[org1])
            self.client.force_login(administrator)
            _assert_single(self.client.get(f"{path}?ip_address={ip1.ip_address}"), d1)
            for query in (
                f"ip_address={ip2.ip_address}",
                f"ip_address={ip2.pk}",
                f"subnet={master2.subnet}",
                f"subnet={master2.pk}",
            ):
                r = self.client.get(f"{path}?{query}")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.data["count"], 0)
