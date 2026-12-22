from unittest.mock import patch

from django.contrib import admin
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils.html import escape
from swapper import load_model

from openwisp_controller.config.tests.utils import (
    TestDeviceAdminMixin,
    TestVpnX509Mixin,
    TestWireguardVpnMixin,
)
from openwisp_users.tests.utils import TestMultitenantAdminMixin
from openwisp_utils.tests import AssertNumQueriesSubTestMixin

from .helpers import SubnetDivisionAdminTestMixin, SubnetDivisionTestMixin

Subnet = load_model("openwisp_ipam", "Subnet")
IpAddress = load_model("openwisp_ipam", "IpAddress")
Device = load_model("config", "Device")
Config = load_model("config", "Config")
SubnetDivisionIndex = load_model("subnet_division", "SubnetDivisionIndex")


class TestSubnetAdmin(
    SubnetDivisionAdminTestMixin,
    TestWireguardVpnMixin,
    TestMultitenantAdminMixin,
    TestCase,
):
    ipam_label = "openwisp_ipam"
    config_label = "config"

    def test_related_links(self):
        device_changelist = reverse(f"admin:{self.config_label}_device_changelist")
        subnet = self.config.subnetdivisionindex_set.first().subnet
        url = f"{device_changelist}?subnet={subnet.pk}"
        with self.subTest("Test changelist view"):
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_subnet_changelist")
            )
            self.assertContains(
                response,
                f'<a href="{url}">{self.config.device.name}</a>',
            )

        with self.subTest("Test change view"):
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_subnet_change", args=[subnet.pk])
            )
            self.assertContains(
                response,
                f'<a href="{url}">{self.config.device.name}</a>',
            )

        with self.subTest("Test device name is escaped"):
            Device.objects.filter(pk=self.config.device_id).update(name="<b>device</b>")
            self.config.device.refresh_from_db()
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_subnet_changelist")
            )
            self.assertContains(
                response, f'<a href="{url}">&lt;b&gt;device&lt;/b&gt;</a>'
            )
            self.assertNotContains(response, "<b>device</b>")

        with self.subTest(
            "Test See all devices link scopes to exact VPN subnet across orgs"
        ):
            acme = self._create_org(name="acme")
            globex = self._create_org(name="globex")
            acme_subnet = self._create_subnet(
                name="acme-vpn-subnet", subnet="10.8.0.0/24", organization=acme
            )
            globex_subnet = self._create_subnet(
                name="globex-vpn-subnet", subnet="10.8.0.0/24", organization=globex
            )
            acme_vpn = self._create_wireguard_vpn(
                name="acme-wg", subnet=acme_subnet, organization=acme
            )
            globex_vpn = self._create_wireguard_vpn(
                name="globex-wg", subnet=globex_subnet, organization=globex
            )
            acme_tpl = self._create_template(
                name="acme-wg-tpl",
                type="vpn",
                vpn=acme_vpn,
                organization=acme,
                auto_cert=True,
                config={},
            )
            globex_tpl = self._create_template(
                name="globex-wg-tpl",
                type="vpn",
                vpn=globex_vpn,
                organization=globex,
                auto_cert=True,
                config={},
            )
            acme_device = self._create_device(
                name="acme-router",
                mac_address="00:11:22:33:44:81",
                organization=acme,
            )
            globex_device = self._create_device(
                name="globex-router",
                mac_address="00:11:22:33:44:82",
                organization=globex,
            )
            self._create_config(device=acme_device).templates.add(acme_tpl)
            self._create_config(device=globex_device).templates.add(globex_tpl)
            see_all_url = f"{device_changelist}?subnet={acme_subnet.pk}"
            changelist_res = self.client.get(
                reverse(f"admin:{self.ipam_label}_subnet_changelist")
            )
            self.assertContains(
                changelist_res,
                f'<a href="{see_all_url}">See all devices</a>',
            )
            change_res = self.client.get(
                reverse(
                    f"admin:{self.ipam_label}_subnet_change",
                    args=[acme_subnet.pk],
                )
            )
            self.assertContains(
                change_res,
                f'<a href="{see_all_url}">See all devices</a>',
            )
            filtered_res = self.client.get(see_all_url)
            self.assertEqual(filtered_res.status_code, 200)
            self.assertContains(filtered_res, acme_device.name)
            self.assertNotContains(filtered_res, globex_device.name)
            self.assertNotContains(filtered_res, escape(self.config.device.name))

    def test_related_device_link_uses_exact_subnet(self):
        org1 = self.config.device.organization
        root = self._create_subnet(
            name="root", subnet="10.75.0.0/16", organization=org1
        )
        rule = self._get_device_subdivision_rule(
            size=24,
            number_of_subnets=1,
            number_of_ips=1,
            master_subnet=root,
            organization=org1,
            label="LAN",
        )
        # Provision synchronously because TestCase does not commit.
        child = rule.rule_class.create_subnets_ips(self.config, rule)["subnets"][0]
        org2 = self._create_org(name="other-org")
        other_subnet = self._create_subnet(
            name="other-subnet", subnet=str(child.subnet), organization=org2
        )
        vpn = self._create_wireguard_vpn(
            name="other-vpn", subnet=other_subnet, organization=org2
        )
        template = self._create_template(
            name="other-template",
            type="vpn",
            vpn=vpn,
            organization=org2,
            auto_cert=True,
            config={},
        )
        other_device = self._create_device(
            name="other-device",
            mac_address="00:11:22:33:44:89",
            organization=org2,
        )
        self._create_config(device=other_device).templates.add(template)
        url = reverse(f"admin:{self.config_label}_device_changelist")
        url += f"?subnet={child.pk}"
        response = self.client.get(
            reverse(f"admin:{self.ipam_label}_subnet_change", args=[child.pk])
        )
        self.assertTrue(
            f'href="{url}"'.encode() in response.content,
            "The related device link must select the exact subnet",
        )
        devices = list(self.client.get(url).context["cl"].queryset)
        self.assertIn(self.config.device, devices)
        self.assertNotIn(other_device, devices)

    def test_device_filter(self):
        subnet_changelist = reverse(f"admin:{self.ipam_label}_subnet_changelist")
        config2 = self._create_config(
            device=self._create_device(name="device-2", mac_address="00:11:22:33:44:56")
        )
        self._mock_subnet_division_rule(config2, self.master_subnet, self.rule)
        url = f"{subnet_changelist}?device={self.config.device.name}"
        response = self.client.get(url)
        self.assertContains(
            response,
            self.config.device.name,
        )
        self.assertNotContains(response, config2.device.name)

    def test_device_filter_mutitenancy(self):
        # Create subnet and device for another organization
        org2 = self._create_org(name="org2")
        master_subnet2 = self._get_master_subnet(organization=org2)
        config2 = self._create_config(
            device=self._create_device(name="org2-device", organization=org2)
        )
        rule2 = self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            organization=org2,
            master_subnet=master_subnet2,
        )
        self._mock_subnet_division_rule(config2, master_subnet2, rule2)
        administrator = self._create_administrator([org2])
        self.client.logout()
        self.client.force_login(administrator)

        response = self.client.get(
            reverse(f"admin:{self.ipam_label}_subnet_changelist")
        )
        self.assertNotContains(response, self.config.device.name)
        self.assertContains(response, config2.device.name)

    def test_vpn_filter(self):
        subnet_changelist = reverse(f"admin:{self.ipam_label}_subnet_changelist")
        org = self._get_org()
        subnet1 = self._create_subnet(
            name="Subnet 1", subnet="172.16.0.0/24", organization=org
        )
        subnet2 = self._create_subnet(
            name="Subnet 2", subnet="172.16.1.0/24", organization=org
        )
        vpn = self._create_wireguard_vpn(subnet=subnet1, organization=org)
        url = f"{subnet_changelist}?vpn={vpn.id}"
        response = self.client.get(url)
        self.assertContains(
            response,
            subnet1.name,
        )
        self.assertNotContains(response, self.master_subnet.name)
        self.assertNotContains(response, subnet2.name)

    def test_vpn_filter_mutitenancy(self):
        subnet_changelist = reverse(f"admin:{self.ipam_label}_subnet_changelist")
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        subnet1 = self._create_subnet(
            name="Subnet 1", subnet="172.16.0.0/24", organization=org1
        )
        subnet2 = self._create_subnet(
            name="Subnet 2", subnet="172.16.1.0/24", organization=org2
        )
        vpn1 = self._create_wireguard_vpn(subnet=subnet1, organization=org1)
        administrator = self._create_administrator([org2])
        self.client.logout()
        self.client.force_login(administrator)
        url = f"{subnet_changelist}?vpn={vpn1.id}"
        response = self.client.get(url)
        self.assertNotContains(
            response,
            subnet1.name,
        )
        self.assertNotContains(
            response,
            subnet2.name,
        )

    @patch("openwisp_controller.subnet_division.settings.HIDE_GENERATED_SUBNETS", True)
    def test_hide_generated_subnets(self):
        with self.subTest("Test SubnetAdmin"):
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_subnet_changelist")
            )
            self.assertNotContains(response, f"{self.rule.label}_subnet")

        with self.subTest("Test IpAddressAdmin"):
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_ipaddress_changelist")
            )
            self.assertNotContains(response, f"{self.rule.label}_subnet")

    def test_not_hide_generated_subnets(self):
        with self.subTest("Test SubnetAdmin"):
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_subnet_changelist")
            )
            self.assertContains(response, "TEST_subnet")

        with self.subTest("Test IpAddressAdmin"):
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_ipaddress_changelist")
            )
            self.assertContains(response, "TEST_subnet")

    def test_subnet_division_rule_filter(self):
        device_subnet = self._create_subnet(
            name="Device Subnet", subnet="192.168.0.0/16"
        )
        vpn_subnet = self._create_subnet(name="VPN Subnet", subnet="172.16.0.0/16")
        device_rule = self._get_device_subdivision_rule(
            master_subnet=device_subnet, label="LAN"
        )
        vpn_rule = self._get_vpn_subdivision_rule(master_subnet=vpn_subnet, label="VPN")

        path = reverse(f"admin:{self.ipam_label}_subnet_changelist")
        response = self.client.get(path)
        self.assertContains(response, vpn_subnet.name)
        self.assertContains(response, device_subnet.name)

        url = f"{path}?rule_type={vpn_rule.type}"
        response = self.client.get(url)
        self.assertContains(response, vpn_subnet.name)
        self.assertNotContains(response, device_subnet.name)

        url = f"{path}?rule_type={device_rule.type}"
        response = self.client.get(url)
        self.assertContains(response, device_subnet.name)
        self.assertNotContains(response, vpn_subnet.name)


class TestIPAdmin(
    AssertNumQueriesSubTestMixin,
    SubnetDivisionAdminTestMixin,
    TestWireguardVpnMixin,
    TestMultitenantAdminMixin,
    TestCase,
):
    ipam_label = "openwisp_ipam"
    config_label = "config"

    def _create_vpn_ip_device(
        self, org, name, mac_address, subnet_cidr="172.16.0.0/24", vpn_name="wg-vpn"
    ):
        subnet = self._create_subnet(
            name=f"{vpn_name}-subnet", subnet=subnet_cidr, organization=org
        )
        vpn = self._create_wireguard_vpn(name=vpn_name, subnet=subnet, organization=org)
        template = self._create_template(
            name=f"{vpn_name}-template",
            type="vpn",
            vpn=vpn,
            organization=org,
            auto_cert=True,
            config={},
        )
        device = self._create_device(
            name=name, mac_address=mac_address, organization=org
        )
        config = self._create_config(device=device)
        config.templates.add(template)
        return device, vpn, config.vpnclient_set.get().ip

    def test_provisioned_ip_readonly_change_view(self):
        ip_id = self.rule.subnetdivisionindex_set.filter(ip__isnull=False).first().ip_id
        response = self.client.get(
            reverse(f"admin:{self.ipam_label}_ipaddress_change", args=[ip_id])
        )
        self.assertNotContains(
            response, '<select name="subnet" required="" id="id_subnet"'
        )
        self.assertNotContains(response, '<input type="text" name="ip_address"')

    def test_related_device_links(self):
        org = self._get_org()
        index_ip = self.rule.subnetdivisionindex_set.filter(ip__isnull=False).first().ip
        vpn_device, vpn, vpn_ip = self._create_vpn_ip_device(
            org=org, name="vpn-device", mac_address="00:11:22:33:44:66"
        )
        index_url = reverse(
            f"admin:{self.config_label}_device_change", args=[self.config.device_id]
        )
        vpn_url = reverse(
            f"admin:{self.config_label}_device_change", args=[vpn_device.pk]
        )

        with self.subTest("Test changelist view"):
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_ipaddress_changelist")
            )
            self.assertContains(
                response,
                f'<a href="{index_url}">{self.config.device.name}</a>',
            )
            self.assertContains(
                response,
                f'<a href="{vpn_url}">{vpn_device.name}</a>',
            )
            self.assertContains(response, vpn.ip.ip_address)
            self.assertNotContains(response, "?ip_address=")
            self.assertIsNone(
                admin.site._registry[IpAddress].related_device(IpAddress())
            )

        with self.subTest("Test change view for SubnetDivisionIndex IP"):
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_ipaddress_change", args=[index_ip.pk])
            )
            self.assertContains(
                response,
                f'<a href="{index_url}">{self.config.device.name}</a>',
            )

        with self.subTest("Test change view for VpnClient IP"):
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_ipaddress_change", args=[vpn_ip.pk])
            )
            self.assertContains(
                response,
                f'<a href="{vpn_url}">{vpn_device.name}</a>',
            )
            self.assertNotContains(response, 'name="related_device"')

        with self.subTest("Test device name is escaped"):
            Device.objects.filter(pk=self.config.device_id).update(name="<b>device</b>")
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_ipaddress_changelist")
            )
            self.assertContains(
                response, f'<a href="{index_url}">&lt;b&gt;device&lt;/b&gt;</a>'
            )
            self.assertNotContains(response, "<b>device</b>")

        with self.subTest("Test HIDE_GENERATED_SUBNETS keeps VpnClient IP"):
            with patch(
                "openwisp_controller.subnet_division.settings.HIDE_GENERATED_SUBNETS",
                True,
            ):
                response = self.client.get(
                    reverse(f"admin:{self.ipam_label}_ipaddress_changelist")
                )
            self.assertNotContains(response, index_ip.ip_address)
            self.assertContains(
                response,
                f'<a href="{vpn_url}">{vpn_device.name}</a>',
            )

        with self.subTest(
            "Test identical IP across orgs links directly to owning device"
        ):
            acme = self._create_org(name="acme")
            globex = self._create_org(name="globex")
            acme_device, _, acme_ip = self._create_vpn_ip_device(
                org=acme,
                name="acme-router",
                mac_address="00:11:22:33:44:91",
                subnet_cidr="10.8.0.0/24",
                vpn_name="acme-wg",
            )
            globex_device, _, globex_ip = self._create_vpn_ip_device(
                org=globex,
                name="globex-router",
                mac_address="00:11:22:33:44:92",
                subnet_cidr="10.8.0.0/24",
                vpn_name="globex-wg",
            )
            self.assertEqual(acme_ip.ip_address, globex_ip.ip_address)
            acme_url = reverse(
                f"admin:{self.config_label}_device_change", args=[acme_device.pk]
            )
            globex_url = reverse(
                f"admin:{self.config_label}_device_change", args=[globex_device.pk]
            )
            changelist_res = self.client.get(
                reverse(f"admin:{self.ipam_label}_ipaddress_changelist")
            )
            self.assertContains(
                changelist_res, f'<a href="{acme_url}">{acme_device.name}</a>'
            )
            self.assertContains(
                changelist_res, f'<a href="{globex_url}">{globex_device.name}</a>'
            )
            change_res = self.client.get(
                reverse(
                    f"admin:{self.ipam_label}_ipaddress_change",
                    args=[acme_ip.pk],
                )
            )
            self.assertContains(
                change_res, f'<a href="{acme_url}">{acme_device.name}</a>'
            )
            self.assertNotContains(change_res, globex_device.name)
            device_res = self.client.get(acme_url)
            self.assertEqual(device_res.status_code, 200)
            self.assertContains(device_res, acme_device.name)
            self.assertNotContains(device_res, globex_device.name)

    def test_changelist_no_n_plus_1_queries(self):
        changelist_url = reverse(f"admin:{self.ipam_label}_ipaddress_changelist")
        org = self._get_org()
        # Warm up cached admin context queries (e.g. unread notifications badge)
        self.client.get(changelist_url)
        with self.assertNumQueries(6):
            response = self.client.get(changelist_url)
        self.assertEqual(response.status_code, 200)
        # Confirm query count stays constant as more IPs are added
        for idx in range(2, 5):
            cfg = self._create_config(
                device=self._create_device(
                    name=f"extra-device-{idx}",
                    mac_address=f"00:11:22:33:44:7{idx}",
                    organization=org,
                )
            )
            self._mock_subnet_division_rule(cfg, self.master_subnet, self.rule)
        self._create_vpn_ip_device(
            org=org,
            name="vpn-device-extra",
            mac_address="00:11:22:33:44:88",
            subnet_cidr="172.16.1.0/24",
            vpn_name="wg-vpn-extra",
        )
        with self.assertNumQueries(6):
            response = self.client.get(changelist_url)
        self.assertEqual(response.status_code, 200)

    def test_related_device_multitenancy_and_shared_ip(self):
        org1 = self._get_org()
        org2 = self._create_org(name="org2")
        org2_subnet = self._create_subnet(
            name="org2-subnet", subnet="172.17.0.0/24", organization=org2
        )
        org2_ip = org2_subnet.request_ip()
        # Simulate a cross-organization link pointing to org1 device
        SubnetDivisionIndex.objects.create(
            rule=self.rule,
            config=self.config,
            ip=org2_ip,
            keyword="cross_org_ip",
        )
        # Shared subnet (organization=None) IP linked to org1 device via VpnClient
        shared_subnet = self._create_subnet(
            name="shared-subnet", subnet="172.18.0.0/24", organization=None
        )
        shared_vpn = self._create_wireguard_vpn(
            name="shared-wg", subnet=shared_subnet, organization=None
        )
        shared_template = self._create_template(
            name="shared-wg-tpl",
            type="vpn",
            vpn=shared_vpn,
            organization=org1,
            auto_cert=True,
            config={},
        )
        self.config.templates.add(shared_template)
        shared_ip = self.config.vpnclient_set.get(vpn=shared_vpn).ip
        administrator = self._create_administrator([org2])
        self.client.logout()
        self.client.force_login(administrator)

        with self.subTest("Cross-org IP in org2 subnet hides org1 device name"):
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_ipaddress_changelist")
            )
            self.assertContains(response, org2_ip.ip_address)
            self.assertNotContains(response, self.config.device.name)
            change_response = self.client.get(
                reverse(f"admin:{self.ipam_label}_ipaddress_change", args=[org2_ip.pk])
            )
            self.assertNotContains(change_response, self.config.device.name)

        with self.subTest("Non-superuser lookup ignores org1 device on shared IP"):
            model_admin = admin.site._registry[IpAddress]
            changelist_path = reverse(f"admin:{self.ipam_label}_ipaddress_changelist")
            request = RequestFactory().get(changelist_path)
            request.user = administrator
            superuser_request = RequestFactory().get(changelist_path)
            superuser_request.user = self._get_admin()
            with patch(
                "openwisp_ipam.admin.IpAddressAdmin.get_queryset",
                return_value=IpAddress.objects.filter(pk=shared_ip.pk),
            ):
                qs = model_admin.get_queryset(request)
                annotated_ip = qs.get(pk=shared_ip.pk)
                superuser_qs = model_admin.get_queryset(superuser_request)
                superuser_ip = superuser_qs.get(pk=shared_ip.pk)
            self.assertIsNotNone(model_admin.related_device(superuser_ip))
            self.assertIsNone(model_admin.related_device(annotated_ip))


class TestDeviceAdmin(
    SubnetDivisionAdminTestMixin,
    TestWireguardVpnMixin,
    TestMultitenantAdminMixin,
    TestCase,
):
    ipam_label = "openwisp_ipam"
    config_label = "config"

    def test_subnet_filter(self):
        org = self._get_org()
        device_changelist = reverse(f"admin:{self.config_label}_device_changelist")
        device2 = self._create_device(name="device-2", mac_address="00:11:22:33:44:56")
        subnet = self.config.subnetdivisionindex_set.first().subnet
        vpn_subnet = self._create_subnet(
            name="wg-subnet-filter", subnet="172.16.0.0/24", organization=org
        )
        vpn = self._create_wireguard_vpn(
            name="wg-subnet-vpn", subnet=vpn_subnet, organization=org
        )
        vpn_template = self._create_template(
            name="wg-subnet-tpl",
            type="vpn",
            vpn=vpn,
            organization=org,
            auto_cert=True,
            config={},
        )
        vpn_device = self._create_device(
            name="vpn-subnet-device", mac_address="00:11:22:33:44:68", organization=org
        )
        self._create_config(device=vpn_device).templates.add(vpn_template)

        with self.subTest("Filter by SubnetDivisionIndex CIDR"):
            url = (
                f"{device_changelist}?subnet={subnet.subnet}"
                "&config__backend__exact=netjsonconfig.OpenWrt"
            )
            response = self.client.get(url)
            self.assertContains(response, self.config.device.name)
            self.assertNotContains(response, device2.name)
            self.assertNotContains(response, vpn_device.name)

        with self.subTest("Filter by master subnet CIDR and UUID"):
            for param in (self.master_subnet.subnet, self.master_subnet.pk):
                response = self.client.get(f"{device_changelist}?subnet={param}")
                self.assertContains(response, self.config.device.name)
                self.assertNotContains(response, vpn_device.name)

        with self.subTest("Filter by VpnClient subnet CIDR and UUID"):
            for param in (vpn_subnet.subnet, vpn_subnet.pk):
                response = self.client.get(f"{device_changelist}?subnet={param}")
                self.assertContains(response, vpn_device.name)
                self.assertNotContains(response, self.config.device.name)
                self.assertNotContains(response, device2.name)

    def test_ip_address_filter(self):
        org = self._get_org()
        device_changelist = reverse(f"admin:{self.config_label}_device_changelist")
        device2 = self._create_device(
            name="device-2", mac_address="00:11:22:33:44:56", organization=org
        )
        index_ip = (
            self.config.subnetdivisionindex_set.filter(ip__isnull=False).first().ip
        )
        vpn_subnet = self._create_subnet(
            name="wg-subnet", subnet="172.16.0.0/24", organization=org
        )
        vpn = self._create_wireguard_vpn(
            name="wg-filter", subnet=vpn_subnet, organization=org
        )
        vpn_template = self._create_template(
            name="wg-filter-tpl",
            type="vpn",
            vpn=vpn,
            organization=org,
            auto_cert=True,
            config={},
        )
        vpn_device = self._create_device(
            name="vpn-device", mac_address="00:11:22:33:44:77", organization=org
        )
        vpn_config = self._create_config(device=vpn_device)
        vpn_config.templates.add(vpn_template)
        vpn_ip = vpn_config.vpnclient_set.get().ip

        with self.subTest("Filter by SubnetDivisionIndex IP"):
            response = self.client.get(
                f"{device_changelist}?ip_address= {index_ip.ip_address} "
            )
            self.assertContains(response, self.config.device.name)
            self.assertNotContains(response, device2.name)
            self.assertNotContains(response, vpn_device.name)

        with self.subTest("Filter by VpnClient IP"):
            response = self.client.get(
                f"{device_changelist}?ip_address={vpn_ip.ip_address}"
            )
            self.assertContains(response, vpn_device.name)
            self.assertNotContains(response, self.config.device.name)
            self.assertNotContains(response, device2.name)

        with self.subTest("Invalid IP returns empty queryset cleanly"):
            response = self.client.get(f"{device_changelist}?ip_address=invalid-ip")
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Invalid IP address.")
            self.assertNotContains(response, self.config.device.name)
            self.assertNotContains(response, vpn_device.name)

        with self.subTest("IPv6 zone ID IP returns empty queryset cleanly"):
            response = self.client.get(f"{device_changelist}?ip_address=fe80::1%25eth0")
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Invalid IP address.")
            self.assertNotContains(response, self.config.device.name)
            self.assertNotContains(response, device2.name)
            self.assertNotContains(response, vpn_device.name)

    def test_ip_address_filter_multitenancy(self):
        org2 = self._create_org(name="org2")
        master_subnet2 = self._get_master_subnet(
            subnet="10.1.0.0/16", organization=org2
        )
        config2 = self._create_config(
            device=self._create_device(name="org2-device", organization=org2)
        )
        rule2 = self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            organization=org2,
            master_subnet=master_subnet2,
            label="OW2",
        )
        self._mock_subnet_division_rule(config2, master_subnet2, rule2)
        org1_ip = (
            self.config.subnetdivisionindex_set.filter(ip__isnull=False).first().ip
        )
        org2_ip = config2.subnetdivisionindex_set.filter(ip__isnull=False).first().ip
        administrator = self._create_administrator([org2])
        self.client.logout()
        self.client.force_login(administrator)
        device_changelist = reverse(f"admin:{self.config_label}_device_changelist")
        response = self.client.get(
            f"{device_changelist}?ip_address={org1_ip.ip_address}"
        )
        self.assertNotContains(response, self.config.device.name)
        self.assertNotContains(response, config2.device.name)
        response = self.client.get(
            f"{device_changelist}?ip_address={org2_ip.ip_address}"
        )
        self.assertContains(response, config2.device.name)
        self.assertNotContains(response, self.config.device.name)

    def test_subnet_filter_multitenancy(self):
        # Create subnet and device for another organization
        org2 = self._create_org(name="org2")
        master_subnet2 = self._get_master_subnet(
            subnet="10.1.0.0/16", organization=org2
        )
        config2 = self._create_config(
            device=self._create_device(name="org2-device", organization=org2)
        )
        rule2 = self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            organization=org2,
            master_subnet=master_subnet2,
            label="OW2",
        )
        self._mock_subnet_division_rule(config2, master_subnet2, rule2)
        administrator = self._create_administrator([org2])
        self.client.logout()
        self.client.force_login(administrator)
        device_changelist = reverse(f"admin:{self.config_label}_device_changelist")
        response = self.client.get(device_changelist)
        self.assertNotContains(response, self.config.device.name)
        self.assertContains(response, config2.device.name)
        org1_subnet = self.config.subnetdivisionindex_set.first().subnet
        for param in (org1_subnet.pk, org1_subnet.subnet):
            res = self.client.get(f"{device_changelist}?subnet={param}")
            self.assertNotContains(res, self.config.device.name)
            self.assertNotContains(res, config2.device.name)
        res = self.client.get(f"{device_changelist}?subnet={master_subnet2.pk}")
        self.assertContains(res, config2.device.name)
        self.assertNotContains(res, self.config.device.name)
        # Even if org2 has a subnet with the same CIDR as org1_subnet,
        # org1's UUID must return 0 devices and the CIDR returns only org2's device.
        overlap_subnet = self._create_subnet(
            name="org2-overlap", subnet=str(org1_subnet.subnet), organization=org2
        )
        overlap_device = self._create_device(
            name="org2-overlap-device",
            mac_address="00:11:22:33:44:99",
            organization=org2,
        )
        overlap_config = self._create_config(device=overlap_device)
        SubnetDivisionIndex.objects.create(
            rule=rule2,
            config=overlap_config,
            subnet=overlap_subnet,
            keyword="org2_overlap",
        )
        res_uuid = self.client.get(f"{device_changelist}?subnet={org1_subnet.pk}")
        self.assertNotContains(res_uuid, self.config.device.name)
        self.assertNotContains(res_uuid, overlap_device.name)
        res_cidr = self.client.get(f"{device_changelist}?subnet={org1_subnet.subnet}")
        self.assertContains(res_cidr, overlap_device.name)
        self.assertNotContains(res_cidr, self.config.device.name)

    def test_delete_device(self):
        self.config.device.deactivate()
        self.config.set_status_deactivated()
        device_response = self.client.post(
            reverse(
                f"admin:{self.config_label}_device_delete",
                args=[self.config.device_id],
            ),
            {"post": "yes"},
        )
        self.assertEqual(device_response.status_code, 302)
        self.assertEqual(Device.objects.count(), 0)
        self.assertEqual(self.subnet_query.exclude(id=self.master_subnet.id).count(), 0)

        subnet_response = self.client.get(
            reverse(f"admin:{self.ipam_label}_subnet_changelist")
        )
        self.assertEqual(subnet_response.status_code, 200)
        self.assertContains(subnet_response, self.config.device.name, 1)


class TestTransactionDeviceAdmin(
    SubnetDivisionTestMixin,
    TestVpnX509Mixin,
    TestDeviceAdminMixin,
    TransactionTestCase,
):
    ipam_label = "openwisp_ipam"
    config_label = "config"

    def test_vpn_template_switch_checksum_db(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        org = self._get_org()
        vpn1_subnet = self._get_master_subnet(organization=org, subnet="10.0.0.0/24")
        self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            organization=org,
            master_subnet=vpn1_subnet,
            label="VPN1",
        )
        vpn1 = self._create_vpn(name="vpn1", organization=org, subnet=vpn1_subnet)
        vpn2_subnet = self._get_master_subnet(organization=org, subnet="10.0.1.0/24")
        self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            organization=org,
            master_subnet=vpn2_subnet,
            label="VPN2",
        )
        vpn2 = self._create_vpn(name="vpn2", organization=org, subnet=vpn2_subnet)
        vpn1_template = self._create_template(
            organization=org,
            name="vpn1-template",
            type="vpn",
            vpn=vpn1,
            default_values={
                "VPN1_subnet1_ip1": "10.0.0.1",
                "VPN1_prefix": "24",
                "ifname": "tun0",
            },
            auto_cert=True,
            config={},
        )
        vpn1_template.config["openvpn"][0]["dev"] = "{{ ifname }}"
        vpn1_template.config.update(
            {
                "network": [
                    {
                        "config_name": "interface",
                        "config_value": "lan",
                        "ipaddr": "{{ VPN1_subnet1_ip1 }}",
                        "netmask": "255.255.255.240",
                    }
                ],
            }
        )
        vpn1_template.full_clean()
        vpn1_template.save()
        vpn2_template = self._create_template(
            organization=org,
            name="vpn2-template",
            type="vpn",
            vpn=vpn2,
            default_values={
                "VPN2_subnet1_ip1": "10.0.1.1",
                "VPN2_prefix": "32",
                "ifname": "tun1",
            },
            auto_cert=True,
            config={},
        )
        vpn2_template.config["openvpn"][0]["dev"] = "{{ ifname }}"
        vpn2_template.config.update(
            {
                "network": [
                    {
                        "config_name": "interface",
                        "config_value": "lan",
                        "ipaddr": "{{ VPN2_subnet1_ip1 }}",
                        "netmask": "255.255.255.240",
                    }
                ],
            }
        )
        vpn2_template.full_clean()
        vpn2_template.save()
        default_template = self._create_template(
            name="default-template",
            default=True,
        )
        path = reverse(f"admin:{self.config_label}_device_add")
        params = self._get_device_params(org=org)
        params.update(
            {"config-0-templates": f"{default_template.pk},{vpn1_template.pk}"}
        )
        response = self.client.post(path, data=params, follow=True)
        self.assertEqual(response.status_code, 200)
        config = Config.objects.get(device__name=params["name"])
        config.refresh_from_db()
        config._invalidate_backend_instance_cache()
        initial_checksum = config.checksum
        self.assertEqual(config.checksum_db, initial_checksum)
        self.assertEqual(config.vpnclient_set.count(), 1)
        self.assertEqual(config.vpnclient_set.first().vpn, vpn1)

        path = reverse(
            f"admin:{self.config_label}_device_change", args=[config.device_id]
        )
        params.update(
            {
                "config-0-templates": f"{default_template.pk},{vpn2_template.pk}",
                "config-0-id": str(config.pk),
                "config-0-device": str(config.device_id),
                "config-INITIAL_FORMS": 1,
                "_continue": True,
            }
        )
        response = self.client.post(path, data=params, follow=True)
        self.assertEqual(response.status_code, 200)
        config.refresh_from_db()
        config._invalidate_backend_instance_cache()
        self.assertEqual(config.status, "modified")
        self.assertEqual(config.vpnclient_set.count(), 1)
        self.assertEqual(config.vpnclient_set.first().vpn, vpn2)
        self.assertNotEqual(config.checksum, initial_checksum)
        self.assertEqual(config.checksum, config.checksum_db)
