import json
import re
from html import unescape
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from django.contrib import admin
from django.contrib.auth.models import Permission
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.backends.cache import SessionStore
from django.core.exceptions import ValidationError
from django.db import connection as db_connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape
from swapper import load_model

from openwisp_controller.connection.commands import (
    COMMANDS,
    ORGANIZATION_COMMAND_SCHEMA,
    ORGANIZATION_ENABLED_COMMANDS,
    get_command_choices,
)

from ... import settings as module_settings
from ...config.admin import DeviceAdmin
from ...tests import _get_updated_templates_settings
from ...tests.utils import TestAdminMixin
from ..admin import (
    BatchCommandAdmin,
    BatchCommandDeviceAdminMixin,
    CommandWritableInline,
    DeviceConnectionInline,
)
from ..connectors.ssh import Ssh
from ..filters import GroupFilter, LocationFilter, TypeFilter
from ..utils import format_localized_datetime
from ..widgets import CredentialsSchemaWidget
from .utils import BatchCommandMixin, CreateConnectionsMixin

Template = load_model("config", "Template")
Config = load_model("config", "Config")
Device = load_model("config", "Device")
Credentials = load_model("connection", "Credentials")
DeviceConnection = load_model("connection", "DeviceConnection")
Command = load_model("connection", "Command")
Group = load_model("openwisp_users", "Group")
DeviceGroup = load_model("config", "DeviceGroup")
Location = load_model("geo", "Location")
DeviceLocation = load_model("geo", "DeviceLocation")
BatchCommand = load_model("connection", "BatchCommand")


class TestConnectionAdmin(TestAdminMixin, CreateConnectionsMixin, TestCase):
    config_app_label = "config"
    app_label = "connection"

    def _create_multitenancy_test_env(self):
        org1 = self._create_org(name="test1org")
        org2 = self._create_org(name="test2org")
        inactive = self._create_org(name="inactive-org", is_active=False)
        operator = self._create_operator(organizations=[org1, inactive])
        administrator = self._create_administrator(organizations=[org1, inactive])
        cred1 = self._create_credentials(organization=org1, name="test1cred")
        cred2 = self._create_credentials(organization=org2, name="test2cred")
        cred3 = self._create_credentials(organization=inactive, name="test3cred")
        dc1 = self._create_device_connection(credentials=cred1)
        dc2 = self._create_device_connection(credentials=cred2)
        dc3 = self._create_device_connection(credentials=cred3)
        data = dict(
            cred1=cred1,
            cred2=cred2,
            cred3_inactive=cred3,
            dc1=dc1,
            dc2=dc2,
            dc3_inactive=dc3,
            org1=org1,
            org2=org2,
            inactive=inactive,
            operator=operator,
            administrator=administrator,
        )
        return data

    def test_credentials_queryset(self):
        data = self._create_multitenancy_test_env()
        self._test_multitenant_admin(
            url=reverse(f"admin:{self.app_label}_credentials_changelist"),
            visible=[data["cred1"].name, data["org1"].name],
            hidden=[data["cred2"].name, data["org2"].name, data["cred3_inactive"].name],
            administrator=True,
        )

    def test_credentials_organization_fk_autocomplete_view(self):
        data = self._create_multitenancy_test_env()
        self._test_multitenant_admin(
            url=self._get_autocomplete_view_path(
                self.app_label, "credentials", "organization"
            ),
            visible=[data["org1"].name],
            hidden=[data["org2"].name, data["inactive"]],
            administrator=True,
        )

    def test_connection_queryset(self):
        data = self._create_multitenancy_test_env()
        self._test_multitenant_admin(
            url=reverse(f"admin:{self.app_label}_credentials_changelist"),
            visible=[data["dc1"].credentials.name, data["org1"].name],
            hidden=[
                data["dc2"].credentials.name,
                data["org2"].name,
                data["dc3_inactive"].credentials.name,
            ],
            administrator=True,
        )

    def test_connection_credentials_fk_queryset(self):
        data = self._create_multitenancy_test_env()
        self._test_multitenant_admin(
            url=reverse(f"admin:{self.config_app_label}_device_add"),
            visible=[str(data["cred1"].name) + str(" (SSH)")],
            hidden=[str(data["cred2"].name) + str(" (SSH)"), data["cred3_inactive"]],
            select_widget=True,
            superuser_hidden=[data["cred3_inactive"]],
        )

    def test_credentials_disabled_org_admin_crud(self):
        org = self._create_org(name="disabled-org", slug="disabled-org")
        credentials = self._create_credentials(
            organization=org, name="disabled-credentials"
        )
        create_data = {
            "organization": str(org.pk),
            "connector": credentials.connector,
            "params": json.dumps(credentials.params),
        }
        self.client.force_login(self._get_admin())
        response = self.client.post(
            reverse(f"admin:{self.app_label}_credentials_add"),
            {**create_data, "name": "active-credentials"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            Credentials.objects.filter(name="active-credentials").count(), 1
        )
        org.is_active = False
        org.save(update_fields=["is_active"])
        self._test_disabled_org_admin_crud(
            credentials,
            change_data={"name": "renamed-credentials"},
            create_data={**create_data, "name": "new-credentials"},
        )

    def test_credentials_disabled_org_admin_org_field_excludes_disabled(self):
        active_org = self._get_org()
        disabled_org = self._create_org(name="disabled-org", is_active=False)
        add_url = reverse(f"admin:{self.app_label}_credentials_add")
        self._test_disabled_org_admin_org_field_excludes_disabled(
            add_url, disabled_org, organization=active_org
        )

    def test_credentials_jsonschema_widget_media(self):
        widget = CredentialsSchemaWidget()
        html = widget.media.render()
        expected_list = [
            "admin/js/jquery.init.js",
            "connection/js/credentials.js",
            "connection/css/credentials.css",
        ]
        for expected in expected_list:
            self.assertIn(expected, html)

    def test_credentials_jsonschema_view(self):
        url = reverse(CredentialsSchemaWidget.schema_view_name)
        self._login()
        response = self.client.get(url)
        ssh_schema = json.dumps(Ssh.schema)
        self.assertIn(ssh_schema, response.content.decode("utf8"))

    def test_admin_menu_groups(self):
        # Test menu group (openwisp-utils menu group) for Credentials model
        self.client.force_login(self._get_admin())
        models = ["credentials"]
        response = self.client.get(reverse("admin:index"))
        for model in models:
            with self.subTest(f"test menu group link for {model} model"):
                url = reverse(f"admin:{self.app_label}_{model}_changelist")
                self.assertContains(response, f' class="mg-link" href="{url}"')


class TestCommandInlines(TestAdminMixin, CreateConnectionsMixin, TestCase):
    config_app_label = "config"

    def setUp(self):
        self.admin = self._get_admin()
        self.client.force_login(self.admin)
        self.device_connection = self._create_device_connection()
        self.device = self.device_connection.device

    def _create_custom_command(self):
        return Command.objects.create(
            type="custom", input={"command": "echo hello"}, device=self.device
        )

    def test_command_inline(self):
        url = reverse(
            f"admin:{self.config_app_label}_device_change", args=(self.device.id,)
        )
        with self.subTest(
            'Test "Recent Commands" not shown for a device without commands'
        ):
            response = self.client.get(url)
            self.assertNotContains(response, "Recent Commands")
        with self.subTest('Test "Recent Commands" shown for a device having commands'):
            self._create_custom_command()
            response = self.client.get(url)
            self.assertContains(response, "Recent Commands")

    def test_command_inline_batch_command(self):
        url = reverse(
            f"admin:{self.config_app_label}_device_change", args=(self.device.id,)
        )
        batch = self._create_batch_command(
            self.device.organization, label="nightly reboot"
        )
        batch_url = reverse(
            f"admin:{BatchCommand._meta.app_label}_batchcommand_change",
            args=(batch.pk,),
        )
        with self.subTest("a command of a mass command links to it"):
            Command.objects.create(
                type="custom",
                input={"command": "echo hello"},
                device=self.device,
                batch_command=batch,
            )
            response = self.client.get(url)
            self.assertContains(
                response, f'<a href="{batch_url}">nightly reboot</a>', html=True
            )
        with self.subTest("a mass command of another organization is not shown"):
            org2 = self._create_org(name="org2", slug="org2")
            self.device.organization = org2
            self.device.save(update_fields=["organization"])
            self.client.force_login(self._create_operator(organizations=[org2]))
            response = self.client.get(url)
            self.assertContains(response, "Recent Commands")
            self.assertNotContains(response, "nightly reboot")
            self.assertNotContains(response, batch_url)
            self.client.force_login(self.admin)
        Command.objects.all().delete()
        with self.subTest("a command sent to the device alone has no link"):
            self._create_custom_command()
            response = self.client.get(url)
            self.assertNotContains(response, batch_url)

    def test_command_inline_hides_pending_password(self):
        url = reverse(
            f"admin:{self.config_app_label}_device_change", args=(self.device.id,)
        )
        with patch.object(Command, "_schedule_command"):
            Command.objects.create(
                type="change_password",
                input={"password": "S3cretPass", "confirm_password": "S3cretPass"},
                device=self.device,
                connection=self.device_connection,
            )
        response = self.client.get(url)
        self.assertContains(response, "********")
        self.assertNotContains(response, "S3cretPass")

    def test_command_inline_output_loading_overlay(self):
        url = reverse(
            f"admin:{self.config_app_label}_device_change", args=(self.device.id,)
        )
        self._create_custom_command()
        response = self.client.get(url)
        self.assertContains(
            response, '<div class="loader recent-commands-loader"></div>', html=True
        )

    def test_command_status_highlighting(self):
        """Test that command status is displayed with appropriate CSS classes"""
        url = reverse(
            f"admin:{self.config_app_label}_device_change", args=(self.device.id,)
        )
        command = Command.objects.create(
            type="custom",
            input={"command": "echo hello"},
            device=self.device,
            status="success",
        )
        with self.subTest("Test success status"):
            response = self.client.get(url)
            self.assertContains(
                response,
                '<span class="command-status success">success</span>',
                html=True,
            )
        with self.subTest("Test failed status"):
            command.status = "failed"
            command.save()
            response = self.client.get(url)
            self.assertContains(
                response,
                '<span class="command-status failed">failed</span>',
                html=True,
            )
        with self.subTest("Test in-progress status"):
            command.status = "in-progress"
            command.save()
            response = self.client.get(url)
            self.assertContains(
                response,
                '<span class="command-status in-progress">in progress</span>',
                html=True,
            )

    def test_command_writable_inline(self):
        url = reverse(
            f"admin:{self.config_app_label}_device_change", args=(self.device.id,)
        )
        with self.subTest(
            "Test add command form is present for a device without commands"
        ):
            response = self.client.get(url)
            self.assertContains(response, "id_command_set")
        with self.subTest(
            "Test add command form is present for a device having commands"
        ):
            self._create_custom_command()
            response = self.client.get(url)
            self.assertContains(response, "id_command_set")

    def test_command_writable_inline_without_permission(self):
        """
        This test verifies that the WritableCommandInline is
        not added to DeviceAdmin when the user only has view
        permissions for Command model.
        """
        administrator = self._create_administrator(
            organizations=[self.device.organization]
        )
        administrator_group = Group.objects.get(name="Administrator")
        change_command_perm = Permission.objects.get(codename="change_command")
        administrator_group.permissions.remove(change_command_perm)
        self.client.force_login(administrator)
        path = reverse(
            f"admin:{self.config_app_label}_device_change", args=(self.device.id,)
        )
        response = self.client.get(path)
        self.assertNotContains(response, "id_command_set")

    def test_device_disabled_org_admin_inline_readonly(self):
        active_device = self.device
        disabled_org = self._create_org(name="disabled-org", is_active=False)
        disabled_credentials = self._create_credentials(
            organization=disabled_org, name="disabled-credentials"
        )
        disabled_device_connection = self._create_device_connection(
            credentials=disabled_credentials
        )
        disabled_device = disabled_device_connection.device
        model_admin = admin.site._registry[Device]
        self._test_disabled_org_admin_inline_readonly(
            model_admin,
            disabled_device,
            active_obj=active_device,
            inline_models=(DeviceConnectionInline, CommandWritableInline),
        )

    def test_commands_schema_view(self):
        url = reverse(
            f"admin:{Command._meta.app_label}_{Command._meta.model_name}_schema"
        )
        org = self._get_org()
        org_admin = self._create_administrator([org])
        with patch.dict(ORGANIZATION_ENABLED_COMMANDS, {str(org.id): ("reboot",)}):
            with self.subTest("Test superuser request without organization_id"):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                result = json.loads(response.content)
                self.assertIn("custom", result)
                self.assertIn("change_password", result)
                self.assertIn("reboot", result)
            with self.subTest("Test superuser request with organization_id"):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                result = json.loads(response.content)
                self.assertIn("reboot", result)
            self.client.logout()
            self.client.force_login(org_admin)
            with self.subTest("Test org admin request without organization_id"):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 403)
            with self.subTest("Test org admin request with organization_id"):
                response = self.client.get(url, {"organization_id": str(org.id)})
                self.assertEqual(response.status_code, 200)
                self.assertIn("reboot", result)

    @patch.object(
        module_settings,
        "OPENWISP_CONTROLLER_API_HOST",
        "https://example.com",
    )
    def test_notification_host_setting(self, ctx_processors=[]):
        url = reverse(
            f"admin:{self.config_app_label}_device_change", args=(self.device.id,)
        )
        with override_settings(
            TEMPLATES=_get_updated_templates_settings(ctx_processors)
        ):
            response = self.client.get(url)
            self.assertContains(response, "https://example.com")
            self.assertNotContains(response, "owControllerApiHost = window.location")


class TestBatchCommandAdmin(BatchCommandMixin, TestCase):
    app_label = "connection"
    config_app_label = "config"

    def setUp(self):
        self._create_admin()
        self.execute_url = reverse(f"admin:{self.app_label}_batchcommand_execute")
        self.changelist_url = reverse(f"admin:{self.app_label}_batchcommand_changelist")
        self.device_changelist_url = reverse(
            f"admin:{self.config_app_label}_device_changelist"
        )

    def _create_viewer(self, org):
        """Creates a manager who can only view mass commands.

        No default group grants the view permission alone.
        """
        viewer = self._create_operator(
            organizations=[org], username="viewer", email="viewer@test.com"
        )
        viewer.groups.clear()
        viewer.user_permissions.set(
            Permission.objects.filter(codename="view_batchcommand")
        )
        return viewer

    def test_wizard_permissions_and_tenant_isolation(self):
        org = self._get_org()
        org2 = self._create_org(name="org2", slug="org2")
        self._create_device(organization=org)
        device2 = self._create_device(
            name="device2", mac_address="00:11:22:33:44:02", organization=org2
        )

        with self.subTest("view permission is not enough"):
            viewer = self._create_viewer(org)
            self.client.force_login(viewer)
            self.assertEqual(self.client.get(self.execute_url).status_code, 403)
            self.assertEqual(self.client.get(self._confirm_url()).status_code, 403)

        with self.subTest("the operator group can reach the wizard"):
            operator = self._create_operator(organizations=[org])
            self.client.force_login(operator)
            response = self.client.get(self.execute_url)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(
                BatchCommandAdmin(BatchCommand, admin.site).has_add_permission(
                    response.wsgi_request
                )
            )

        with self.subTest("a target is required for non superusers"):
            response = self._post_execute()
            self.assertContains(response, "Please select at least one of")

        with self.subTest("devices of unmanaged organizations are not reachable"):
            wizard = self._start_wizard(organization=str(org.pk))
            wizard["organization_id"] = str(org2.pk)
            self._set_wizard(wizard)
            self.client.get(self._confirm_url())
            response = self._post_confirm(wizard["token"])
            self.assertIn(
                "No devices match the specified criteria.", self._messages(response)
            )
            self.assertFalse(BatchCommand.objects.exists())

        with self.subTest("superusers may target every device"):
            self._login()
            self._start_wizard()
            response = self.client.get(self._confirm_url())
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["device_count"], 2)
            self.assertIn(device2, response.context["cl"].queryset)

    def test_wizard_incompatible_scopes(self):
        org = self._get_org()
        org2 = self._create_org(name="org2", slug="org2")
        group2 = DeviceGroup.objects.create(name="group2", organization=org2)
        location2 = Location.objects.create(
            name="location2", type="indoor", organization=org2
        )
        group = DeviceGroup.objects.create(name="group1", organization=org)
        location = Location.objects.create(
            name="location1", type="indoor", organization=org
        )
        device = self._create_device(organization=org, group=group)
        operator = self._create_operator(organizations=[org, org2])
        self.client.force_login(operator)

        with self.subTest("group of another organization"):
            response = self._post_execute(
                organization=str(org.pk), group=str(group2.pk)
            )
            self.assertIn("group", response.context["form"].errors)

        with self.subTest("location of another organization"):
            response = self._post_execute(
                organization=str(org.pk), location=str(location2.pk)
            )
            self.assertIn("location", response.context["form"].errors)

        with self.subTest("the organization is derived from the group"):
            wizard = self._start_wizard(group=str(group.pk))
            self.assertEqual(wizard["group_id"], str(group.pk))
            response = self.client.get(self._confirm_url())
            self.assertEqual(response.context["device_count"], 1)

        with self.subTest("scopes which share no devices"):
            wizard = self._start_wizard(
                organization=str(org.pk),
                group=str(group.pk),
                location=str(location.pk),
            )
            response = self.client.get(self._confirm_url())
            self.assertEqual(response.context["device_count"], 0)
            response = self._post_confirm(wizard["token"])
            self.assertIn(
                "No devices match the specified criteria.", self._messages(response)
            )
            self.assertFalse(BatchCommand.objects.exists())
            self.assertIn(device, Device.objects.all())

    def test_wizard_form_fields(self):
        org = self._get_org()
        org2 = self._create_org(name="org2", slug="org2")
        group = DeviceGroup.objects.create(name="group1", organization=org)
        group2 = DeviceGroup.objects.create(name="group2", organization=org2)
        location = Location.objects.create(
            name="location1", type="indoor", organization=org
        )
        location2 = Location.objects.create(
            name="location2", type="indoor", organization=org2
        )
        operator = self._create_operator(organizations=[org])
        self.client.force_login(operator)

        with self.subTest("choices are limited to the managed organizations"):
            form = self.client.get(self.execute_url).context["form"]
            self.assertEqual(list(form.fields["organization"].queryset), [org])
            self.assertEqual(list(form.fields["group"].queryset), [group])
            self.assertEqual(list(form.fields["location"].queryset), [location])

        with self.subTest("types are limited to the enabled commands"):
            with patch.dict(ORGANIZATION_ENABLED_COMMANDS, {str(org.pk): ("reboot",)}):
                form = self.client.get(self.execute_url).context["form"]
                choices = form.fields["type"].choices
                self.assertEqual([value for value, _ in choices], ["", "reboot"])

        with self.subTest("superusers are not restricted"):
            self._login()
            form = self.client.get(self.execute_url).context["form"]
            self.assertIn(group2, form.fields["group"].queryset)
            self.assertIn(location2, form.fields["location"].queryset)
            self.assertIn(org2, form.fields["organization"].queryset)

        with self.subTest("disabled organizations are not offered"):
            self._login()
            disabled_org = self._create_org(
                name="disabled-org", slug="disabled-org", is_active=False
            )
            disabled_group = DeviceGroup.objects.create(
                name="disabled-group", organization=disabled_org
            )
            disabled_location = Location.objects.create(
                name="disabled-location", type="indoor", organization=disabled_org
            )
            form = self.client.get(self.execute_url).context["form"]
            self.assertNotIn(disabled_org, form.fields["organization"].queryset)
            self.assertNotIn(disabled_group, form.fields["group"].queryset)
            self.assertNotIn(disabled_location, form.fields["location"].queryset)

    def test_wizard_schema_view(self):
        org = self._get_org()
        url = reverse(f"admin:{self.app_label}_batchcommand_schema")

        with self.subTest("superusers get every enabled type"):
            self._login()
            schemas = self.client.get(url).json()
            form = self.client.get(self.execute_url).context["form"]
            choices = {value for value, _ in form.fields["type"].choices if value}
            self.assertEqual(set(schemas), choices)

        with self.subTest("superusers get the schemas of every organization"):
            with patch.dict(
                ORGANIZATION_COMMAND_SCHEMA,
                {
                    "__all__": {"reboot": COMMANDS["reboot"]["schema"]},
                    str(org.pk): {
                        "change_password": COMMANDS["change_password"]["schema"]
                    },
                },
                clear=True,
            ):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(sorted(response.json()), ["change_password", "reboot"])

        with self.subTest("superusers do not need an __all__ configuration"):
            with patch.dict(
                ORGANIZATION_COMMAND_SCHEMA,
                {str(org.pk): {"reboot": COMMANDS["reboot"]["schema"]}},
                clear=True,
            ):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(list(response.json()), ["reboot"])

        with self.subTest("an empty configuration returns an empty object"):
            with patch.dict(ORGANIZATION_COMMAND_SCHEMA, {}, clear=True):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {})

        with self.subTest("managers get the union of their organizations"):
            operator = self._create_operator(organizations=[org])
            self.client.force_login(operator)
            with patch.dict(
                ORGANIZATION_COMMAND_SCHEMA,
                {str(org.pk): {"reboot": COMMANDS["reboot"]["schema"]}},
            ):
                self.assertEqual(list(self.client.get(url).json()), ["reboot"])

        with self.subTest("the add permission is required"):
            viewer = self._create_viewer(org)
            self.client.force_login(viewer)
            self.assertEqual(self.client.get(url).status_code, 403)

    def test_wizard_views_reject_unsupported_methods(self):
        self._login()
        response = self.client.delete(self.execute_url)
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "GET, POST")
        response = self.client.delete(self._confirm_url())
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "GET, POST")

    def test_wizard_back_restores_the_form(self):
        org = self._get_org()
        group = DeviceGroup.objects.create(name="back-group", organization=org)
        self._create_device(organization=org, group=group)
        self._login()
        self._post_execute(
            type="custom",
            input='{"command": "echo back"}',
            label="back-label",
            notes="back notes",
            organization=str(org.pk),
            group=str(group.pk),
        )
        form = self.client.get(self._back_url()).context["form"]
        self.assertEqual(form.initial["type"], "custom")
        self.assertEqual(form.initial["input"], {"command": "echo back"})
        self.assertEqual(form.initial["label"], "back-label")
        self.assertEqual(form.initial["notes"], "back notes")
        self.assertEqual(form.initial["organization"], str(org.pk))
        self.assertEqual(form.initial["group"], str(group.pk))
        self.assertIsNone(form.initial["location"])
        self.assertIn(BatchCommandAdmin.session_key, self.client.session)
        form = self.client.get(self.execute_url).context["form"]
        self.assertEqual(form.initial, {})
        self.assertIn(BatchCommandAdmin.session_key, self.client.session)

    def test_wizard_device_admin_composition(self):
        class ReplacementDeviceAdmin(DeviceAdmin):
            change_list_template = "admin/connection/replacement_change_list.html"
            readonly_fields = ["last_ip"]

            def monitoring_status(self, obj):
                return "ok"

            monitoring_status.short_description = "monitoring status"

        def register_device_admin(admin_class):
            if admin.site.is_registered(Device):
                admin.site.unregister(Device)
            admin.site.register(Device, admin_class)

        model_admin = BatchCommandAdmin(BatchCommand, admin.site)
        device_admin_class = type(admin.site.get_model_admin(Device))
        self.addCleanup(register_device_admin, device_admin_class)
        register_device_admin(ReplacementDeviceAdmin)
        registered_readonly = list(ReplacementDeviceAdmin.readonly_fields)
        device_admin = model_admin.get_device_admin(Device.objects.none())
        model_admin.get_device_admin(Device.objects.none())
        template = model_admin.get_device_changelist_template()

        self.assertIsInstance(device_admin, ReplacementDeviceAdmin)
        self.assertTrue(hasattr(device_admin, "monitoring_status"))
        self.assertEqual(template, "admin/connection/replacement_change_list.html")
        self.assertIn("last_ip", device_admin.readonly_fields)
        self.assertEqual(
            list(ReplacementDeviceAdmin.readonly_fields), registered_readonly
        )

        with self.subTest("a registration without a template falls back"):

            class BareDeviceAdmin(DeviceAdmin):
                change_list_template = None

            register_device_admin(BareDeviceAdmin)
            self.assertEqual(
                model_admin.get_device_changelist_template(),
                "admin/change_list.html",
            )
            register_device_admin(device_admin_class)

        self.assertIs(type(admin.site.get_model_admin(Device)), device_admin_class)

    def test_wizard_and_detail_query_budget(self):
        """The pages must not run a query per listed row.

        The absolute count depends on caches which are warm or cold depending
        on what ran before, so the budget asserted here is that listing three
        times as many rows costs exactly the same number of queries.
        """
        org = self._get_org()
        devices = [
            self._create_device(
                name=f"budget{index}",
                mac_address=f"00:11:22:33:55:{index:02x}",
                organization=org,
            )
            for index in range(4)
        ]
        batch = self._create_batch_command(organization=org)
        self._create_commands(batch, devices)
        batch.skipped_devices = {
            str(uuid4()): {"name": "skipped-device", "error": "no credentials"}
        }
        batch.save(update_fields=["skipped_devices"])
        self._login()

        with self.subTest("the confirm page"):
            self._start_wizard(organization=str(org.pk))
            self.client.get(self._confirm_url())
            with CaptureQueriesContext(db_connection) as few:
                self.client.get(self._confirm_url())
            for index in range(8):
                self._create_device(
                    name=f"budget-more{index}",
                    mac_address=f"00:11:22:33:56:{index:02x}",
                    organization=org,
                )
            self._start_wizard(organization=str(org.pk))
            self.client.get(self._confirm_url())
            with CaptureQueriesContext(db_connection) as many:
                response = self.client.get(self._confirm_url())
            self.assertEqual(response.context["device_count"], len(devices) + 8)
            self.assertEqual(len(many.captured_queries), len(few.captured_queries))

        with self.subTest("the detail page"):
            url = reverse(
                f"admin:{self.app_label}_batchcommand_change", args=[batch.pk]
            )
            self.client.get(url)
            with CaptureQueriesContext(db_connection) as few:
                self.client.get(url)
            extra_devices = [
                self._create_device(
                    name=f"budget-detail{index}",
                    mac_address=f"00:11:22:33:57:{index:02x}",
                    organization=org,
                )
                for index in range(8)
            ]
            self._create_commands(batch, extra_devices)
            self.client.get(url)
            with CaptureQueriesContext(db_connection) as many:
                response = self.client.get(url)
            self.assertEqual(len(response.context["commands"]), len(devices) + 8 + 1)
            self.assertEqual(len(many.captured_queries), len(few.captured_queries))

    def test_wizard_review_step_input(self):
        model_admin = BatchCommandAdmin(BatchCommand, admin.site)
        cases = (
            (None, ""),
            ("not-a-mapping", ""),
            ({"command": "uptime"}, "uptime"),
            ({"config": "network"}, "config: network"),
            (
                {"service": "firewall", "action": "restart"},
                "service: firewall, action: restart",
            ),
            ({"password": "tester123", "confirm_password": "tester123"}, ""),
            ({"newPassword": "tester123"}, ""),
            ({"Password": "tester123", "host": "10.0.0.1"}, "host: 10.0.0.1"),
        )
        for command_input, expected in cases:
            with self.subTest(str(command_input)):
                self.assertEqual(model_admin._describe_input(command_input), expected)

    def test_wizard_recovers_from_unresolvable_targets(self):
        org = self._get_org()
        self._create_device(organization=org)
        self._login()

        with self.subTest("a confirm page without a wizard restarts"):
            response = self.client.get(self._confirm_url())
            self.assertRedirects(response, self.execute_url)

        with self.subTest("targets which cannot be resolved list no devices"):
            self._start_wizard(organization=str(org.pk))
            with patch.object(
                BatchCommand, "dry_run", side_effect=ValidationError("broken")
            ):
                with self.assertLogs(
                    "openwisp_controller.connection.admin", level="WARNING"
                ) as logs:
                    response = self.client.get(self._confirm_url())
                self.assertEqual(response.context["device_count"], 0)
            self.assertIn(
                "Failed to resolve devices for mass command wizard", logs.output[0]
            )

        with self.subTest("a batch which disappears restarts"):
            wizard = self._start_wizard(organization=str(org.pk))
            self.client.get(self._confirm_url())
            with patch.object(BatchCommand, "execute", side_effect=Device.DoesNotExist):
                with self.assertLogs(
                    "openwisp_controller.connection.admin", level="WARNING"
                ) as logs:
                    response = self._post_confirm(wizard["token"])
            self.assertRedirects(response, self.execute_url)
            self.assertFalse(BatchCommand.objects.exists())
            self.assertIn("Failed to execute mass command wizard", logs.output[0])
            self.assertIn(str(org.pk), logs.output[0])

    def test_wizard_stale_and_parallel_sessions(self):
        org = self._get_org()
        self._create_device(organization=org)
        self._login()

        with self.subTest("no wizard in the session"):
            response = self._post_confirm("any-token")
            self.assertRedirects(response, self.execute_url)
            self.assertIn(
                "This mass command is not available anymore, so it was not"
                " executed. Please fill in the details again.",
                self._messages(response),
            )

        with self.subTest("a stale token"):
            wizard = self._start_wizard(organization=str(org.pk))
            self.client.get(self._confirm_url())
            response = self._post_confirm("stale-token")
            self.assertRedirects(response, self.execute_url)
            self.assertIn(
                "The devices targeted by this mass command changed after this page"
                " was opened, so the command was not executed. Please fill in the"
                " details again.",
                self._messages(response),
            )
            self.assertFalse(BatchCommand.objects.exists())

        with self.subTest("double submit"):
            wizard = self._start_wizard(organization=str(org.pk))
            self.client.get(self._confirm_url())
            self._post_confirm(wizard["token"], wizard_id=wizard["id"])
            batch = BatchCommand.objects.get()
            response = self._post_confirm(wizard["token"], wizard_id=wizard["id"])
            self.assertRedirects(response, self.execute_url)
            self.assertIn(
                "This mass command is not available anymore, so it was not"
                " executed. Please fill in the details again.",
                self._messages(response),
            )
            self.assertEqual(list(BatchCommand.objects.all()), [batch])
        BatchCommand.objects.all().delete()

        with self.subTest("the targeted devices changed"):
            wizard = self._start_wizard(organization=str(org.pk))
            self.client.get(self._confirm_url())
            self._create_device(
                name="late-device",
                mac_address="00:11:22:33:44:99",
                organization=org,
            )
            response = self._post_confirm(wizard["token"])
            self.assertRedirects(response, self._confirm_url(wizard["id"]))
            self.assertIn(
                "The targeted devices changed, please review them again.",
                self._messages(response),
            )
            self.assertFalse(BatchCommand.objects.exists())
            self.assertIn(BatchCommandAdmin.session_key, self.client.session)

    def test_wizard_survives_a_second_tab(self):
        org = self._get_org()
        self._create_device(organization=org)
        self._login()
        wizard = self._start_wizard(organization=str(org.pk))
        self.client.get(self._confirm_url())
        # another tab opens the first step, which must not discard the wizard
        self.client.get(self.execute_url)
        self.assertIn(BatchCommandAdmin.session_key, self.client.session)
        response = self._post_confirm(wizard["token"])
        batch = BatchCommand.objects.get()
        self.assertRedirects(
            response,
            reverse(f"admin:{self.app_label}_batchcommand_change", args=(batch.pk,)),
        )

    def test_wizard_of_each_browser_tab(self):
        """Covers the wizards the session keeps for the open browser tabs:
        every tab executes the mass command it reviewed, the oldest wizards
        are dropped, and a wizard which is gone is reported as such.
        """
        org = self._get_org()
        self._create_device(organization=org)
        self._login()

        with self.subTest("the tab which started first still executes its own"):
            first = self._start_wizard(organization=str(org.pk), label="first-tab")
            self.client.get(self._confirm_url())
            second = self._start_wizard(organization=str(org.pk), label="second-tab")
            self.client.get(self._confirm_url())
            self.assertNotEqual(first["id"], second["id"])
            response = self._post_confirm(first["token"], wizard_id=first["id"])
            batch = BatchCommand.objects.get()
            self.assertRedirects(
                response,
                reverse(
                    f"admin:{self.app_label}_batchcommand_change", args=(batch.pk,)
                ),
            )
            self.assertEqual(batch.label, "first-tab")
            self.assertEqual(list(self._get_wizards()), [second["id"]])

        with self.subTest("the wizard of the other tab is still executable"):
            response = self._post_confirm(second["token"], wizard_id=second["id"])
            self.assertEqual(
                BatchCommand.objects.get(label="second-tab").label, "second-tab"
            )
            self.assertEqual(self._get_wizards(), {})
        BatchCommand.objects.all().delete()

        with self.subTest("only the most recent wizards are kept"):
            wizards = [
                self._start_wizard(organization=str(org.pk), label=f"tab-{index}")
                for index in range(BatchCommandAdmin.max_wizards + 1)
            ]
            self.assertEqual(
                list(self._get_wizards()),
                [wizard["id"] for wizard in wizards[1:]],
            )

        with self.subTest("a wizard which was dropped is not executed"):
            response = self._post_confirm(
                wizards[0]["token"], wizard_id=wizards[0]["id"]
            )
            self.assertRedirects(response, self.execute_url)
            self.assertIn(
                "This mass command is not available anymore, so it was not"
                " executed. Please fill in the details again.",
                self._messages(response),
            )
            self.assertFalse(BatchCommand.objects.exists())

    def test_wizard_pages_keep_their_wizard(self):
        """The pages of a wizard carry its id, so paging through the device
        table of an older tab keeps showing that tab's wizard even after
        another tab started a newer one.
        """
        org = self._get_org()
        for index in range(BatchCommandDeviceAdminMixin.list_per_page + 1):
            self._create_device(
                name=f"device-{index}",
                mac_address=f"00:11:22:33:44:{index:02x}",
                organization=org,
            )
        self._login()
        response = self._post_execute(organization=str(org.pk), label="older-tab")
        older = list(self._get_wizards().values())[-1]
        self.assertRedirects(response, self._confirm_url(older["id"]))
        self._start_wizard(organization=str(org.pk), label="newer-tab")

        with self.subTest("the confirm page shows the wizard of its id"):
            response = self.client.get(self._confirm_url(older["id"]))
            self.assertEqual(response.context["wizard"]["label"], "older-tab")
            self.assertContains(response, 'href="?p=2"')
            self.assertContains(
                response, f'href="{escape(self._back_url(older["id"]))}"'
            )

        with self.subTest("the next page keeps the wizard of its id"):
            response = self.client.get(f"{self._confirm_url(older['id'])}?p=2")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["wizard"]["label"], "older-tab")

        with self.subTest("going back keeps the wizard of its id"):
            response = self.client.get(self._back_url(older["id"]))
            self.assertEqual(response.context["form"].initial["label"], "older-tab")

    def test_wizard_overlapping_execute_requests(self):
        org = self._get_org()
        self._create_device(organization=org)
        self._login()
        wizard = self._start_wizard(organization=str(org.pk))
        self.client.get(self._confirm_url())
        model_admin = BatchCommandAdmin(BatchCommand, admin.site)
        session_key = self.client.session.session_key

        def build_request():
            request = RequestFactory().post(
                self._confirm_url(wizard["id"]),
                {"token": wizard["token"], "excluded": ""},
            )
            request.user = self._get_admin()
            request.session = SessionStore(session_key=session_key)
            # reading the wizard caches the session in the request, which is
            # what makes both requests see it before either of them responds
            assert request.session.get(BatchCommandAdmin.session_key)
            setattr(request, "_messages", FallbackStorage(request))
            return request

        first, second = build_request(), build_request()
        model_admin._execute_batch_command(first, wizard["id"])
        first.session.save()
        model_admin._execute_batch_command(second, wizard["id"])
        second.session.save()
        self.assertEqual(BatchCommand.objects.count(), 1)

    def test_wizard_device_selection(self):
        org = self._get_org()
        devices = [self._create_device(organization=org)]
        devices += [
            self._create_device(
                name=f"device{index}",
                mac_address=f"00:11:22:33:44:0{index}",
                organization=org,
            )
            for index in range(1, 4)
        ]
        self._login()

        with self.subTest("excluded devices are left out"):
            wizard = self._start_wizard(organization=str(org.pk))
            self.client.get(self._confirm_url())
            self._post_confirm(wizard["token"], excluded=str(devices[-1].pk))
            batch = BatchCommand.objects.get()
            self.assertEqual(set(batch.devices.all()), set(devices[:-1]))
        BatchCommand.objects.all().delete()

        with self.subTest("malformed entries are ignored"):
            wizard = self._start_wizard(organization=str(org.pk))
            self.client.get(self._confirm_url())
            self._post_confirm(
                wizard["token"],
                excluded=f",not-a-uuid,,{uuid4()},{devices[0].pk},",
            )
            batch = BatchCommand.objects.get()
            self.assertEqual(set(batch.devices.all()), set(devices[1:]))
        BatchCommand.objects.all().delete()

        with self.subTest("excluding every device"):
            wizard = self._start_wizard(organization=str(org.pk))
            self.client.get(self._confirm_url())
            response = self._post_confirm(
                wizard["token"],
                excluded=",".join(str(device.pk) for device in devices),
            )
            self.assertRedirects(response, self._confirm_url(wizard["id"]))
            self.assertIn(
                "No devices match the specified criteria.", self._messages(response)
            )
            self.assertFalse(BatchCommand.objects.exists())
            self.assertIn(BatchCommandAdmin.session_key, self.client.session)

    def test_device_action_selection(self):
        org = self._get_org()
        org2 = self._create_org(name="org2", slug="org2")
        devices = [
            self._create_device(
                name=f"device{index}",
                mac_address=f"00:11:22:33:44:0{index}",
                organization=org,
            )
            for index in range(2)
        ]
        device_org2 = self._create_device(
            name="device-org2", mac_address="00:11:22:33:44:09", organization=org2
        )
        self._login()

        with self.subTest("the selection prefills the form"):
            response = self._post_device_action(devices)
            self.assertEqual(response.status_code, 200)
            form = response.context["form"]
            self.assertEqual(response.context["device_count"], 2)
            self.assertEqual(
                set(form.device_ids), {str(device.pk) for device in devices}
            )
            self.assertEqual(form.fields["devices"].initial, ",".join(form.device_ids))
            self.assertEqual(form.fields["organization"].initial, str(org.pk))
            for field_name in ("organization", "group", "location"):
                self.assertTrue(form.fields[field_name].disabled)

        with self.subTest("the selection is announced and the wider targets hidden"):
            self.assertContains(
                response, "The command will run on the 2 devices you selected."
            )
            self.assertContains(response, 'name="devices"')
            self.assertNotContains(response, 'name="group"')
            self.assertNotContains(response, 'name="location"')

        with self.subTest("devices of different organizations are refused"):
            response = self._post_device_action([devices[0], device_org2])
            self.assertRedirects(response, self.device_changelist_url)
            self.assertIn(
                "All devices must belong to the same organization",
                " ".join(self._messages(response)),
            )

        with self.subTest("the selection travels to the review step"):
            response = self._post_execute(devices=self._pk_list(devices))
            self.assertEqual(response.status_code, 302)
            wizard = list(self._get_wizards().values())[-1]
            self.assertEqual(
                set(wizard["device_ids"]), {str(device.pk) for device in devices}
            )
            response = self.client.get(self._confirm_url())
            self.assertEqual(response.context["device_count"], 2)
            self.assertEqual(response.context["targets_display"], "2 selected devices")
            self.assertEqual(set(response.context["cl"].queryset), set(devices))

        with self.subTest("only the selected devices are executed"):
            self._post_confirm(wizard["token"])
            batch = BatchCommand.objects.get()
            self.assertEqual(set(batch.devices.all()), set(devices))

        with self.subTest("the texts use the singular when one device is selected"):
            response = self._post_device_action(devices[:1])
            self.assertContains(
                response, "The command will run on the device you selected."
            )
            self.assertNotContains(response, "devices you selected")
            self._start_wizard(devices=self._pk_list(devices[:1]))
            response = self.client.get(self._confirm_url())
            self.assertEqual(response.context["targets_display"], "1 selected device")

        with self.subTest("the selection is kept when going back to edit"):
            self._create_device(
                name="device-not-selected",
                mac_address="00:11:22:33:44:08",
                organization=org,
            )
            selected = {str(device.pk) for device in devices}
            self._start_wizard(devices=self._pk_list(devices))
            self.client.get(self._confirm_url())
            response = self.client.get(self._back_url())
            form = response.context["form"]
            self.assertEqual(set(form.device_ids), selected)
            for field_name in ("organization", "group", "location"):
                self.assertTrue(form.fields[field_name].disabled)
            self.assertContains(
                response, "The command will run on the 2 devices you selected."
            )
            self._start_wizard(
                devices=form.fields["devices"].initial or "", label="edited-label"
            )
            wizard = list(self._get_wizards().values())[-1]
            self.assertEqual(wizard["label"], "edited-label")
            self.assertEqual(set(wizard["device_ids"]), selected)
            response = self.client.get(self._confirm_url())
            self.assertEqual(set(response.context["cl"].queryset), set(devices))

    def test_device_action_system_wide(self):
        org = self._get_org()
        org2 = self._create_org(name="org2", slug="org2")
        org1_devices = [
            self._create_device(
                name=f"device{index}",
                mac_address=f"00:11:22:33:44:0{index}",
                organization=org,
            )
            for index in range(2)
        ]
        device_org2 = self._create_device(
            name="device-org2", mac_address="00:11:22:33:44:09", organization=org2
        )
        self._login()

        with self.subTest("selecting every device runs the command on all of them"):
            all_devices = org1_devices + [device_org2]
            response = self._post_device_action(all_devices, select_across=True)
            self.assertEqual(response.status_code, 200)
            form = response.context["form"]
            self.assertEqual(form.device_ids, [])
            self.assertEqual(response.context["device_count"], 0)
            self.assertIsNone(form.fields["organization"].initial)
            for field_name in ("organization", "group", "location"):
                self.assertFalse(form.fields[field_name].disabled)
            self.assertContains(response, "The command will run on all devices.")
            self.assertNotContains(response, 'name="organization"')
            self.assertNotContains(response, 'name="group"')
            self.assertNotContains(response, 'name="location"')
            wizard = self._start_wizard()
            response = self.client.get(self._confirm_url())
            self.assertEqual(response.context["targets_display"], "All devices")
            self.assertEqual(set(response.context["cl"].queryset), set(all_devices))
            response = self._post_confirm(wizard["token"])
            self.assertIn(
                "Mass command executed successfully.", self._messages(response)
            )
            batch = BatchCommand.objects.get()
            self.assertIsNone(batch.organization_id)
            self.assertEqual(set(batch.devices.all()), set(all_devices))
        BatchCommand.objects.all().delete()

        with self.subTest("the excluded devices are left out of the batch"):
            wizard = self._start_wizard()
            self.client.get(self._confirm_url())
            response = self._post_confirm(wizard["token"], excluded=str(device_org2.pk))
            self.assertEqual(response.status_code, 302)
            self.assertIn(
                "Mass command executed successfully.", self._messages(response)
            )
            batch = BatchCommand.objects.get()
            self.assertIsNone(batch.organization_id)
            self.assertIsNone(batch.group_id)
            self.assertIsNone(batch.location_id)
            self.assertEqual(set(batch.devices.all()), set(org1_devices))

        with self.subTest("a partial multi organization selection is refused"):
            self._create_device(
                name="excluded-by-the-search",
                mac_address="00:11:22:33:44:08",
                organization=org2,
            )
            response = self._post_device_action(
                org1_devices + [device_org2],
                select_across=True,
                query={"q": "device"},
            )
            self.assertRedirects(response, f"{self.device_changelist_url}?q=device")
            self.assertIn(
                "All devices must belong to the same organization",
                " ".join(self._messages(response)),
            )

    def test_device_action_skips_disabled_organization_devices(self):
        org = self._get_org()
        org2 = self._create_org(name="org2", slug="org2")
        disabled_org = self._create_org(name="disabled-org", slug="disabled-org")
        active_devices = [
            self._create_device(
                name=f"device{index}",
                mac_address=f"00:11:22:33:44:0{index}",
                organization=org,
            )
            for index in range(2)
        ]
        org2_device = self._create_device(
            name="device-org2", mac_address="00:11:22:33:44:08", organization=org2
        )
        disabled_device = self._create_device(
            name="device-disabled",
            mac_address="00:11:22:33:44:09",
            organization=disabled_org,
        )
        disabled_org.is_active = False
        disabled_org.save()
        self._login()
        skipped_message = (
            "1 selected device belongs to a disabled organization and was skipped."
        )

        with self.subTest("a mixed selection keeps the active devices"):
            response = self._post_device_action(active_devices + [disabled_device])
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                set(response.context["form"].device_ids),
                {str(device.pk) for device in active_devices},
            )
            self.assertEqual(
                self._messages(response),
                [
                    "The command will run on the 2 devices you selected. "
                    + skipped_message
                ],
            )

        with self.subTest("selecting every device stays system-wide"):
            response = self._post_device_action(
                active_devices + [org2_device, disabled_device], select_across=True
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                self._messages(response),
                ["The command will run on all devices. " + skipped_message],
            )
            self._start_wizard()
            response = self.client.get(self._confirm_url())
            self.assertEqual(
                set(response.context["cl"].queryset), {*active_devices, org2_device}
            )

        with self.subTest("a selection of only disabled devices is refused"):
            response = self._post_device_action([disabled_device])
            self.assertRedirects(response, self.device_changelist_url)
            self.assertEqual(
                self._messages(response),
                ["No devices match the specified criteria. " + skipped_message],
            )

    def test_device_action_permissions_and_scope(self):
        org = self._get_org()
        org2 = self._create_org(name="org2", slug="org2")
        device = self._create_device(organization=org)
        device2 = self._create_device(
            name="device2", mac_address="00:11:22:33:44:02", organization=org2
        )
        device_admin = admin.site.get_model_admin(Device)
        request = RequestFactory().get(self.device_changelist_url)
        action_name = "execute_mass_command_admin_action"

        with self.subTest("the device change permission is required"):
            viewer = self._create_viewer(org)
            request.user = viewer
            self.assertNotIn(action_name, device_admin.get_actions(request))

        with self.subTest("the operator group can use the action"):
            operator = self._create_operator(organizations=[org])
            request.user = operator
            self.assertIn(action_name, device_admin.get_actions(request))

        with self.subTest("the batch command add permission is enforced"):
            viewer.user_permissions.set(
                Permission.objects.filter(
                    codename__in=["view_device", "change_device", "view_batchcommand"]
                )
            )
            self.client.force_login(viewer)
            self.assertEqual(self._post_device_action([device]).status_code, 403)

        with self.subTest("devices of unmanaged organizations are dropped"):
            self.client.force_login(operator)
            response = self._post_execute(devices=self._pk_list([device, device2]))
            form = response.context["form"]
            self.assertEqual(form.device_ids, [str(device.pk)])
            self.assertIn(
                "Some of the selected devices are no longer available.",
                form.errors["__all__"],
            )

        with self.subTest("devices which disappeared are dropped"):
            self._login()
            response = self._post_execute(devices=f"{device.pk},{uuid4()}")
            self.assertEqual(response.context["form"].device_ids, [str(device.pk)])

        with self.subTest("mixed organizations are refused by the form"):
            response = self._post_execute(devices=self._pk_list([device, device2]))
            form = response.context["form"]
            self.assertIsNone(form.fields["organization"].initial)
            self.assertIn(
                "All devices must belong to the same organization",
                " ".join(form.errors["__all__"]),
            )

        with self.subTest("selecting every device is not system wide for operators"):
            multi_operator = self._create_operator(
                organizations=[org, org2], username="multi", email="multi@test.com"
            )
            self.client.force_login(multi_operator)
            response = self._post_device_action([device, device2], select_across=True)
            self.assertRedirects(response, self.device_changelist_url)
            self.assertIn(
                "All devices must belong to the same organization",
                " ".join(self._messages(response)),
            )

        with self.subTest("an operator executes the devices it manages"):
            self.client.force_login(operator)
            wizard = self._start_wizard(devices=self._pk_list([device]))
            self.assertEqual(wizard["device_ids"], [str(device.pk)])
            self.assertEqual(wizard["organization_id"], str(org.pk))
            self.client.get(self._confirm_url())
            response = self._post_confirm(wizard["token"])
            self.assertEqual(response.status_code, 302)
            batch = BatchCommand.objects.get()
            self.assertEqual(batch.organization_id, org.pk)
            self.assertEqual(set(batch.devices.all()), {device})

    def test_changelist_multitenancy(self):
        org = self._get_org()
        org2 = self._create_org(name="org2", slug="org2")
        batch = self._create_batch_command(organization=org)
        batch2 = self._create_batch_command(organization=org2, label="other-label")
        operator = self._create_operator(organizations=[org])
        self.client.force_login(operator)

        with self.subTest("only managed organizations are listed"):
            response = self.client.get(self.changelist_url)
            queryset = response.context["cl"].queryset
            self.assertIn(batch, queryset)
            self.assertNotIn(batch2, queryset)

        with self.subTest("an unmanaged batch cannot be opened"):
            url = reverse(
                f"admin:{self.app_label}_batchcommand_change", args=[batch2.pk]
            )
            self.assertEqual(self.client.get(url).status_code, 302)

        with self.subTest("superusers see every batch"):
            self._login()
            response = self.client.get(self.changelist_url)
            queryset = response.context["cl"].queryset
            self.assertIn(batch, queryset)
            self.assertIn(batch2, queryset)

    def test_changelist_filters_and_search(self):
        org = self._get_org()
        org2 = self._create_org(name="org2", slug="org2")
        group = DeviceGroup.objects.create(name="group1", organization=org)
        device = self._create_device(organization=org, group=group)
        batch = self._create_batch_command(
            organization=org, group=group, devices=[device]
        )
        batch2 = self._create_batch_command(
            organization=org2,
            label="other-label",
            type="reboot",
            input=None,
            status="success",
        )
        self._login()
        cases = (
            ("status", {"status": "success"}, batch2),
            ("type", {"type": "custom"}, batch),
            ("group", {"group_id": str(group.pk)}, batch),
            ("search by label", {"q": "other-label"}, batch2),
            ("search by device name", {"q": device.name}, batch),
            ("search by group name", {"q": "group1"}, batch),
        )
        for name, params, expected in cases:
            with self.subTest(name):
                response = self.client.get(self.changelist_url, params)
                queryset = response.context["cl"].queryset
                self.assertEqual(list(queryset), [expected])

        with self.subTest("combined filters exclude everything"):
            response = self.client.get(
                self.changelist_url, {"status": "success", "type": "custom"}
            )
            self.assertEqual(response.context["cl"].queryset.count(), 0)

        with self.subTest("affected devices is orderable and not duplicated"):
            response = self.client.get(self.changelist_url, {"o": "5"})
            queryset = response.context["cl"].queryset
            self.assertEqual(set(queryset), {batch, batch2})
            self.assertEqual([item._affected_devices for item in queryset], [0, 0])

    def test_changelist_rejects_input_lookups(self):
        org = self._get_org()
        batch = BatchCommand.objects.create(
            organization=org,
            type="change_password",
            input={"password": "S3cretPass", "confirm_password": "S3cretPass"},
            label="pending-password-change",
        )
        self.client.force_login(self._create_operator(organizations=[org]))

        with self.subTest("the pending mass command is listed"):
            response = self.client.get(self.changelist_url)
            self.assertEqual(list(response.context["cl"].queryset), [batch])

        for lookup in (
            "input",
            "input__password",
            "input__password__startswith",
            "input__contains",
        ):
            with self.subTest(lookup=lookup):
                with self.assertLogs(
                    "django.security.DisallowedModelAdminLookup", "ERROR"
                ):
                    response = self.client.get(self.changelist_url, {lookup: "S3c"})
                self.assertEqual(response.status_code, 400)

    def test_changelist_is_read_only(self):
        batch = self._create_batch_command(organization=self._get_org())
        self._login()
        model_admin = BatchCommandAdmin(BatchCommand, admin.site)
        response = self.client.get(self.changelist_url)

        with self.subTest("no bulk actions"):
            self.assertNotIn(
                "delete_selected", model_admin.get_actions(response.wsgi_request)
            )

        with self.subTest("adding and deleting are disabled"):
            self.assertFalse(model_admin.has_add_permission(response.wsgi_request))
            self.assertFalse(
                model_admin.has_delete_permission(response.wsgi_request, batch)
            )

        with self.subTest("no save buttons on the change page"):
            url = reverse(
                f"admin:{self.app_label}_batchcommand_change", args=[batch.pk]
            )
            response = self.client.get(url)
            self.assertFalse(response.context["show_save"])
            self.assertFalse(response.context["show_save_and_continue"])

    def _create_commands(self, batch, devices, **kwargs):
        commands = []
        for device in devices:
            if not hasattr(device, "config"):
                self._create_config(device=device)
            connection = self._create_device_connection(
                device=device,
                credentials=self._create_credentials(
                    name=f"cred-{device.name}", organization=device.organization
                ),
            )
            with patch.object(Command, "_schedule_command"):
                commands.append(
                    self._create_command(
                        device_conn=connection, batch_command=batch, **kwargs
                    )
                )
        return commands

    def test_change_view_pagination_links(self):
        """The links keep the filters of the page and encode hostile keys.

        The keys come from the query string, so a key which contains a
        delimiter must not be able to add a parameter of its own.
        """
        org = self._get_org()
        batch = self._create_batch_command(organization=org)
        devices = [
            self._create_device(
                name=f"page-dev{index}",
                mac_address=f"00:11:22:33:4a:{index:02x}",
                organization=org,
            )
            for index in range(4)
        ]
        self._create_commands(batch, devices)
        self._login()
        url = reverse(f"admin:{self.app_label}_batchcommand_change", args=[batch.pk])
        with patch.object(BatchCommandAdmin, "device_commands_per_page", 3):
            response = self.client.get(f"{url}?status=in-progress&a%26page=9&page=1")
            links = [
                parse_qs(urlparse(unescape(href)).query)
                for href in re.findall(
                    r'<a href="(\?[^"]+)">\s*(?:Previous|Next)',
                    response.content.decode(),
                )
            ]
            self.assertEqual(len(links), 1, msg="only the next link is expected")
            self.assertEqual(links[0]["status"], ["in-progress"])
            self.assertEqual(links[0]["page"], ["2"])
            self.assertEqual(links[0]["a&page"], ["9"])

    def test_change_view_command_rows(self):
        org = self._get_org()
        batch = self._create_batch_command(organization=org)
        devices = [self._create_device(organization=org)] + [
            self._create_device(
                name=f"device{index}",
                mac_address=f"00:11:22:33:44:0{index}",
                organization=org,
            )
            for index in range(1, 4)
        ]
        commands = self._create_commands(batch, devices, output="first\nlast")
        batch.skipped_devices = {
            str(uuid4()): {"name": "skipped-device", "error": "no credentials"}
        }
        batch.skipped_devices.update(
            {
                str(uuid4()): {"name": f"skipped{index}", "error": "no credentials"}
                for index in range(4)
            }
        )
        skipped_names = [skipped["name"] for skipped in batch.skipped_devices.values()]
        batch.save(update_fields=["skipped_devices"])
        self._login()
        url = reverse(f"admin:{self.app_label}_batchcommand_change", args=[batch.pk])
        with patch.object(BatchCommandAdmin, "device_commands_per_page", 3):
            with self.subTest("first page"):
                rows = self.client.get(url).context["commands"]
                self.assertEqual(
                    [row["device_name"] for row in rows],
                    [command.device.name for command in commands[:3]],
                )
                self.assertEqual(rows[0]["output"], "… last")
                self.assertEqual(rows[0]["status_display"], "in progress")
                self.assertFalse(rows[0]["is_skipped"])
                self.assertEqual(
                    rows[0]["modified_display"],
                    format_localized_datetime(commands[0].modified),
                )

            with self.subTest("the rows follow the locale and the time zone"):
                default = self.client.get(url).context["commands"][0]
                with override_settings(
                    LANGUAGE_CODE="it", TIME_ZONE="Pacific/Auckland"
                ):
                    localized = self.client.get(url).context["commands"][0]
                    self.assertEqual(
                        localized["modified_display"],
                        format_localized_datetime(commands[0].modified),
                    )
                self.assertNotEqual(
                    localized["modified_display"], default["modified_display"]
                )

            with self.subTest("skipped devices have no timestamp"):
                rows = self.client.get(url, {"page": 3}).context["commands"]
                self.assertEqual([row["modified_display"] for row in rows], [""] * 3)

            with self.subTest("the page spanning commands and skipped devices"):
                rows = self.client.get(url, {"page": 2}).context["commands"]
                self.assertEqual(
                    [row["is_skipped"] for row in rows], [False, True, True]
                )
                self.assertEqual(
                    [row["device_name"] for row in rows[1:]], skipped_names[:2]
                )

            with self.subTest("a page made of skipped devices only"):
                rows = self.client.get(url, {"page": 3}).context["commands"]
                self.assertEqual([row["is_skipped"] for row in rows], [True] * 3)
                self.assertEqual(
                    [row["device_name"] for row in rows], skipped_names[2:]
                )

            with self.subTest("the unfiltered page does not copy the skipped devices"):
                filters = {
                    "q": "",
                    "status": "",
                    "location_id": "",
                    "group_id": "",
                    "organization_id": "",
                }
                self.assertEqual(
                    batch.filter_skipped_items(filters),
                    batch.skipped_devices.items(),
                )
                filters["q"] = "skipped0"
                self.assertEqual(
                    [
                        skipped["name"]
                        for _pk, skipped in batch.filter_skipped_items(filters)
                    ],
                    ["skipped0"],
                )

            with self.subTest("an unusable page falls back to the first"):
                for page in ("abc", 0, 99):
                    response = self.client.get(url, {"page": page})
                    self.assertEqual(response.context["page_obj"].number, 1)

            with self.subTest("the newest command is last"):
                rows = self.client.get(url, {"page": 2}).context["commands"]
                self.assertEqual(rows[0]["device"], commands[-1].device.pk)

            with self.subTest("the total counts the devices of an all skipped batch"):
                skipped_batch = self._create_batch_command(organization=org)
                skipped_batch.skipped_devices = {
                    str(uuid4()): {"name": f"skipped{index}", "error": "no credentials"}
                    for index in range(2)
                }
                skipped_batch.save(update_fields=["skipped_devices"])
                response = self.client.get(
                    reverse(
                        f"admin:{self.app_label}_batchcommand_change",
                        args=[skipped_batch.pk],
                    )
                )
                self.assertContains(response, "2 devices")
                self.assertNotContains(response, "2 commands")

    def test_change_view_filters(self):
        org = self._get_org()
        org2 = self._create_org(name="org2", slug="org2")
        group = DeviceGroup.objects.create(name="group1", organization=org)
        location = Location.objects.create(
            name="location1", type="indoor", organization=org
        )
        device = self._create_device(organization=org, group=group)
        DeviceLocation.objects.create(content_object=device, location=location)
        batch = self._create_batch_command(organization=org)
        other_group = DeviceGroup.objects.create(name="skipped-group", organization=org)
        skipped_device = self._create_device(
            name="skipped-device",
            mac_address="00:11:22:33:44:88",
            organization=org,
            group=other_group,
        )
        self._create_commands(batch, [device], status="success")
        transferred_group = DeviceGroup.objects.create(
            name="transferred-group", organization=org2
        )
        transferred_location = Location.objects.create(
            name="transferred-location", type="indoor", organization=org2
        )
        transferred_device = self._create_device(
            name="transferred-device",
            mac_address="00:11:22:33:44:89",
            organization=org2,
            group=transferred_group,
        )
        DeviceLocation.objects.create(
            content_object=transferred_device, location=transferred_location
        )
        unrelated_group = DeviceGroup.objects.create(
            name="unrelated-group", organization=org
        )
        unrelated_location = Location.objects.create(
            name="unrelated-location", type="indoor", organization=org
        )
        unrelated_device = self._create_device(
            name="unrelated-device",
            mac_address="00:11:22:33:44:90",
            organization=org,
            group=unrelated_group,
        )
        DeviceLocation.objects.create(
            content_object=unrelated_device, location=unrelated_location
        )
        batch.devices.set([device, skipped_device, transferred_device])
        batch.skipped_devices = {
            str(skipped_device.pk): {
                "name": skipped_device.name,
                "error": "no credentials",
            },
            str(transferred_device.pk): {
                "name": transferred_device.name,
                "error": "moved out of the organization of the mass command",
            },
        }
        batch.save(update_fields=["skipped_devices"])
        self._login()
        url = reverse(f"admin:{self.app_label}_batchcommand_change", args=[batch.pk])

        with self.subTest("search matches commands and skipped devices"):
            rows = self.client.get(url, {"q": device.name}).context["commands"]
            self.assertEqual([row["device_name"] for row in rows], [device.name])
            rows = self.client.get(url, {"q": "skipped"}).context["commands"]
            self.assertEqual([row["device_name"] for row in rows], ["skipped-device"])

        with self.subTest("status skipped hides the commands"):
            rows = self.client.get(url, {"status": "skipped"}).context["commands"]
            self.assertEqual([row["is_skipped"] for row in rows], [True, True])

        with self.subTest("status success hides the skipped devices"):
            rows = self.client.get(url, {"status": "success"}).context["commands"]
            self.assertEqual([row["is_skipped"] for row in rows], [False])

        with self.subTest("the all choice clears the only active filter"):
            specs = self.client.get(url, {"status": "success"}).context["filter_specs"]
            self.assertEqual(specs[0].choices[0]["display"], "All")
            self.assertEqual(specs[0].choices[0]["query_string"], "?")

        with self.subTest("groups of skipped devices are offered as filters"):
            response = self.client.get(url)
            titles = {
                str(spec.title): spec for spec in response.context["filter_specs"]
            }
            displays = [
                str(choice["display"]) for choice in titles["device group"].choices
            ]
            self.assertIn(other_group.name, displays)
            self.assertIn(group.name, displays)

        with self.subTest("filtering by a group keeps only its devices"):
            rows = self.client.get(url, {"group_id": str(other_group.pk)}).context[
                "commands"
            ]
            self.assertEqual([row["device_name"] for row in rows], ["skipped-device"])

        with self.subTest("filtering by location"):
            DeviceLocation.objects.create(
                content_object=skipped_device, location=location
            )
            rows = self.client.get(url, {"location_id": str(location.pk)}).context[
                "commands"
            ]
            self.assertEqual(
                sorted(row["device_name"] for row in rows),
                sorted([device.name, "skipped-device"]),
            )

        with self.subTest("filtering by organization"):
            rows = self.client.get(url, {"organization_id": str(org.pk)}).context[
                "commands"
            ]
            self.assertEqual(
                sorted(row["device_name"] for row in rows),
                sorted([device.name, "skipped-device"]),
            )
            rows = self.client.get(url, {"organization_id": str(org2.pk)}).context[
                "commands"
            ]
            self.assertEqual(
                [row["device_name"] for row in rows], [transferred_device.name]
            )

        operator = self._create_operator(organizations=[org])

        with self.subTest("the organization filter is for superusers only"):
            self.client.force_login(operator)
            response = self.client.get(url)
            titles = [str(spec.title) for spec in response.context["filter_specs"]]
            self.assertNotIn("organization", titles)

        def _filter_specs(target):
            return {
                str(spec.title): [str(choice["display"]) for choice in spec.choices]
                for spec in self.client.get(target).context["filter_specs"]
            }

        with self.subTest("the filters do not offer other organizations"):
            for login in (lambda: self.client.force_login(operator), self._login):
                login()
                specs = _filter_specs(url)
                self.assertNotIn(transferred_group.name, specs["device group"])
                self.assertIn(other_group.name, specs["device group"])
                self.assertNotIn(transferred_location.name, specs["location"])
                self.assertIn(location.name, specs["location"])

        with self.subTest("the filters only offer those of the devices of the batch"):
            specs = _filter_specs(url)
            self.assertNotIn(unrelated_group.name, specs["device group"])
            self.assertNotIn(unrelated_location.name, specs["location"])

        with self.subTest("the filters do not wait for the commands to be created"):
            fresh = self._create_batch_command(organization=org, devices=[device])
            specs = _filter_specs(
                reverse(f"admin:{self.app_label}_batchcommand_change", args=[fresh.pk])
            )
            self.assertIn(group.name, specs["device group"])
            self.assertIn(location.name, specs["location"])
            self.assertNotIn("organization", specs)

        with self.subTest("the target of the batch is not offered as a filter"):
            targeted = self._create_batch_command(
                organization=org, group=group, devices=[device]
            )
            specs = _filter_specs(
                reverse(
                    f"admin:{self.app_label}_batchcommand_change", args=[targeted.pk]
                )
            )
            self.assertNotIn("device group", specs)
            self.assertIn("location", specs)
            targeted = self._create_batch_command(
                organization=org, location=location, devices=[device]
            )
            specs = _filter_specs(
                reverse(
                    f"admin:{self.app_label}_batchcommand_change", args=[targeted.pk]
                )
            )
            self.assertNotIn("location", specs)
            self.assertIn("device group", specs)

        with self.subTest(
            "a system wide batch offers the organizations of its devices"
        ):
            org3 = self._create_org(name="org3", slug="org3")
            system_wide = self._create_batch_command(
                organization=None, devices=[device, transferred_device]
            )
            specs = _filter_specs(
                reverse(
                    f"admin:{self.app_label}_batchcommand_change",
                    args=[system_wide.pk],
                )
            )
            self.assertIn(org.name, specs["organization"])
            self.assertIn(org2.name, specs["organization"])
            self.assertNotIn(org3.name, specs["organization"])
            self.assertIn(transferred_group.name, specs["device group"])
            self.assertIn(transferred_location.name, specs["location"])
            self.assertNotIn(unrelated_group.name, specs["device group"])

        with self.subTest("the search term is not an active filter"):
            response = self.client.get(url, {"q": "anything"})
            self.assertFalse(response.context["has_active_filters"])
            response = self.client.get(url, {"status": "success"})
            self.assertTrue(response.context["has_active_filters"])

    def test_change_view_display_fields(self):
        org = self._get_org()
        org2 = self._create_org(name="org2", slug="org2")
        batch = self._create_batch_command(organization=org)
        model_admin = BatchCommandAdmin(BatchCommand, admin.site)

        with self.subTest("organization display"):
            self.assertEqual(model_admin.organization_display(batch), org.name)
            shared = self._create_batch_command(organization=None, label="shared")
            self.assertEqual(str(model_admin.organization_display(shared)), "All")

        with self.subTest("colored status"):
            self.assertIn(
                f"command-status {batch.status}", model_admin.colored_status(batch)
            )

        with self.subTest("formatted input"):
            self.assertEqual(model_admin.formatted_input(batch), "echo test")
            empty_batch = self._create_batch_command(
                organization=org, label="empty", type="reboot", input=None
            )
            self.assertEqual(model_admin.formatted_input(empty_batch), "-")
            registered_batch = self._create_batch_command(
                organization=org, label="registered"
            )
            registered_batch.input = {"config": "network"}
            self.assertEqual(
                model_admin.formatted_input(registered_batch), "config: network"
            )
            password_batch = self._create_batch_command(
                organization=org,
                label="password",
                type="change_password",
                input={"password": "tester123", "confirm_password": "tester123"},
            )
            self.assertEqual(model_admin.formatted_input(password_batch), "********")

        with self.subTest("affected devices falls back to the model"):
            self.assertEqual(model_admin.affected_devices(batch), 0)
            batch._affected_devices = 7
            self.assertEqual(model_admin.affected_devices(batch), 7)

        with self.subTest("skipped devices rendering"):
            self.assertEqual(model_admin.display_skipped_devices(batch), "-")
            batch.skipped_devices = {
                str(uuid4()): {"name": f"device{index}", "error": "failed"}
                for index in range(12)
            }
            rendered = model_admin.display_skipped_devices(batch)
            self.assertIn("12", rendered)
            self.assertIn("device0: failed", rendered)
            self.assertIn("…", rendered)

        with self.subTest("commands of unmanaged organizations are hidden"):
            device2 = self._create_device(
                name="device-org2",
                mac_address="00:11:22:33:44:77",
                organization=org2,
            )
            self._create_commands(batch, [device2])
            operator = self._create_operator(organizations=[org])
            request = self.client.get(self.changelist_url).wsgi_request
            request.user = operator
            self.assertEqual(model_admin._get_commands(request, batch).count(), 0)

    def test_changelist_filter_classes(self):
        org = self._get_org()
        org2 = self._create_org(name="org2", slug="org2")
        group = DeviceGroup.objects.create(name="group1", organization=org)
        location = Location.objects.create(
            name="location1", type="indoor", organization=org
        )
        group2 = DeviceGroup.objects.create(name="group2", organization=org2)
        location2 = Location.objects.create(
            name="location2", type="indoor", organization=org2
        )
        batch = self._create_batch_command(organization=org, group=group)
        batch2 = self._create_batch_command(
            organization=org2, label="other-label", type="reboot", input=None
        )
        model_admin = BatchCommandAdmin(BatchCommand, admin.site)
        operator = self._create_operator(organizations=[org])
        self.client.force_login(operator)
        request = self.client.get(self.changelist_url).wsgi_request

        with self.subTest("type lookups are limited to the managed organizations"):
            type_filter = TypeFilter(request, {}, BatchCommand, model_admin)
            self.assertEqual(
                type_filter.lookups(request, model_admin),
                list(Command.get_org_allowed_commands(organization_id=org.pk)),
            )

        with self.subTest("type lookups list every type for superusers"):
            self._login()
            admin_request = self.client.get(self.changelist_url).wsgi_request
            type_filter = TypeFilter(admin_request, {}, BatchCommand, model_admin)
            self.assertEqual(
                type_filter.lookups(admin_request, model_admin),
                list(get_command_choices()),
            )

        with self.subTest("type queryset"):
            response = self.client.get(self.changelist_url, {"type": "reboot"})
            self.assertEqual(list(response.context["cl"].queryset), [batch2])
            response = self.client.get(self.changelist_url)
            self.assertEqual(set(response.context["cl"].queryset), {batch, batch2})

        with self.subTest("the parameter names match the change page filters"):
            self.assertEqual(GroupFilter.parameter_name, "group_id")
            self.assertEqual(LocationFilter.parameter_name, "location_id")

        with self.subTest("the filters are on the changelist"):
            self.client.force_login(operator)
            response = self.client.get(self.changelist_url)
            specs = {type(spec) for spec in response.context["cl"].filter_specs}
            self.assertIn(GroupFilter, specs)
            self.assertIn(LocationFilter, specs)

        with self.subTest("related choices are limited to the managed organizations"):
            self._create_administrator(organizations=[org])
            self._test_multitenant_admin(
                url=self._get_autocomplete_view_path(
                    self.app_label, "batchcommand", "group"
                ),
                visible=[group.name],
                hidden=[group2.name],
                administrator=True,
            )
            self._test_multitenant_admin(
                url=self._get_autocomplete_view_path(
                    self.app_label, "batchcommand", "location"
                ),
                visible=[location.name],
                hidden=[location2.name],
                administrator=True,
            )

    def test_wizard_requires_new_review_when_device_starts_deactivating(self):
        org = self._get_org()
        device = self._create_device(organization=org)
        self._login()
        wizard = self._start_wizard(organization=str(org.pk))
        self.client.get(self._confirm_url())
        device.deactivate()
        response = self._post_confirm(wizard["token"])
        self.assertRedirects(response, self._confirm_url(wizard["id"]))
        self.assertIn(
            "The targeted devices changed, please review them again.",
            self._messages(response),
        )
        review = self.client.get(self._confirm_url(wizard["id"]))
        self.assertNotIn(device, review.context["cl"].result_list)
        self.assertEqual(BatchCommand.objects.count(), 0)
