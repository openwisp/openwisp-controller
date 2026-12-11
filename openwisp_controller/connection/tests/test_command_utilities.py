from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from .. import commands
from ..base.models import AbstractCommand


class TestCommandUtilities(TestCase):
    REBOOT_SCHEMA = {"title": "Reboot", "type": "null", "additionalProperties": False}

    def test_get_command_schema(self):
        with self.subTest("Test existing command option"):
            schema = commands.get_command_schema("reboot")
            self.assertEqual(schema, self.REBOOT_SCHEMA)

        with self.subTest("Test non-existing command option"):
            with self.assertRaises(ImproperlyConfigured):
                commands.get_command_schema("restart")

    def test_get_command_callable(self):
        with self.subTest("Test non-existing command option"):
            with self.assertRaises(ImproperlyConfigured):
                commands.get_command_callable("restart")

    def test_register_unregister_command(self):
        command = {
            "label": "New Reboot Command",
            "schema": self.REBOOT_SCHEMA,
            "callable": None,
        }
        with self.subTest("Test registering command"):
            # Test command name is not instance of str
            with self.assertRaises(ImproperlyConfigured):
                commands.register_command([], command)

            # Test command config is not instance of dict
            with self.assertRaises(ImproperlyConfigured):
                commands.register_command("new_command", [])

            # Test expected use case for registering command
            commands.register_command("new_command", command)
            self.assertEqual(
                commands.get_command_schema("new_command"), self.REBOOT_SCHEMA
            )

        with self.subTest("Test re-registering same command"):
            with self.assertRaises(ImproperlyConfigured):
                commands.register_command("new_command", command)

        with self.subTest("Test unregistering command"):
            # Test command name is not instance of str
            with self.assertRaises(ImproperlyConfigured):
                commands.unregister_command([])
            commands.unregister_command("new_command")

        with self.subTest("Test re-unregistering command"):
            with self.assertRaises(ImproperlyConfigured):
                commands.unregister_command("new_command")

        with self.subTest("Test re-unregistering command choice"):
            with self.assertRaises(ImproperlyConfigured):
                commands._unregister_command_choice("new_command")

    def test_get_org_schema_with_uuid_organization_id(self):
        organization_id = uuid4()
        org_schema = {"reboot": {"title": "Organization reboot"}}
        default_schema = {"reboot": {"title": "Default reboot"}}
        with patch.dict(
            commands.ORGANIZATION_COMMAND_SCHEMA,
            {str(organization_id): org_schema, "__all__": default_schema},
            clear=True,
        ):
            with self.subTest("Test UUID organization_id matches the string key"):
                self.assertEqual(
                    AbstractCommand.get_org_schema(organization_id=organization_id),
                    org_schema,
                )

            with self.subTest("Test string organization_id matches the string key"):
                self.assertEqual(
                    AbstractCommand.get_org_schema(
                        organization_id=str(organization_id)
                    ),
                    org_schema,
                )

            with self.subTest("Test unknown organization falls back to __all__"):
                self.assertEqual(
                    AbstractCommand.get_org_schema(organization_id=str(uuid4())),
                    default_schema,
                )
