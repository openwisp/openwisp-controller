import uuid
from ipaddress import ip_network
from unittest import TestCase
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from swapper import load_model

from openwisp_controller.config.tests.utils import (
    TestVpnX509Mixin,
    TestWireguardVpnMixin,
)
from openwisp_controller.subnet_division.rule_types.vpn import VpnSubnetDivisionRuleType
from openwisp_utils.tests import catch_signal

from .. import tasks
from ..signals import subnet_provisioned
from ..utils import get_subnet_division_config_context
from .helpers import SubnetDivisionTestMixin

Subnet = load_model("openwisp_ipam", "Subnet")
IpAddress = load_model("openwisp_ipam", "IpAddress")
SubnetDivisionRule = load_model("subnet_division", "SubnetDivisionRule")
SubnetDivisionIndex = load_model("subnet_division", "SubnetDivisionIndex")
Config = load_model("config", "Config")
VpnClient = load_model("config", "VpnClient")
Device = load_model("config", "Device")
OrganizationConfigSettings = load_model("config", "OrganizationConfigSettings")
Notification = load_model("openwisp_notifications", "Notification")


class BaseSubnetDivisionRule:
    config_label = "config"
    ipam_label = "openwisp_ipam"

    @property
    def ip_query(self):
        return IpAddress.objects.exclude(id=self.vpn_server.ip_id)

    def test_provisioned_subnets(self):
        rule = self._get_vpn_subdivision_rule()
        subnet_query = self.subnet_query.filter(organization_id=self.org.id).exclude(
            id=self.master_subnet.id
        )
        self.assertEqual(subnet_query.count(), 0)

        self.config.templates.add(self.template)

        self.assertEqual(
            subnet_query.count(),
            rule.number_of_subnets,
        )
        self.assertEqual(
            self.ip_query.count(), (rule.number_of_subnets * rule.number_of_ips)
        )

        # Verify context of config
        context = get_subnet_division_config_context(self.config)
        self.assertIn(f"{rule.label}_prefixlen", context)
        for subnet_id in range(1, rule.number_of_subnets + 1):
            self.assertIn(f"{rule.label}_subnet{subnet_id}", context)
            for ip_id in range(1, rule.number_of_ips + 1):
                self.assertIn(f"{rule.label}_subnet{subnet_id}_ip{ip_id}", context)

    def test_vpn_client_ip_resolved_before_checksum_cached(self):
        """
        Regression test: VpnSubnetDivisionRuleType.post_provision_handler
        used to call super().post_provision_handler() (which computes and
        caches the Config checksum) before assigning the provisioned IP
        address to the VpnClient. This left the "ip_address_<vpn_pk>"
        template variable unresolved in the cached checksum.
        """
        self._get_vpn_subdivision_rule()
        # "config={}" makes Template.clean() auto-generate the wireguard
        # client config via Vpn.auto_client(), which is what embeds the
        # "{{ip_address_<vpn_pk>}}" placeholder that must be resolved.
        wireguard_template = self._create_template(
            name="wireguard-auto-client",
            type="vpn",
            vpn=self.vpn_server,
            organization=self.org,
            auto_cert=True,
            config={},
        )
        self.config.templates.add(wireguard_template)
        vpnclient = self.config.vpnclient_set.get(vpn=self.vpn_server)
        self.assertNotEqual(vpnclient.ip, None)
        ip_address_key = f"ip_address_{self.vpn_server.pk.hex}"
        context = self.config.get_context()
        self.assertEqual(context[ip_address_key], vpnclient.ip.ip_address)
        refreshed_config = Config.objects.get(pk=self.config.pk)
        self.assertEqual(refreshed_config.checksum_db, refreshed_config.checksum)


class TestSubnetDivisionRule(
    SubnetDivisionTestMixin,
    BaseSubnetDivisionRule,
    TestWireguardVpnMixin,
    TransactionTestCase,
):
    def setUp(self):
        self.org = self._get_org()
        self.master_subnet = self._get_master_subnet()
        self.vpn_server = self._create_wireguard_vpn(
            subnet=self.master_subnet,
            organization=self.org,
        )
        self.template = self._create_template(
            name="vpn-test", type="vpn", vpn=self.vpn_server, organization=self.org
        )
        self.config = self._create_config(organization=self.org)

    def test_field_validations(self):
        default_options = {
            "label": "OW_1",
            "size": 28,
            "master_subnet": self.master_subnet,
            "number_of_ips": 2,
            "number_of_subnets": 2,
            "type": (
                "openwisp_controller.subnet_division.rule_types."
                "vpn.VpnSubnetDivisionRuleType"
            ),
            "organization": self.org,
        }

        with self.subTest("Test valid parameters"):
            options = default_options.copy()
            rule = SubnetDivisionRule(**options)
            rule.full_clean()
            self.assertEqual(str(rule), options["label"])

        with self.subTest("Test label"):
            options = default_options.copy()
            options["label"] = "OW_10.0.0.0/16"
            rule = SubnetDivisionRule(**options)
            with self.assertRaises(ValidationError) as error:
                rule.full_clean()
            self.assertDictEqual(
                error.exception.message_dict,
                {
                    "label": [
                        "Only alphanumeric characters and underscores are allowed."
                    ]
                },
            )

        with self.subTest("Test rule size exceeds size of master_subnet"):
            options = default_options.copy()
            options["size"] = 8
            rule = SubnetDivisionRule(**options)
            with self.assertRaises(ValidationError) as context_manager:
                rule.full_clean()
            expected_message_dict = {
                "size": ["Master subnet cannot accommodate subnets of size /8"]
            }
            self.assertDictEqual(
                context_manager.exception.message_dict, expected_message_dict
            )

        with self.subTest("Test rule does not provision any subnet"):
            options = default_options.copy()
            options["number_of_subnets"] = 0
            rule = SubnetDivisionRule(**options)
            with self.assertRaises(ValidationError) as context_manager:
                rule.full_clean()
            expected_message_dict = {
                "number_of_subnets": [
                    "Ensure this value is greater than or equal to 1."
                ]
            }
            self.assertDictEqual(
                context_manager.exception.message_dict, expected_message_dict
            )

        with self.subTest("Test rule does not provision any IP"):
            options = default_options.copy()
            options["number_of_ips"] = 0
            rule = SubnetDivisionRule(**options)
            with self.assertRaises(ValidationError) as context_manager:
                rule.full_clean()
            expected_message_dict = {
                "number_of_ips": ["Ensure this value is greater than or equal to 1."]
            }
            self.assertDictEqual(
                context_manager.exception.message_dict, expected_message_dict
            )

        with self.subTest("Test rule size is illegal"):
            options = default_options.copy()
            options["size"] = 33
            rule = SubnetDivisionRule(**options)
            with self.assertRaises(ValidationError) as context_manager:
                rule.full_clean()
            expected_message_dict = {
                "size": ["Master subnet cannot accommodate subnets of size /33"]
            }
            self.assertDictEqual(
                context_manager.exception.message_dict, expected_message_dict
            )

        with self.subTest("Test master_subnet cannot accommodate number_of_subnets"):
            options = default_options.copy()
            options["number_of_subnets"] = 99999999
            rule = SubnetDivisionRule(**options)
            with self.assertRaises(ValidationError) as context_manager:
                rule.full_clean()
            expected_message_dict = {
                "number_of_subnets": [
                    "The master subnet is too small to accommodate "
                    'the requested "number of subnets" plus the '
                    "reserved subnet, please increase the size of "
                    "the master subnet or decrease the "
                    '"size of subnets" field.'
                ]
            }
            self.assertDictEqual(
                context_manager.exception.message_dict, expected_message_dict
            )

        with self.subTest("Test generated subnets cannot accommodate number_of_ips"):
            options = default_options.copy()
            options["number_of_ips"] = 99999999
            rule = SubnetDivisionRule(**options)
            with self.assertRaises(ValidationError) as context_manager:
                rule.full_clean()
            expected_message_dict = {
                "number_of_ips": [
                    "Generated subnets of size /28 cannot accommodate 99999999 "
                    "IP Addresses."
                ]
            }
            self.assertDictEqual(
                context_manager.exception.message_dict, expected_message_dict
            )

        with self.subTest("Test updating existing subnet division rule"):
            rule = SubnetDivisionRule(**default_options.copy())
            rule.full_clean()
            rule.save()

            # Test changing size of provisioned subnets
            with self.assertRaises(ValidationError) as error:
                rule.size = 26
                rule.full_clean()
            self.assertDictEqual(
                error.exception.message_dict,
                {"size": ["Subnet size cannot be changed"]},
            )

            # Test decreasing number_of_ips
            with self.assertRaises(ValidationError) as error:
                rule.size = 28
                rule.number_of_ips = 1
                rule.full_clean()
            self.assertDictEqual(
                error.exception.message_dict,
                {"number_of_ips": ["Number of IPs cannot be decreased"]},
            )

            # Test changing number of subnets
            with self.assertRaises(ValidationError) as error:
                rule.number_of_ips = 2
                rule.number_of_subnets = 3
                rule.full_clean()
            self.assertDictEqual(
                error.exception.message_dict,
                {"number_of_subnets": ["Number of Subnets cannot be changed"]},
            )

        with self.subTest("Test multitenancy"):
            org1 = self._get_org()
            org2 = self._create_org(name="org2")
            master_subnet = self._create_subnet(
                subnet="192.168.0.0/16", organization=org1
            )
            with self.assertRaises(ValidationError) as error:
                rule = self._get_vpn_subdivision_rule(
                    organization=org2, master_subnet=master_subnet
                )
            self.assertDictEqual(
                error.exception.message_dict,
                {"organization": ["Organization should be same as the subnet"]},
            )

    def test_slash_32_rule_ipv4(self):
        rule = self._get_vpn_subdivision_rule(
            size=32, number_of_ips=1, number_of_subnets=1
        )
        self.config.templates.add(self.template)
        rule.subnetdivisionindex_set.count()
        index_queryset = rule.subnetdivisionindex_set.filter(
            config_id=self.config.id, subnet_id__isnull=False, ip_id__isnull=False
        )
        self.assertEqual(index_queryset.count(), 1)
        index = index_queryset.first()
        self.assertEqual(self.vpn_server.ip.ip_address, "10.0.0.1")
        self.assertEqual(str(index.subnet.subnet), "10.0.0.2/32")
        self.assertEqual(index.ip.ip_address, "10.0.0.2")
        self.assertFalse(
            Subnet.objects.filter(
                master_subnet_id=self.master_subnet.id,
                name__contains="Reserved Subnet",
            ).exists()
        )

    def test_slash_32_rule_ipv4_skips_parent_allocations(self):
        self.master_subnet.request_ip()
        self.master_subnet.request_ip()
        rule = self._get_vpn_subdivision_rule(
            size=32, number_of_ips=1, number_of_subnets=1
        )
        self.config.templates.add(self.template)
        index = rule.subnetdivisionindex_set.get(
            config_id=self.config.id, subnet_id__isnull=False, ip_id__isnull=False
        )
        self.assertEqual(self.vpn_server.ip.ip_address, "10.0.0.1")
        self.assertEqual(str(index.subnet.subnet), "10.0.0.4/32")
        self.assertEqual(index.ip.ip_address, "10.0.0.4")

    def test_slash_32_rule_ipv4_error(self):
        master_ipv4 = self._get_master_subnet(subnet="192.168.1.1/32")
        self.vpn_server.subnet = master_ipv4
        self.vpn_server.save()
        try:
            self._get_vpn_subdivision_rule(
                size=32, number_of_ips=1, number_of_subnets=1, master_subnet=master_ipv4
            )
        except ValidationError as e:
            self.assertIn("number_of_subnets", e.message_dict)
            self.assertIn(
                "The master subnet is too small to accommodate",
                e.message_dict["number_of_subnets"][0],
            )
        else:
            self.fail("Expected error not raised")

    def test_slash_128_rule_ipv6(self):
        master_ipv6 = self._get_master_subnet(subnet="fd12:3456:7890::/48")
        self.vpn_server.ip.delete()
        self.vpn_server.ip = None
        self.vpn_server.subnet = master_ipv6
        self.vpn_server.save()
        rule = self._get_vpn_subdivision_rule(
            size=128, number_of_ips=1, number_of_subnets=1, master_subnet=master_ipv6
        )
        self.config.templates.add(self.template)
        index_queryset = rule.subnetdivisionindex_set.filter(
            config_id=self.config.id, subnet_id__isnull=False, ip_id__isnull=False
        )
        self.assertEqual(index_queryset.count(), 1)
        index = index_queryset.first()
        self.assertEqual(self.vpn_server.ip.ip_address, "fd12:3456:7890::1")
        self.assertEqual(str(index.subnet.subnet), "fd12:3456:7890::2/128")
        self.assertEqual(index.ip.ip_address, "fd12:3456:7890::2")
        self.assertFalse(
            Subnet.objects.filter(
                master_subnet_id=master_ipv6.id,
                name__contains="Reserved Subnet",
            ).exists()
        )

    def test_slash_128_rule_ipv6_error(self):
        master_ipv6 = self._get_master_subnet(subnet="fd12:3456:7890::/128")
        self.vpn_server.subnet = master_ipv6
        self.vpn_server.save()
        try:
            self._get_vpn_subdivision_rule(
                size=128,
                number_of_ips=1,
                number_of_subnets=1,
                master_subnet=master_ipv6,
            )
        except ValidationError as e:
            self.assertIn("number_of_subnets", e.message_dict)
            self.assertIn(
                "The master subnet is too small to accommodate",
                e.message_dict["number_of_subnets"][0],
            )
        else:
            self.fail("Expected error not raised")

    def test_rule_label_updated(self):
        new_rule_label = "TSDR"
        rule = self._get_vpn_subdivision_rule(label="VPN_OW")
        self.config.templates.add(self.template)
        index_queryset = rule.subnetdivisionindex_set.filter(config_id=self.config.id)
        subnet_queryset = self.subnet_query.filter(
            id__in=index_queryset.filter(
                ip__isnull=True, subnet__isnull=False
            ).values_list("subnet_id", flat=True)
        )
        index_count = index_queryset.count()
        subnet_count = subnet_queryset.count()
        with patch.object(Config, "bulk_invalidate_get_cached_checksum") as mocked:
            rule.label = new_rule_label
            rule.save()
        # Regression test: renaming a rule's label rewrites the keywords of
        # its SubnetDivisionIndex entries, which feed Config.get_context();
        # the affected configs' checksums must be invalidated accordingly.
        mocked.assert_called_once_with({"id__in": [self.config.id]})
        rule.refresh_from_db()

        self.assertEqual(rule.label, new_rule_label)

        # Assert keywords of SubnetDivisionIndex are updated
        new_index_count = index_queryset.filter(
            keyword__startswith=new_rule_label,
        ).count()
        self.assertEqual(index_count, new_index_count)

        # Verify context of config
        context = get_subnet_division_config_context(config=self.config)
        self.assertIn(f"{rule.label}_prefixlen", context)
        for subnet_id in range(1, rule.number_of_subnets + 1):
            self.assertIn(f"{rule.label}_subnet{subnet_id}", context)
            for ip_id in range(1, rule.number_of_ips + 1):
                self.assertIn(f"{rule.label}_subnet{subnet_id}_ip{ip_id}", context)

        # Assert name and description of Subnet are updated
        new_subnet_count = subnet_queryset.filter(
            name__startswith=new_rule_label,
            description__contains=new_rule_label,
        ).count()
        self.assertEqual(subnet_count, new_subnet_count)

    def test_number_of_ips_updated(self):
        rule = self._get_vpn_subdivision_rule()
        self.config.templates.add(self.template)
        index_queryset = rule.subnetdivisionindex_set.filter(
            config_id=self.config.id, subnet_id__isnull=False, ip_id__isnull=False
        )

        # Check if nothing changes
        rule.save()
        rule.refresh_from_db()
        self.assertEqual(
            index_queryset.count(), rule.number_of_ips * rule.number_of_subnets
        )

        new_number_of_ips = rule.number_of_ips + 2
        with patch.object(Config, "bulk_invalidate_get_cached_checksum") as mocked:
            rule.number_of_ips = new_number_of_ips
            rule.save()
        # Regression test: provisioning extra IPs creates new
        # SubnetDivisionIndex entries, which feed Config.get_context();
        # the affected configs' checksums must be invalidated accordingly.
        mocked.assert_called_once_with({"id__in": {self.config.id}})
        rule.refresh_from_db()

        self.assertEqual(rule.number_of_ips, new_number_of_ips)
        self.assertEqual(
            index_queryset.count(), new_number_of_ips * rule.number_of_subnets
        )

    def test_rule_delete_blocked_when_in_use(self):
        rule = self._get_vpn_subdivision_rule()
        self.config.templates.add(self.template)
        subnet_query = self.subnet_query.exclude(id=self.master_subnet.id).filter(
            organization=rule.organization
        )
        ip_query = self.ip_query
        index_query = rule.subnetdivisionindex_set

        self.assertEqual(subnet_query.count(), rule.number_of_subnets)
        self.assertEqual(ip_query.count(), rule.number_of_subnets * rule.number_of_ips)
        self.assertEqual(
            index_query.count(),
            # Keywords for subnets + Keywords for IPs
            rule.number_of_subnets + (rule.number_of_subnets * rule.number_of_ips),
        )

        with self.assertRaises(ValidationError) as error:
            rule.delete()
        self.assertEqual(error.exception.code, "subnet_division_rule_in_use")
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=rule.pk).exists())

        # Deleting the dependent config removes the indexes; afterwards the
        # rule can be deleted and the provisioned subnets are cleaned up.
        self.config.delete()
        rule.delete()
        self.assertEqual(subnet_query.count(), 0)
        self.assertEqual(ip_query.count(), 0)
        self.assertEqual(SubnetDivisionIndex.objects.count(), 0)

    def test_rule_delete_blocked_via_queryset(self):
        rule = self._get_vpn_subdivision_rule()
        self.config.templates.add(self.template)
        with self.assertRaises(ValidationError) as error:
            SubnetDivisionRule.objects.filter(pk=rule.pk).delete()
        self.assertEqual(error.exception.code, "subnet_division_rule_in_use")
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=rule.pk).exists())

    def test_organization_delete_cascades_in_use_rule(self):
        """Deleting an organization is not blocked by the deletion guard.

        The dependent device configurations are removed by the same
        cascade, so the rule must not keep the organization alive.
        """
        rule = self._get_vpn_subdivision_rule()
        self.config.templates.add(self.template)
        self.assertTrue(
            SubnetDivisionIndex.objects.filter(rule=rule, config__isnull=False).exists()
        )

        self.org.delete()

        self.assertFalse(SubnetDivisionRule.objects.filter(pk=rule.pk).exists())

    def test_delete_rule_preserves_subnets_of_surviving_rules(self):
        """Cleanup must not delete subnets another rule still references.

        ``delete_provisioned_subnets()`` looks up indexes whose ``rule_id``
        was set to ``None`` by the cascade. A subnet referenced by both a
        deleted and a surviving rule must be kept.
        """
        deleted_rule = self._get_vpn_subdivision_rule(label="VPNdeleted")
        second_master_subnet = self._create_subnet(
            subnet="10.2.0.0/16", organization=self.org
        )
        surviving_rule = self._get_vpn_subdivision_rule(
            label="VPNsurviving", master_subnet=second_master_subnet
        )
        shared_subnet = self._create_subnet(
            subnet="10.0.5.0/24",
            organization=self.org,
            master_subnet=self.master_subnet,
        )
        SubnetDivisionIndex.objects.create(
            rule=deleted_rule, keyword="shared_deleted", subnet=shared_subnet
        )
        SubnetDivisionIndex.objects.create(
            rule=surviving_rule, keyword="shared_surviving", subnet=shared_subnet
        )

        deleted_rule.delete()

        self.assertTrue(
            Subnet.objects.filter(pk=shared_subnet.pk).exists(),
            "subnet still referenced by a surviving rule must not be deleted",
        )
        self.assertTrue(
            SubnetDivisionIndex.objects.filter(
                rule=surviving_rule, subnet=shared_subnet
            ).exists()
        )

    def test_cleanup_batches_descendant_protection_queries(self):
        candidate = self._create_subnet(subnet="10.5.0.0/16", organization=self.org)
        children = [
            self._create_subnet(
                subnet=f"10.5.{number}.0/24",
                organization=self.org,
                master_subnet=candidate,
            )
            for number in range(101)
        ]
        rule = self._get_vpn_subdivision_rule(label="VPNsurviving")
        SubnetDivisionIndex.objects.create(subnet=candidate, keyword="orphan")
        SubnetDivisionIndex.objects.create(
            rule=rule, subnet=children[0], keyword="surviving"
        )
        with CaptureQueriesContext(connection) as queries:
            rule.delete_provisioned_subnets()
        self.assertLessEqual(len(queries), 11)
        self.assertTrue(Subnet.objects.filter(pk=candidate.pk).exists())
        self.assertEqual(Subnet.objects.filter(master_subnet=candidate).count(), 101)

    def test_cleanup_pages_through_wide_subtrees(self):
        candidate = self._create_subnet(subnet="10.6.0.0/16", organization=self.org)
        for number in range(101):
            self._create_subnet(
                subnet=f"10.6.{number}.0/24",
                organization=self.org,
                master_subnet=candidate,
            )
        # Only a grandchild under the last child (second batch of children)
        # is protected: the walk must page past the first 100 children.
        last_child = (
            Subnet.objects.filter(master_subnet=candidate).order_by("pk").last()
        )
        grandchild = self._create_subnet(
            subnet=str(next(ip_network(str(last_child.subnet)).subnets(new_prefix=25))),
            organization=self.org,
            master_subnet=last_child,
        )
        rule = self._get_vpn_subdivision_rule(label="VPNsurviving")
        SubnetDivisionIndex.objects.create(subnet=candidate, keyword="orphan")
        SubnetDivisionIndex.objects.create(
            rule=rule, subnet=grandchild, keyword="surviving"
        )
        rule.delete_provisioned_subnets()
        self.assertTrue(Subnet.objects.filter(pk=candidate.pk).exists())

    def test_cleanup_multiple_candidate_batches(self):
        subnets = [
            self._create_subnet(
                subnet=f"10.0.{number}.0/24",
                organization=self.org,
                master_subnet=self.master_subnet,
            )
            for number in range(101)
        ]
        SubnetDivisionIndex.objects.bulk_create(
            [
                SubnetDivisionIndex(subnet=subnet, keyword=f"orphan_{number}")
                for number, subnet in enumerate(subnets)
            ]
        )
        SubnetDivisionRule().delete_provisioned_subnets()
        self.assertFalse(
            Subnet.objects.filter(pk__in=[subnet.pk for subnet in subnets]).exists()
        )

    def test_cleanup_not_blocked_by_ip_only_index_of_other_rule(self):
        """An IP-only index of another rule must not block the cleanup.

        ``SubnetDivisionIndex.subnet`` is nullable, and SQL ``NOT IN``
        yields no rows when the subquery contains a NULL, which would
        leave the provisioned subnets of the deleted rule behind.
        """
        deleted_rule = self._get_vpn_subdivision_rule(label="VPNcleanup")
        second_master_subnet = self._create_subnet(
            subnet="10.3.0.0/16", organization=self.org
        )
        other_rule = self._get_vpn_subdivision_rule(
            label="VPNiponly", master_subnet=second_master_subnet
        )
        provisioned_subnet = self._create_subnet(
            subnet="10.0.6.0/24",
            organization=self.org,
            master_subnet=self.master_subnet,
        )
        SubnetDivisionIndex.objects.create(
            rule=deleted_rule, keyword="to_cleanup", subnet=provisioned_subnet
        )
        # an index of a surviving rule which has no subnet (IP-only)
        SubnetDivisionIndex.objects.create(
            rule=other_rule, keyword="ip_only", subnet=None
        )

        deleted_rule.delete()

        self.assertFalse(
            Subnet.objects.filter(pk=provisioned_subnet.pk).exists(),
            "provisioned subnet should have been cleaned up",
        )

    def test_cleanup_preserves_master_subnet_of_surviving_rule(self):
        deleted_rule = self._get_vpn_subdivision_rule(label="VPNcleanup")
        provisioned_subnet = self._create_subnet(
            subnet="10.0.6.0/24",
            organization=self.org,
            master_subnet=self.master_subnet,
        )
        SubnetDivisionIndex.objects.create(
            rule=deleted_rule, keyword="to_cleanup", subnet=provisioned_subnet
        )
        surviving_rule = self._get_vpn_subdivision_rule(
            label="VPNsurviving", master_subnet=provisioned_subnet
        )

        deleted_rule.delete()

        self.assertTrue(Subnet.objects.filter(pk=provisioned_subnet.pk).exists())
        self.assertTrue(
            SubnetDivisionRule.objects.filter(pk=surviving_rule.pk).exists()
        )

    def test_cleanup_preserves_ancestor_of_surviving_rule_subnets(self):
        deleted_rule = self._get_vpn_subdivision_rule(label="VPNcleanup")
        candidate_parent = self._create_subnet(
            subnet="10.0.6.0/24",
            organization=self.org,
            master_subnet=self.master_subnet,
        )
        surviving_master = self._create_subnet(
            subnet="10.0.6.0/25",
            organization=self.org,
            master_subnet=candidate_parent,
        )
        surviving_subnet = self._create_subnet(
            subnet="10.0.6.0/26",
            organization=self.org,
            master_subnet=surviving_master,
        )
        SubnetDivisionIndex.objects.create(
            rule=deleted_rule, keyword="to_cleanup", subnet=candidate_parent
        )
        surviving_rule = self._get_vpn_subdivision_rule(
            label="VPNsurviving", master_subnet=surviving_master
        )
        surviving_ip = IpAddress.objects.create(
            subnet=surviving_subnet, ip_address="10.0.6.1"
        )
        surviving_index = SubnetDivisionIndex.objects.create(
            rule=surviving_rule,
            config=self.config,
            keyword="surviving",
            subnet=surviving_subnet,
        )

        deleted_rule.delete()

        self.assertTrue(Subnet.objects.filter(pk=candidate_parent.pk).exists())
        self.assertTrue(Subnet.objects.filter(pk=surviving_master.pk).exists())
        self.assertTrue(Subnet.objects.filter(pk=surviving_subnet.pk).exists())
        self.assertTrue(
            SubnetDivisionRule.objects.filter(pk=surviving_rule.pk).exists()
        )
        self.assertTrue(
            SubnetDivisionIndex.objects.filter(pk=surviving_index.pk).exists()
        )
        self.assertTrue(IpAddress.objects.filter(pk=surviving_ip.pk).exists())

    def test_cleanup_preserves_subnet_of_surviving_ip_only_index(self):
        deleted_rule = self._get_vpn_subdivision_rule(label="VPNcleanup")
        surviving_rule = self._get_vpn_subdivision_rule(label="VPNsurviving")
        provisioned_subnet = self._create_subnet(
            subnet="10.0.6.0/24",
            organization=self.org,
            master_subnet=self.master_subnet,
        )
        ip = IpAddress.objects.create(subnet=provisioned_subnet, ip_address="10.0.6.1")
        SubnetDivisionIndex.objects.create(
            rule=deleted_rule, keyword="to_cleanup", subnet=provisioned_subnet
        )
        surviving_index = SubnetDivisionIndex.objects.create(
            rule=surviving_rule, keyword="ip_only", ip=ip
        )

        deleted_rule.delete()

        self.assertTrue(Subnet.objects.filter(pk=provisioned_subnet.pk).exists())
        self.assertTrue(IpAddress.objects.filter(pk=ip.pk).exists())
        self.assertTrue(
            SubnetDivisionIndex.objects.filter(pk=surviving_index.pk).exists()
        )

    def test_master_subnet_delete_blocked_when_rule_in_use(self):
        """A master subnet cascade must not bypass the deletion guard.

        ``SubnetDivisionRule.master_subnet`` cascades, but the device
        configurations survive that deletion, so the rule is still in use.
        """
        rule = self._get_vpn_subdivision_rule()
        self.config.templates.add(self.template)

        with self.assertRaises(ValidationError) as error:
            self.master_subnet.delete()
        self.assertEqual(error.exception.code, "subnet_division_rule_in_use")
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=rule.pk).exists())
        self.assertTrue(Subnet.objects.filter(pk=self.master_subnet.pk).exists())

    def test_unused_rule_with_orphan_indexes_can_be_deleted(self):
        rule = self._get_vpn_subdivision_rule()
        child_subnet = self._create_subnet(
            subnet="10.0.1.0/24",
            organization=self.org,
            master_subnet=self.master_subnet,
        )
        SubnetDivisionIndex.objects.create(
            rule=rule,
            keyword="orphan_subnet",
            subnet=child_subnet,
        )
        rule.delete()
        self.assertFalse(SubnetDivisionRule.objects.filter(pk=rule.pk).exists())
        self.assertTrue(Subnet.objects.filter(pk=self.master_subnet.pk).exists())
        self.assertFalse(Subnet.objects.filter(pk=child_subnet.pk).exists())

    def test_unused_rule_deleted_while_other_rule_in_use(self):
        """A rule with only config-less indexes is deletable.

        Deleting it must not affect a different rule which is still used
        by device configurations.
        """
        in_use_rule = self._get_vpn_subdivision_rule()
        self.config.templates.add(self.template)
        self.assertTrue(
            SubnetDivisionIndex.objects.filter(
                rule=in_use_rule, config__isnull=False
            ).exists()
        )

        # Created in a separate organization with its own master subnet so
        # that it is not provisioned for the existing configuration.
        other_org = self._create_org(name="unused-rule-org", slug="unused-rule-org")
        other_master_subnet = self._create_subnet(
            subnet="10.1.0.0/16", organization=other_org
        )
        unused_rule = self._get_vpn_subdivision_rule(
            number_of_ips=1,
            number_of_subnets=1,
            label="VPN2",
            organization=other_org,
            master_subnet=other_master_subnet,
        )
        child_subnet = self._create_subnet(
            subnet="10.1.1.0/24",
            organization=other_org,
            master_subnet=other_master_subnet,
        )
        SubnetDivisionIndex.objects.create(
            rule=unused_rule,
            keyword="unused_subnet",
            subnet=child_subnet,
        )
        self.assertFalse(
            SubnetDivisionIndex.objects.filter(
                rule=unused_rule, config__isnull=False
            ).exists()
        )

        unused_rule.delete()

        self.assertFalse(SubnetDivisionRule.objects.filter(pk=unused_rule.pk).exists())
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=in_use_rule.pk).exists())
        self.assertFalse(Subnet.objects.filter(pk=child_subnet.pk).exists())
        self.assertTrue(
            SubnetDivisionIndex.objects.filter(
                rule=in_use_rule, config__isnull=False
            ).exists()
        )

    def test_vpnclient_deleted(self):
        rule = self._get_vpn_subdivision_rule()
        self.config.templates.add(self.template)
        subnet_query = self.subnet_query.filter(organization_id=self.org.id).exclude(
            id=self.master_subnet.id
        )

        self.config.templates.add(self.template)

        self.assertEqual(
            subnet_query.count(),
            rule.number_of_subnets,
        )
        # 1 IP is automatically assigned to VPN server and client each,
        # hence add two in below assertion
        self.assertEqual(
            self.ip_query.count(), (rule.number_of_subnets * rule.number_of_ips)
        )

        self.config.templates.remove(self.template)
        self.assertEqual(
            subnet_query.count(),
            0,
        )
        self.assertEqual(self.ip_query.count(), 0)

    def test_multiple_vpnclient_delete(self):
        """
        When a VpnClient object is deleted, it should only delete
        the related provisioned subnets.
        """
        rule = self._get_vpn_subdivision_rule()
        self.config.templates.add(self.template)
        subnet_query = self.subnet_query.filter(organization_id=self.org.id).exclude(
            id=self.master_subnet.id
        )
        self.config.templates.add(self.template)
        self.assertEqual(
            subnet_query.count(),
            rule.number_of_subnets,
        )
        self.assertEqual(
            self.ip_query.count(), (rule.number_of_subnets * rule.number_of_ips)
        )

        # Create another VPN and VPN template and add this
        # template to the Config object
        vpn2_subnet = self._create_subnet(subnet="172.18.0.0/24")
        subnet_query = subnet_query.exclude(id=vpn2_subnet.id)
        vpn_server2 = self._create_wireguard_vpn(
            name="wg1",
            subnet=vpn2_subnet,
            organization=self.org,
        )
        ip_query = self.ip_query.exclude(id=vpn_server2.ip_id)
        vpn2_template = self._create_template(
            name="vpn2-test", type="vpn", vpn=vpn_server2, organization=self.org
        )
        self.config.templates.add(vpn2_template)

        # Number of subnets should remain same
        self.assertEqual(
            subnet_query.count(),
            rule.number_of_subnets,
        )
        # Number of IPs should increase by one:
        # 1 IP for the VpnClient (auto_ip)
        self.assertEqual(
            ip_query.count(), (rule.number_of_subnets * rule.number_of_ips) + 1
        )

        # Remove the template for the second VPN.
        # Number of subnets would return to the original numbers
        # Number of IPs would stay increased by 1
        self.config.templates.remove(vpn2_template)
        self.assertEqual(
            subnet_query.count(),
            rule.number_of_subnets,
        )
        self.assertEqual(
            ip_query.count(), (rule.number_of_subnets * rule.number_of_ips)
        )

    @patch("openwisp_controller.subnet_division.rule_types.base.logger.warning")
    def test_subnets_exhausted(self, mocked_logger, *args):
        subnet = self._get_master_subnet(
            "10.0.0.0/29", master_subnet=self.master_subnet
        )
        # The master subnet can accommodate
        # this rule only once:
        # A /29 has 4 /31 slots available.
        # Exclude the reserved subnet and the parent's broadcast address = 2.
        # Each run will eat 2 slots.
        # Hence we expect this to run fine the
        # first time but fail the second time.
        self._get_vpn_subdivision_rule(
            master_subnet=subnet,
            size=31,
            number_of_ips=2,
            number_of_subnets=2,
        )
        # A user is required to verify notification is created
        self._get_admin()
        self.vpn_server.subnet = subnet
        self.vpn_server.save()
        self.config.templates.add(self.template)

        config2 = self._create_config(
            device=self._create_device(mac_address="00:11:22:33:44:66")
        )
        config2.templates.add(self.template)
        mocked_logger.assert_called_with(
            f"Cannot create more subnets of {subnet}",
        )
        self.assertFalse(config2.subnetdivisionindex_set.exists())
        self.assertFalse(Subnet.objects.filter(subnet="10.0.0.6/31").exists())
        notification = Notification.objects.first()
        self.assertEqual(notification.level, "error")
        self.assertEqual(notification.type, "generic_message")
        self.assertEqual(notification.target, config2.device)
        self.assertEqual(notification.action_object, subnet)
        self.assertEqual(
            notification.message,
            (
                "<p>Failed to provision subnets for "
                '<a href="https://example.com{device_path}">'
                "{device_name}</a></p>"
            ).format(
                device_path=reverse(
                    f"admin:{self.config_label}_device_change", args=[config2.device_id]
                ),
                device_name=config2.device.name,
            ),
        )
        self.assertEqual(
            notification.rendered_description,
            (
                '<p>The <a href="https://example.com{subnet_path}">'
                "{subnet_name}</a> subnet has run out of space.</p>"
            ).format(
                subnet_path=reverse(
                    f"admin:{self.ipam_label}_subnet_change", args=[subnet.id]
                ),
                subnet_name=subnet,
            ),
        )

    def test_vpn_subnet_none(self):
        self.vpn_server.subnet = None
        self.vpn_server.save()

        rule = self._get_vpn_subdivision_rule()

        self.assertEqual(rule.subnetdivisionindex_set.count(), 0)
        self.assertEqual(self.subnet_query.exclude(id=self.master_subnet.id).count(), 0)
        self.assertEqual(self.ip_query.count(), 0)

    def test_vpn_subnet_no_rule(self):
        # Tests the scenario where a SubDivisionRule does not exist
        # for subnet of the VPN Server.
        self.config.templates.add(self.template)

    def test_subnet_already_provisioned(self):
        rule = self._get_vpn_subdivision_rule()
        index_count = (
            rule.number_of_subnets + rule.number_of_subnets * rule.number_of_ips
        )
        self.config.templates.add(self.template)
        self.assertEqual(
            self.config.subnetdivisionindex_set.count(),
            index_count,
        )
        vpn_client = VpnClient.objects.first()
        vpn_client.save()
        self.assertEqual(
            self.config.subnetdivisionindex_set.count(),
            index_count,
        )

    def test_shareable_vpn_vpnclient_subnet(self):
        self.vpn_server.organization = None
        self.vpn_server.save()

        self.template.organization = None
        self.template.save()

        self.master_subnet.organization = None
        self.master_subnet.save()

        rule = self._get_vpn_subdivision_rule()
        self.config.templates.add(self.template)

        # Following query asserts that subnet created belongs to the
        # organization of the related config.device
        subnet_query = self.subnet_query.filter(
            organization_id=self.org.id, master_subnet_id=self.master_subnet.id
        ).exclude(id=self.master_subnet.id)

        self.assertEqual(subnet_query.count(), rule.number_of_subnets)

    def test_sharable_vpn_vpnclient_subnet_multiple_rules(self):
        self.master_subnet.organization = None
        self.master_subnet.save()

        vpn_server = self._create_wireguard_vpn(
            name="vpn-server", subnet=self.master_subnet
        )

        template = self._create_template(name="vpn-client", type="vpn", vpn=vpn_server)

        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")

        rule1 = self._get_vpn_subdivision_rule(organization=org1)
        rule2 = self._get_vpn_subdivision_rule(organization=org2)

        config1 = self._create_config(organization=org1)
        config2 = self._create_config(organization=org2)

        config1.templates.add(template)
        config2.templates.add(template)

        self.assertEqual(
            self.subnet_query.exclude(id=self.master_subnet.id).count(),
            rule1.number_of_subnets + rule2.number_of_subnets,
        )
        config1_subnets = config1.subnetdivisionindex_set.filter(
            ip__isnull=True, subnet__isnull=False
        ).values_list("subnet__subnet", flat=True)
        config2_subnets = config2.subnetdivisionindex_set.filter(
            ip__isnull=True, subnet__isnull=False
        ).values_list("subnet__subnet", flat=True)
        self.assertNotIn(config1_subnets.first(), config2_subnets)
        self.assertNotIn(config1_subnets.last(), config2_subnets)

    def test_device_deleted(self):
        rule = self._get_vpn_subdivision_rule()
        subnet_query = self.subnet_query.filter(organization_id=self.org.id).exclude(
            id=self.master_subnet.id
        )
        self.config.templates.add(self.template)
        self.assertEqual(
            subnet_query.count(),
            rule.number_of_subnets,
        )

        self.config.device.delete(check_deactivated=False)
        self.assertEqual(
            subnet_query.count(),
            0,
        )

    def test_subnet_whitespace_is_reused(self):
        rule = self._get_vpn_subdivision_rule(number_of_subnets=1)
        self.config.templates.add(self.template)
        config2 = self._create_config(
            device=self._create_device(name="device-2", mac_address="00:11:22:33:44:66")
        )
        config2.templates.add(self.template)
        subnet = config2.subnetdivisionindex_set.get(rule=rule, ip__isnull=True).subnet
        self.assertEqual(str(subnet.subnet), "10.0.0.32/28")
        self.config.device.delete(check_deactivated=False)
        config3 = self._create_config(
            device=self._create_device(name="device-3", mac_address="00:11:22:33:44:77")
        )
        config3.templates.add(self.template)
        subnet = config3.subnetdivisionindex_set.get(rule=rule, ip__isnull=True).subnet
        self.assertEqual(str(subnet.subnet), "10.0.0.16/28")

    def test_reserved_subnet(self):
        # An IP is already provisioned
        ip = self.master_subnet.request_ip()

        rule = self._get_vpn_subdivision_rule()
        subnet_query = Subnet.objects.exclude(id=self.master_subnet.id)
        self.config.templates.add(self.template)

        # Check reserved subnet is created
        self.assertEqual(
            subnet_query.filter(
                name__contains="Reserved Subnet", subnet=f"10.0.0.0/{rule.size}"
            ).count(),
            1,
        )
        # Check 10.0.0.1 is not provisioned again
        self.assertEqual(SubnetDivisionIndex.objects.filter(ip_id=ip.id).count(), 0)

    def test_device_subnet_division_rule(self):
        self.config.delete()
        rule = self._get_device_subdivision_rule()
        OrganizationConfigSettings.objects.create(
            organization=self.org, shared_secret="shared_secret"
        )
        subnet_query = self.subnet_query.filter(organization_id=self.org.id).exclude(
            id=self.master_subnet.id
        )
        self.assertEqual(subnet_query.count(), 0)

        # Register device
        options = {
            "hardware_id": "1234",
            "secret": "shared_secret",
            "name": "FF:FF:FF:FF:FF:FF",
            "mac_address": "FF:FF:FF:FF:FF:FF",
            "backend": "netjsonconfig.OpenWrt",
        }
        response = self.client.post(reverse("controller:device_register"), options)
        self.assertEqual(response.status_code, 201)

        # Verify generated subnets and IP addresses match expectations
        self.assertEqual(
            subnet_query.count(),
            rule.number_of_subnets,
        )
        self.assertEqual(
            self.ip_query.count(), (rule.number_of_subnets * rule.number_of_ips)
        )
        subnets = subnet_query.order_by("created")
        subnet1 = subnets[0]
        subnet2 = subnets[1]
        self.assertEqual(str(subnet1.subnet), "10.0.0.16/28")
        self.assertEqual(str(subnet2.subnet), "10.0.0.32/28")
        self.assertEqual(subnet1.ipaddress_set.count(), 2)
        self.assertEqual(subnet2.ipaddress_set.count(), 2)
        subnet1_ips = list(subnet1.ipaddress_set.order_by("created").all())
        with self.subTest("Check IP addresses of subnet1"):
            self.assertEqual(str(subnet1_ips[0].ip_address), "10.0.0.17")
            self.assertEqual(str(subnet1_ips[1].ip_address), "10.0.0.18")
        subnet2_ips = list(subnet2.ipaddress_set.order_by("created").all())
        with self.subTest("Check IP addresses of subnet2"):
            self.assertEqual(str(subnet2_ips[0].ip_address), "10.0.0.33")
            self.assertEqual(str(subnet2_ips[1].ip_address), "10.0.0.34")

        # Verify context of config
        device = Device.objects.get(mac_address="FF:FF:FF:FF:FF:FF")
        context = get_subnet_division_config_context(device.config)
        self.assertIn(f"{rule.label}_prefixlen", context)
        for subnet_id in range(1, rule.number_of_subnets + 1):
            self.assertIn(f"{rule.label}_subnet{subnet_id}", context)
            for ip_id in range(1, rule.number_of_ips + 1):
                self.assertIn(f"{rule.label}_subnet{subnet_id}_ip{ip_id}", context)

        # Verify working of delete handler
        device.delete(check_deactivated=False)
        self.assertEqual(
            subnet_query.count(),
            0,
        )
        self.assertEqual(self.ip_query.count(), 0)

    def test_device_rule_use_entire_subnet(self):
        self.config.delete()
        rule = self._get_device_subdivision_rule(size=31, number_of_ips=2)
        OrganizationConfigSettings.objects.create(
            organization=self.org, shared_secret="shared_secret"
        )
        subnet_query = self.subnet_query.filter(organization_id=self.org.id).exclude(
            id=self.master_subnet.id
        )
        self.assertEqual(subnet_query.count(), 0)

        # Register device
        options = {
            "hardware_id": "1234",
            "secret": "shared_secret",
            "name": "FF:FF:FF:FF:FF:FF",
            "mac_address": "FF:FF:FF:FF:FF:FF",
            "backend": "netjsonconfig.OpenWrt",
        }
        response = self.client.post(reverse("controller:device_register"), options)
        self.assertEqual(response.status_code, 201)

        # Verify generated subnets and IP addresses match expectations
        self.assertEqual(
            subnet_query.count(),
            rule.number_of_subnets,
        )
        self.assertEqual(
            self.ip_query.count(), (rule.number_of_subnets * rule.number_of_ips)
        )
        subnets = subnet_query.order_by("created")
        subnet1 = subnets[0]
        subnet2 = subnets[1]
        self.assertEqual(str(subnet1.subnet), "10.0.0.2/31")
        self.assertEqual(str(subnet2.subnet), "10.0.0.4/31")
        self.assertEqual(subnet1.ipaddress_set.count(), 2)
        self.assertEqual(subnet2.ipaddress_set.count(), 2)

        number = 2
        for subnet in [subnet1, subnet2]:
            for ip in subnet.ipaddress_set.order_by("created").all():
                expected_ip = f"10.0.0.{number}"
                with self.subTest(f"Expect IP address: {expected_ip}"):
                    self.assertEqual(str(ip.ip_address), expected_ip)
                number += 1

        # Verify context of config
        device = Device.objects.get(mac_address="FF:FF:FF:FF:FF:FF")
        context = get_subnet_division_config_context(device.config)
        self.assertIn(f"{rule.label}_prefixlen", context)
        for subnet_id in range(1, rule.number_of_subnets + 1):
            self.assertIn(f"{rule.label}_subnet{subnet_id}", context)
            for ip_id in range(1, rule.number_of_ips + 1):
                self.assertIn(f"{rule.label}_subnet{subnet_id}_ip{ip_id}", context)

        # Verify working of delete handler
        device.delete(check_deactivated=False)
        self.assertEqual(
            subnet_query.count(),
            0,
        )
        self.assertEqual(self.ip_query.count(), 0)

    def test_device_subnet_division_rule_existing_devices(self):
        subnet_query = self.subnet_query.filter(organization_id=self.org.id).exclude(
            id=self.master_subnet.id
        )
        self.assertEqual(subnet_query.count(), 0)
        rule = self._get_device_subdivision_rule()
        self.assertEqual(
            subnet_query.count(),
            rule.number_of_subnets,
        )
        self.assertEqual(
            self.ip_query.count(), (rule.number_of_subnets * rule.number_of_ips)
        )

    def test_device_subnet_division_rule_existing_devices_includes_deactivated(self):
        subnet_query = self.subnet_query.filter(organization_id=self.org.id).exclude(
            id=self.master_subnet.id
        )
        self.config.device.deactivate()
        self.assertEqual(subnet_query.count(), 0)
        rule = self._get_device_subdivision_rule()
        self.config.refresh_from_db()
        self.assertTrue(self.config.device.is_deactivated())
        # Subnets are provisioned even for deactivated devices so re-activation
        # does not require extra provisioning logic.
        self.assertEqual(subnet_query.count(), rule.number_of_subnets)
        self.assertEqual(
            self.ip_query.count(), rule.number_of_subnets * rule.number_of_ips
        )
        self.assertGreater(self.config.subnetdivisionindex_set.count(), 0)

    def test_device_subnet_division_rule_provisions_deactivated_on_config_creation(
        self,
    ):
        # A rule already exists; subnets must be provisioned even when the config
        # is created for a device that is already deactivated.
        self._get_device_subdivision_rule()
        device = self._create_device(
            organization=self.org,
            name="deactivated-device",
            mac_address="00:11:22:33:44:66",
        )
        device.deactivate()
        config = self._create_config(device=device)
        self.assertTrue(config.device.is_deactivated())
        self.assertGreater(config.subnetdivisionindex_set.count(), 0)

    def test_vpn_subnet_division_rule_existing_devices(self):
        subnet_query = self.subnet_query.filter(organization_id=self.org.id).exclude(
            id=self.master_subnet.id
        )
        self.config.templates.add(self.template)
        self.assertEqual(subnet_query.count(), 0)
        rule = self._get_vpn_subdivision_rule()
        self.assertEqual(
            subnet_query.count(),
            rule.number_of_subnets,
        )
        self.assertEqual(
            self.ip_query.count(), (rule.number_of_subnets * rule.number_of_ips)
        )

    def test_vpn_subnet_division_rule_existing_devices_different_orgs(self):
        self.master_subnet.organization = None
        self.master_subnet.save()
        vpn_server = self._create_wireguard_vpn(
            name="vpn-server", subnet=self.master_subnet
        )
        template = self._create_template(name="vpn-client", type="vpn", vpn=vpn_server)
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        config1 = self._create_config(organization=org1)
        config2 = self._create_config(organization=org2)

        config1.templates.add(template)
        config2.templates.add(template)

        rule1 = self._get_vpn_subdivision_rule(organization=org1)
        rule2 = self._get_vpn_subdivision_rule(organization=org2)

        self.assertEqual(
            self.subnet_query.exclude(id=self.master_subnet.id).count(),
            rule1.number_of_subnets + rule2.number_of_subnets,
        )
        config1_subnets = config1.subnetdivisionindex_set.filter(
            ip__isnull=True, subnet__isnull=False
        ).values_list("subnet__subnet", flat=True)
        config2_subnets = config2.subnetdivisionindex_set.filter(
            ip__isnull=True, subnet__isnull=False
        ).values_list("subnet__subnet", flat=True)
        self.assertNotIn(config1_subnets.first(), config2_subnets)
        self.assertNotIn(config1_subnets.last(), config2_subnets)

    def test_backend_class_property(self):
        rule = self._get_vpn_subdivision_rule()
        self.assertEqual(rule.rule_class, VpnSubnetDivisionRuleType)

    def test_subnet_ips_provisioned_signal(self):
        rule = self._get_vpn_subdivision_rule()
        with catch_signal(subnet_provisioned) as handler:
            self.config.templates.add(self.template)
            handler.assert_called_once()
        subnet_query = self.subnet_query.filter(organization_id=self.org.id).exclude(
            id=self.master_subnet.id
        )
        self.assertEqual(
            subnet_query.count(),
            rule.number_of_subnets,
        )

    def test_vpn_rule_assigns_vpnclient_ip(self):
        rule = self._get_vpn_subdivision_rule()
        subnet_query = self.subnet_query.filter(organization_id=self.org.id).exclude(
            id=self.master_subnet.id
        )
        self.config.templates.add(self.template)
        expected_assigned_ip = self.config.subnetdivisionindex_set.get(
            keyword=f"{rule.label}_subnet1_ip1"
        ).ip
        vpn_client = self.config.vpnclient_set.first()
        self.assertEqual(vpn_client.ip, expected_assigned_ip)
        self.assertEqual(
            subnet_query.count(),
            rule.number_of_subnets,
        )

    def test_subnet_division_index_validation(self):
        rule = self._get_vpn_subdivision_rule()
        index = SubnetDivisionIndex(rule=rule, keyword="test")
        subnet = Subnet.objects.create(subnet="10.0.0.0/16")
        ip = IpAddress.objects.create(subnet=subnet, ip_address="10.0.0.1")

        with self.subTest("ip, subnet and config are missing"):
            index.full_clean()

        with self.subTest("subnet and config are missing"):
            index.ip = ip
            index.full_clean()

        with self.subTest("config is missing"):
            index.subnet = subnet
            index.full_clean()

        with self.subTest("All related fields are present"):
            index.config = self.config
            index.full_clean()

    def test_single_subnet_multiple_vpn_rule(self):
        rule1 = self._get_vpn_subdivision_rule()
        rule2 = self._get_vpn_subdivision_rule(label="VPN")
        self.config.templates.add(self.template)
        self.assertEqual(
            self.subnet_query.exclude(id=self.master_subnet.id).count(),
            rule1.number_of_subnets + rule2.number_of_subnets,
        )
        # Deleting a rule that is still in use is blocked.
        with self.assertRaises(ValidationError) as error:
            rule2.delete()
        self.assertEqual(error.exception.code, "subnet_division_rule_in_use")
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=rule2.pk).exists())
        self.assertEqual(
            self.subnet_query.exclude(id=self.master_subnet.id).count(),
            rule1.number_of_subnets + rule2.number_of_subnets,
        )

    def test_single_subnet_multiple_device_rule(self):
        rule1 = self._get_device_subdivision_rule(label="LAN1")
        rule2 = self._get_device_subdivision_rule(label="LAN2")
        self.assertEqual(
            self.subnet_query.exclude(id=self.master_subnet.id).count(),
            rule1.number_of_subnets + rule2.number_of_subnets,
        )
        # Deleting a rule that is still in use is blocked.
        with self.assertRaises(ValidationError) as error:
            rule2.delete()
        self.assertEqual(error.exception.code, "subnet_division_rule_in_use")
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=rule2.pk).exists())
        self.assertEqual(
            self.subnet_query.exclude(id=self.master_subnet.id).count(),
            rule1.number_of_subnets + rule2.number_of_subnets,
        )

        # After the dependent config is removed, rule2 can be deleted.
        self.config.delete()
        rule2.delete()
        self.assertFalse(SubnetDivisionRule.objects.filter(pk=rule2.pk).exists())
        self.assertTrue(SubnetDivisionRule.objects.filter(pk=rule1.pk).exists())

    def test_single_subnet_vpn_device_rule(self):
        device_rule = self._get_device_subdivision_rule(label="LAN")
        vpn_rule = self._get_vpn_subdivision_rule(label="VPN")
        self.config.templates.add(self.template)
        self.assertEqual(
            self.subnet_query.exclude(id=self.master_subnet.id).count(),
            device_rule.number_of_subnets + vpn_rule.number_of_subnets,
        )
        self.config.templates.remove(self.template)
        self.assertEqual(
            self.subnet_query.exclude(id=self.master_subnet.id).count(),
            device_rule.number_of_subnets,
        )

    def test_usable_ip_count(self):
        ipv6 = self._get_master_subnet(subnet="fd12:3456:7890::/48")
        for master, size, count, valid in (
            (self.master_subnet, 29, 6, True),
            (self.master_subnet, 29, 7, False),
            (self.master_subnet, 29, 8, False),
            (self.master_subnet, 31, 2, True),
            (self.master_subnet, 32, 1, True),
            (ipv6, 126, 3, True),
            (ipv6, 126, 4, False),
            (ipv6, 127, 2, True),
            (ipv6, 128, 1, True),
        ):
            with self.subTest(size=size, count=count):
                rule = SubnetDivisionRule(
                    master_subnet=master,
                    organization=self.org,
                    label="TEST",
                    type="openwisp_controller.subnet_division.rule_types.vpn."
                    "VpnSubnetDivisionRuleType",
                    size=size,
                    number_of_ips=count,
                    number_of_subnets=1,
                )
                if valid:
                    rule.full_clean()
                else:
                    with self.assertRaises(ValidationError) as error:
                        rule.full_clean()
                    self.assertIn("number_of_ips", error.exception.message_dict)

    def test_slash_127_rule_ipv6(self):
        master = self._get_master_subnet(subnet="fd12:3456:7890::/48")
        self.vpn_server.ip.delete()
        self.vpn_server.ip = None
        self.vpn_server.subnet = master
        self.vpn_server.save()
        rule = self._get_vpn_subdivision_rule(
            master_subnet=master, size=127, number_of_ips=2, number_of_subnets=1
        )
        self.config.templates.add(self.template)
        indexes = rule.subnetdivisionindex_set.filter(ip__isnull=False)
        self.assertEqual(
            set(indexes.values_list("ip__ip_address", flat=True)),
            {"fd12:3456:7890::2", "fd12:3456:7890::3"},
        )

    def test_invalid_master_subnet(self):
        # Instantiate a subnet without setting its 'subnet' attribute
        invalid_subnet = Subnet(name="Invalid Subnet")
        rule = SubnetDivisionRule(
            type="openwisp_controller.subnet_division.rule_types.vpn."
            "VpnSubnetDivisionRuleType",
            label="TEST",
            size=28,
            number_of_subnets=2,
            number_of_ips=2,
            organization=self.org,
            master_subnet=invalid_subnet,  # Invalid master_subnet
        )
        with self.assertRaises(ValidationError) as cm:
            rule.full_clean()
        e = cm.exception
        self.assertIn(
            "Invalid master subnet.",
            e.message_dict.get("master_subnet", []),
        )


class TestOpenVPNSubnetDivisionRule(
    SubnetDivisionTestMixin,
    BaseSubnetDivisionRule,
    TestVpnX509Mixin,
    TransactionTestCase,
):
    def setUp(self):
        self.org = self._get_org()
        self.master_subnet = self._get_master_subnet()
        self.vpn_server = self._create_vpn(
            subnet=self.master_subnet,
            organization=self.org,
        )
        self.template = self._create_template(
            name="vpn-test", type="vpn", vpn=self.vpn_server, organization=self.org
        )
        self.config = self._create_config(organization=self.org)


class TestCeleryTasks(TestCase):
    def test_subnet_division_rule_does_not_exist(self):
        id = uuid.uuid4()
        log_message = (
            "Failed to {action} Subnet Division Rule with id: "
            f'"{id}", reason: SubnetDivisionRule matching query does not exist.'
        )
        with patch("logging.Logger.warning") as mocked_logger:
            tasks.update_subnet_division_index.run(id)
            mocked_logger.assert_called_once_with(
                log_message.format(action="update indexes for")
            )

        with patch("logging.Logger.warning") as mocked_logger:
            tasks.update_subnet_name_description.run(id)
            mocked_logger.assert_called_once_with(
                log_message.format(action="update subnets related to")
            )

        with patch("logging.Logger.warning") as mocked_logger:
            tasks.provision_extra_ips.run(id, old_number_of_ips=0)
            mocked_logger.assert_called_once_with(
                log_message.format(action="provision extra IPs for")
            )

        with patch("logging.Logger.warning") as mocked_logger:
            tasks.provision_subnet_ip_for_existing_devices.run(id)
            mocked_logger.assert_called_once_with(
                log_message.format(action="provision IPs on existing devices for")
            )
