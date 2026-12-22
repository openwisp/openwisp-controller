from unittest.mock import Mock, patch

from django.core.exceptions import ValidationError
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from swapper import load_model

from openwisp_controller.config.tests.utils import (
    TestDeviceAdminMixin,
    TestVpnX509Mixin,
    TestWireguardVpnMixin,
)
from openwisp_users.tests.utils import TestMultitenantAdminMixin
from openwisp_utils.tests import AdminActionPermTestMixin

from ..admin import SubnetDivisionRuleInlineFormSet
from ..filters import DeviceSubnetDivisionRuleFilter
from .helpers import SubnetDivisionAdminTestMixin, SubnetDivisionTestMixin

Subnet = load_model("openwisp_ipam", "Subnet")
SubnetDivisionRule = load_model("subnet_division", "SubnetDivisionRule")
Device = load_model("config", "Device")
Config = load_model("config", "Config")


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
        url = f"{device_changelist}?subnet={subnet.subnet}"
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
            response = self.client.get(
                reverse(f"admin:{self.ipam_label}_subnet_changelist")
            )
            self.assertContains(
                response, f'<a href="{url}">&lt;b&gt;device&lt;/b&gt;</a>'
            )
            self.assertNotContains(response, "<b>device</b>")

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


class TestIPAdmin(SubnetDivisionAdminTestMixin, TestMultitenantAdminMixin, TestCase):
    ipam_label = "openwisp_ipam"

    def test_provisioned_ip_readonly_change_view(self):
        ip_id = self.rule.subnetdivisionindex_set.filter(ip__isnull=False).first().ip_id
        response = self.client.get(
            reverse(f"admin:{self.ipam_label}_ipaddress_change", args=[ip_id])
        )
        self.assertNotContains(
            response, '<select name="subnet" required="" id="id_subnet"'
        )
        self.assertNotContains(response, '<input type="text" name="ip_address"')


class TestDeviceAdmin(
    SubnetDivisionAdminTestMixin, TestMultitenantAdminMixin, TestCase
):
    ipam_label = "openwisp_ipam"
    config_label = "config"

    def test_subnet_filter(self):
        device_changelist = reverse(f"admin:{self.config_label}_device_changelist")
        device2 = self._create_device(name="device-2", mac_address="00:11:22:33:44:56")
        subnet = self.config.subnetdivisionindex_set.first().subnet
        url = (
            f"{device_changelist}?subnet={subnet.subnet}"
            "&config__backend__exact=netjsonconfig.OpenWrt"
        )
        response = self.client.get(url)
        self.assertContains(
            response,
            self.config.device.name,
        )
        self.assertNotContains(response, device2.name)

    def test_subnet_filter_multitenancy(self):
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
            reverse(f"admin:{self.config_label}_device_changelist")
        )
        self.assertNotContains(response, self.config.device.name)
        self.assertContains(response, config2.device.name)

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


class TestSubnetDivisionRuleAdmin(
    AdminActionPermTestMixin,
    SubnetDivisionAdminTestMixin,
    TestWireguardVpnMixin,
    TestMultitenantAdminMixin,
    TestCase,
):
    config_label = "config"
    ipam_label = "openwisp_ipam"
    rule_label = "subnet_division"

    def _affected_devices_url(self):
        return (
            reverse(f"admin:{self.config_label}_device_changelist")
            + f"?subnet_division_rule={self.rule.pk}"
        )

    def test_master_subnet_choices_are_organization_scoped(self):
        other_org = self._create_org(name="other-org", slug="other-org")
        other_subnet = self._get_master_subnet(
            subnet="172.20.0.0/16", organization=other_org
        )
        administrator = self._create_administrator([self.rule.organization])
        self.client.force_login(administrator)
        response = self.client.get(
            reverse(f"admin:{self.rule_label}_subnetdivisionrule_add")
        )
        queryset = response.context["adminform"].form.fields["master_subnet"].queryset
        self.assertTrue(queryset.filter(pk=self.master_subnet.pk).exists())
        self.assertFalse(queryset.filter(pk=other_subnet.pk).exists())

        response = self.client.get(
            reverse(
                f"admin:{self.rule_label}_subnetdivisionrule_change",
                args=[self.rule.pk],
            )
        )
        self.assertNotIn("master_subnet", response.context["adminform"].form.fields)

    def test_add_rule_with_invalid_master_subnet_shows_form_error(self):
        add_url = reverse(f"admin:{self.rule_label}_subnetdivisionrule_add")
        response = self.client.post(
            add_url,
            {
                "organization": self.rule.organization_id,
                "label": "InvalidMasterSubnet",
                "type": self.rule.type,
                "master_subnet": "8bbc4b0e-0a3a-4f5e-9d9f-1a2b3c4d5e6f",
                "size": self.rule.size,
                "number_of_ips": self.rule.number_of_ips,
                "number_of_subnets": self.rule.number_of_subnets,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "Invalid master subnet.",
            response.context["adminform"].form.errors["master_subnet"],
        )

    def test_inline_delete_in_use_rule_adds_formset_error(self):
        form = Mock(
            cleaned_data={"DELETE": True},
            instance=self.rule,
        )
        formset = object.__new__(SubnetDivisionRuleInlineFormSet)
        formset.__dict__["forms"] = [form]
        with patch("django.forms.models.BaseInlineFormSet.clean"):
            with self.assertRaises(ValidationError) as error:
                formset.clean()
        self.assertIn("used by device configurations", str(error.exception))
        self.assertIn(self._affected_devices_url(), str(error.exception))

    def test_late_inline_delete_error_redirects_to_subnet_change(self):
        change_url = reverse(
            f"admin:{self.ipam_label}_subnet_change", args=[self.master_subnet.pk]
        )
        with patch(
            "openwisp_ipam.admin.SubnetAdmin.changeform_view",
            side_effect=ValidationError(
                "Rule is in use", code="subnet_division_rule_in_use"
            ),
        ):
            response = self.client.get(change_url)
        self.assertRedirects(response, change_url, fetch_redirect_response=False)

    def test_delete_in_use_rule_shows_error_with_link(self):
        delete_url = reverse(
            f"admin:{self.rule_label}_subnetdivisionrule_delete", args=[self.rule.pk]
        )
        # the confirmation page already warns and links to the devices
        response = self.client.get(delete_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "used by device configurations")
        self.assertContains(response, self._affected_devices_url())
        response = self.client.post(delete_url, {"post": "yes"}, follow=True)
        self.assertContains(response, "used by device configurations")
        self.assertContains(response, self._affected_devices_url())
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=self.rule.pk).exists())

    def test_delete_confirmation_of_unused_rule_has_no_warning(self):
        rule = self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            label="UNUSED",
        )
        response = self.client.get(
            reverse(
                f"admin:{self.rule_label}_subnetdivisionrule_delete", args=[rule.pk]
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "used by device configurations")

    def test_delete_selected_confirmation_warns_for_in_use_rules(self):
        changelist_url = reverse(
            f"admin:{self.rule_label}_subnetdivisionrule_changelist"
        )
        # without "post" Django renders the confirmation page
        response = self.client.post(
            changelist_url,
            {"action": "delete_selected", "_selected_action": [str(self.rule.pk)]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "cannot be deleted")
        self.assertContains(response, self._affected_devices_url())
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=self.rule.pk).exists())

    def test_existing_rule_fields_are_readonly(self):
        response = self.client.get(
            reverse(
                f"admin:{self.rule_label}_subnetdivisionrule_change",
                args=[self.rule.pk],
            )
        )
        self.assertEqual(response.status_code, 200)
        form_fields = response.context["adminform"].form.fields
        for field in ("master_subnet", "size", "number_of_subnets"):
            self.assertNotIn(field, form_fields)
        self.assertIn("number_of_ips", form_fields)

    def test_add_rule_fields_are_editable(self):
        response = self.client.get(
            reverse(f"admin:{self.rule_label}_subnetdivisionrule_add")
        )
        form_fields = response.context["adminform"].form.fields
        for field in ("master_subnet", "size", "number_of_subnets"):
            self.assertIn(field, form_fields)

    def test_changelist_has_organization_filter(self):
        response = self.client.get(
            reverse(f"admin:{self.rule_label}_subnetdivisionrule_changelist")
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "organization")
        filter_classes = [
            type(spec).__name__ for spec in response.context["cl"].filter_specs
        ]
        self.assertIn("MultitenantOrgFilter", filter_classes)

    def test_delete_error_with_missing_rule_redirects_to_changelist(self):
        delete_url = reverse(
            f"admin:{self.rule_label}_subnetdivisionrule_delete", args=[self.rule.pk]
        )
        changelist_url = reverse(
            f"admin:{self.rule_label}_subnetdivisionrule_changelist"
        )
        with (
            patch(
                "django.contrib.admin.ModelAdmin.delete_view",
                side_effect=ValidationError(
                    "Rule is in use", code="subnet_division_rule_in_use"
                ),
            ),
            patch(
                "openwisp_controller.subnet_division.admin."
                "SubnetDivisionRuleAdmin.get_object",
                return_value=None,
            ),
            patch(
                "openwisp_controller.subnet_division.admin."
                "SubnetDivisionRuleAdmin._in_use_error"
            ) as in_use_error,
        ):
            response = self.client.post(delete_url, {"post": "yes"})

        self.assertRedirects(response, changelist_url, fetch_redirect_response=False)
        in_use_error.assert_not_called()

    def test_delete_selected_action_blocked_for_in_use_rules(self):
        changelist_url = reverse(
            f"admin:{self.rule_label}_subnetdivisionrule_changelist"
        )
        response = self.client.post(
            changelist_url,
            {
                "action": "delete_selected",
                "_selected_action": [str(self.rule.pk)],
                "post": "yes",
            },
            follow=True,
        )
        self.assertContains(response, "cannot be deleted")
        # the error links to the devices affected by the in-use rule
        self.assertContains(response, self._affected_devices_url())
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=self.rule.pk).exists())

    def test_delete_selected_action_deletes_unused_rule(self):
        rule2 = self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            label="VPN2",
        )
        changelist_url = reverse(
            f"admin:{self.rule_label}_subnetdivisionrule_changelist"
        )
        response = self.client.post(
            changelist_url,
            {
                "action": "delete_selected",
                "_selected_action": [str(rule2.pk)],
                "post": "yes",
            },
            follow=True,
        )
        self.assertRedirects(response, changelist_url)
        self.assertFalse(SubnetDivisionRule.objects.filter(pk=rule2.pk).exists())

    def test_delete_selected_action_mixed_selection_is_blocked(self):
        rule2 = self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            label="VPN2",
        )
        changelist_url = reverse(
            f"admin:{self.rule_label}_subnetdivisionrule_changelist"
        )
        response = self.client.post(
            changelist_url,
            {
                "action": "delete_selected",
                "_selected_action": [str(self.rule.pk), str(rule2.pk)],
                "post": "yes",
            },
            follow=True,
        )
        self.assertContains(response, "cannot be deleted")
        # only the in-use rule is linked, the unused one is not listed
        self.assertContains(response, self._affected_devices_url())
        self.assertNotContains(
            response,
            reverse(f"admin:{self.config_label}_device_changelist")
            + f"?subnet_division_rule={rule2.pk}",
        )
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=self.rule.pk).exists())
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=rule2.pk).exists())

    def test_delete_selected_action_permissions(self):
        rule2 = self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            label="VPN2",
        )
        org_admin = self._create_operator(
            username="rule-org-admin", email="rule-org-admin@example.com"
        )
        self._create_org_user(
            user=org_admin, organization=rule2.organization, is_admin=True
        )
        self._test_action_permission(
            path=reverse(f"admin:{self.rule_label}_subnetdivisionrule_changelist"),
            action="delete_selected",
            user=org_admin,
            obj=rule2,
            required_perms=["delete"],
            message="Successfully deleted 1 subnet division rule.",
        )
        self.assertFalse(SubnetDivisionRule.objects.filter(pk=rule2.pk).exists())

    def test_master_subnet_delete_in_use_shows_error(self):
        """Deleting an in-use master subnet must not return a server error."""
        url = reverse(
            f"admin:{self.ipam_label}_subnet_delete", args=[self.master_subnet.pk]
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "used by device configurations")
        self.assertContains(response, self._affected_devices_url())
        response = self.client.post(url, {"post": "yes"})
        self.assertRedirects(
            response,
            reverse(
                f"admin:{self.ipam_label}_subnet_change", args=[self.master_subnet.pk]
            ),
            fetch_redirect_response=False,
        )
        response = self.client.get(response.url)
        self.assertContains(response, "used by device configurations")
        self.assertContains(response, self._affected_devices_url())
        self.assertTrue(Subnet.objects.filter(pk=self.master_subnet.pk).exists())
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=self.rule.pk).exists())

    def test_master_subnet_delete_selected_in_use_shows_error(self):
        changelist_url = reverse(f"admin:{self.ipam_label}_subnet_changelist")
        response = self.client.post(
            changelist_url,
            {
                "action": "delete_selected",
                "_selected_action": [str(self.master_subnet.pk)],
                "post": "yes",
            },
            follow=True,
        )
        self.assertContains(response, "cannot be deleted")
        self.assertContains(response, self._affected_devices_url())
        self.assertTrue(Subnet.objects.filter(pk=self.master_subnet.pk).exists())
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=self.rule.pk).exists())

    def test_parent_subnet_delete_warns_about_descendant_rules(self):
        # put the master subnet of the in-use rule under a parent subnet,
        # validation is skipped because only the hierarchy matters here
        parent = Subnet.objects.create(
            name="parent",
            subnet="10.0.0.0/8",
            organization=self.master_subnet.organization,
        )
        Subnet.objects.filter(pk=self.master_subnet.pk).update(master_subnet=parent)
        url = reverse(f"admin:{self.ipam_label}_subnet_delete", args=[parent.pk])
        response = self.client.get(url)
        self.assertContains(response, "used by device configurations")
        self.assertContains(response, self._affected_devices_url())
        response = self.client.post(url, {"post": "yes"}, follow=True)
        self.assertContains(response, self._affected_devices_url())
        changelist_url = reverse(f"admin:{self.ipam_label}_subnet_changelist")
        data = {"action": "delete_selected", "_selected_action": [str(parent.pk)]}
        response = self.client.post(changelist_url, data)
        self.assertContains(response, self._affected_devices_url())
        response = self.client.post(
            changelist_url, {**data, "post": "yes"}, follow=True
        )
        self.assertContains(response, self._affected_devices_url())
        self.assertTrue(Subnet.objects.filter(pk=parent.pk).exists())
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=self.rule.pk).exists())

    def test_master_subnet_delete_in_use_rest_api(self):
        """The REST API reports the refusal instead of failing with a 500."""
        url = reverse("ipam:subnet", args=[self.master_subnet.pk])
        response = self.client.delete(url)
        self.assertEqual(response.status_code, 400)
        self.assertIn("used by device configurations", str(response.data))
        self.assertTrue(Subnet.objects.filter(pk=self.master_subnet.pk).exists())

    def test_unused_subnet_delete_rest_api(self):
        """Subnets without in-use rules are still deletable via the API."""
        subnet = self._create_subnet(
            subnet="10.8.0.0/16", organization=self.rule.organization
        )
        url = reverse("ipam:subnet", args=[subnet.pk])
        response = self.client.delete(url)
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Subnet.objects.filter(pk=subnet.pk).exists())

    def test_delete_unused_rule_succeeds(self):
        rule2 = self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            label="VPN2",
        )
        delete_url = reverse(
            f"admin:{self.rule_label}_subnetdivisionrule_delete", args=[rule2.pk]
        )
        response = self.client.post(delete_url, {"post": "yes"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(SubnetDivisionRule.objects.filter(pk=rule2.pk).exists())


class TestDeviceSubnetDivisionRuleFilter(
    SubnetDivisionAdminTestMixin,
    TestWireguardVpnMixin,
    TestMultitenantAdminMixin,
    TestCase,
):
    config_label = "config"
    ipam_label = "openwisp_ipam"

    def test_filter_by_subnet_division_rule(self):
        device_changelist = reverse(f"admin:{self.config_label}_device_changelist")
        config2 = self._create_config(
            device=self._create_device(name="device-2", mac_address="00:11:22:33:44:56")
        )
        rule2 = self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            label="VPN2",
        )
        self._mock_subnet_division_rule(config2, self.master_subnet, rule2)
        url = f"{device_changelist}?subnet_division_rule={self.rule.id}"
        response = self.client.get(url)
        self.assertContains(response, self.config.device.name)
        self.assertNotContains(response, config2.device.name)

    def test_filter_with_uuid_object(self):
        other_config = self._create_config(
            device=self._create_device(
                name="device-without-rule", mac_address="00:11:22:33:44:99"
            )
        )
        list_filter = object.__new__(DeviceSubnetDivisionRuleFilter)
        list_filter.used_parameters = {"subnet_division_rule": self.rule.pk}
        with patch(
            "openwisp_controller.subnet_division.filters.messages.error"
        ) as error:
            queryset = list_filter.queryset(Mock(), Device.objects.all())
        error.assert_not_called()
        self.assertEqual(list(queryset), [self.config.device])
        self.assertNotIn(other_config.device, queryset)

    def test_filter_invalid_uuid_shows_error(self):
        device_changelist = reverse(f"admin:{self.config_label}_device_changelist")
        response = self.client.get(
            f"{device_changelist}?subnet_division_rule=not-a-uuid"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid subnet division rule ID")

    def test_filter_with_no_available_rules_returns_no_devices(self):
        self.config.subnetdivisionindex_set.all().delete()
        self.rule.delete()
        device_changelist = reverse(f"admin:{self.config_label}_device_changelist")
        response = self.client.get(
            device_changelist,
            {"subnet_division_rule": "8bbc4b0e-0a3a-4f5e-9d9f-1a2b3c4d5e6f"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["cl"].result_count, 0)

    def test_filter_does_not_return_devices_for_unavailable_rules(self):
        device_changelist = reverse(f"admin:{self.config_label}_device_changelist")
        other_org = self._create_org(name="other-org", slug="other-org")
        other_master_subnet = self._get_master_subnet(
            subnet="172.20.0.0/16", organization=other_org
        )
        other_config = self._create_config(
            device=self._create_device(
                name="other-org-device",
                mac_address="00:11:22:33:44:88",
                organization=other_org,
            )
        )
        other_rule = self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            label="OtherOrgVPN",
            organization=other_org,
            master_subnet=other_master_subnet,
        )
        self._mock_subnet_division_rule(other_config, other_master_subnet, other_rule)
        administrator = self._create_administrator([self.config.device.organization])
        self.client.force_login(administrator)

        cases = (
            ("valid UUID without a rule", "8bbc4b0e-0a3a-4f5e-9d9f-1a2b3c4d5e6f"),
            ("rule from another organization", str(other_rule.pk)),
        )
        for description, rule_id in cases:
            with self.subTest(description=description):
                response = self.client.get(
                    device_changelist, {"subnet_division_rule": rule_id}
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["cl"].result_count, 0)
