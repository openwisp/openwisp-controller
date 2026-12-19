from unittest.mock import DEFAULT, patch

from celery import chain
from celery.exceptions import SoftTimeLimitExceeded
from django.db import connection
from django.db.models import QuerySet
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from swapper import load_model

from .. import tasks
from .utils import CreateConfigMixin, Device

Organization = load_model("openwisp_users", "Organization")


class TestHandlers(CreateConfigMixin, TransactionTestCase):
    @patch("openwisp_controller.config.handlers.chain")
    def test_organization_disabled_handler(self, mocked_chain):
        with self.subTest("Test task not executed on creating active orgs"):
            org = self._create_org()
            mocked_chain.assert_not_called()

        with self.subTest("Test task executed on changing active to inactive org"):
            observed = {}

            def _record_db_state(*args, **kwargs):
                observed["is_active"] = (
                    Organization.objects.only("is_active").get(pk=org.pk).is_active
                )
                return DEFAULT

            mocked_chain.side_effect = _record_db_state
            org.is_active = False
            org.save()
            mocked_chain.assert_called_once_with(
                tasks.deactivate_organization_devices.s(str(org.id)),
                tasks.invalidate_controller_views_cache.si(str(org.id)),
            )
            mocked_chain.return_value.delay.assert_called_once()
            # Dispatch happens only after the is_active write has committed.
            self.assertEqual(observed["is_active"], False)
            mocked_chain.side_effect = None

        mocked_chain.reset_mock()
        with self.subTest("Test task not executed on saving inactive org"):
            org.name = "Changed named"
            org.save()
            mocked_chain.assert_not_called()

        with self.subTest("Test task not executed on creating inactive org"):
            self._create_org(is_active=False, name="inactive", slug="inactive")
            mocked_chain.assert_not_called()

        with self.subTest("Test task not executed on changing inactive to active org"):
            org.is_active = True
            org.save()
            mocked_chain.assert_not_called()

    @patch("openwisp_controller.config.handlers.chain")
    def test_deactivate_organization_devices(self, mocked_chain):
        org = self._create_org()
        device = self._create_device(organization=org)
        config = self._create_config(device=device)
        device = config.device

        with self.subTest("Devices are deactivated when org gets disabled"):
            org.is_active = False
            org.save()
            device.refresh_from_db()
            self.assertEqual(device.is_deactivated(), False)
            tasks.deactivate_organization_devices(org.id)
            device.refresh_from_db()
            config.refresh_from_db()
            self.assertEqual(device._is_deactivated, True)
            self.assertIn(config.status, ("deactivating", "deactivated"))

        with self.subTest("Re-enabling org does not reactivate devices"):
            org.is_active = True
            org.save()
            device.refresh_from_db()
            self.assertEqual(device._is_deactivated, True)

        with self.subTest("Stale disable task leaves newly registered devices active"):
            new_device = self._create_device(
                organization=org, name="new-device", mac_address="00:11:22:33:44:02"
            )
            new_config = self._create_config(device=new_device)
            initial_status = new_config.status
            tasks.deactivate_organization_devices(org.id)
            new_device.refresh_from_db()
            new_config.refresh_from_db()
            self.assertEqual(new_device.is_deactivated(), False)
            self.assertEqual(new_config.status, initial_status)

    def test_deactivate_organization_devices_partial_failure(self):
        org = self._create_org()
        failing_device = self._create_device(
            organization=org, name="failing-device", mac_address="00:11:22:33:44:01"
        )
        self._create_config(device=failing_device)
        ok_device = self._create_device(
            organization=org, name="ok-device", mac_address="00:11:22:33:44:02"
        )
        self._create_config(device=ok_device)
        with patch("openwisp_controller.config.handlers.chain"):
            org.is_active = False
            org.save()
        original_deactivate = Device.deactivate

        def _deactivate_side_effect(self, *args, **kwargs):
            if self.pk == failing_device.pk:
                raise Exception("Simulated deactivation failure")
            return original_deactivate(self, *args, **kwargs)

        with patch.object(tasks, "logger") as mocked_logger:
            with patch.object(
                Device,
                "deactivate",
                autospec=True,
                side_effect=_deactivate_side_effect,
            ):
                tasks.deactivate_organization_devices(org.id)
        mocked_logger.exception.assert_called_once_with(
            "Failed to deactivate device %s while disabling organization %s",
            failing_device.pk,
            org.id,
        )
        ok_device.refresh_from_db()
        self.assertEqual(ok_device._is_deactivated, True)

    @patch("openwisp_controller.config.handlers.chain")
    def test_deactivate_organization_devices_loads_organization_once(
        self, mocked_chain
    ):
        org = self._create_org()
        first_device = self._create_device(
            organization=org, name="first-device", mac_address="00:11:22:33:44:01"
        )
        second_device = self._create_device(
            organization=org, name="second-device", mac_address="00:11:22:33:44:02"
        )
        self._create_config(device=first_device)
        self._create_config(device=second_device)
        org.is_active = False
        org.save(update_fields=["is_active"])
        mocked_chain.assert_called_once()
        with CaptureQueriesContext(connection) as queries:
            tasks.deactivate_organization_devices(org.id)
        organization_queries = [
            query["sql"]
            for query in queries
            if f"FROM {connection.ops.quote_name(Organization._meta.db_table)}"
            in query["sql"]
        ]
        self.assertEqual(organization_queries, [])
        first_device.refresh_from_db()
        second_device.refresh_from_db()
        self.assertEqual(first_device.is_deactivated(), True)
        self.assertEqual(second_device.is_deactivated(), True)

    @patch("openwisp_controller.config.handlers.chain")
    def test_deactivation_locks_device_inside_transaction(self, mocked_chain):
        device = self._create_device()
        organization = device.organization
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        select_for_update = QuerySet.select_for_update

        def lock_device(queryset, **kwargs):
            self.assertEqual(connection.in_atomic_block, True)
            return select_for_update(queryset, **kwargs)

        with patch.object(
            QuerySet, "select_for_update", autospec=True, side_effect=lock_device
        ) as lock:
            tasks.deactivate_organization_devices(organization.pk)
        lock.assert_called_once_with(lock.call_args.args[0], of=("self",))
        self.assertEqual(lock.call_args.args[0].model, Device)

    @patch("openwisp_controller.config.handlers.chain")
    def test_deactivation_chain_replay_invalidates_caches(self, mocked_chain):
        device = self._create_device()
        self._create_config(device=device)
        organization = device.organization
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        workflow = chain(
            tasks.deactivate_organization_devices.s(str(organization.pk)),
            tasks.invalidate_controller_views_cache.si(str(organization.pk)),
        )
        deactivate = Device.deactivate
        with (
            patch.object(
                Device, "deactivate", autospec=True, side_effect=deactivate
            ) as deactivation,
            patch.object(tasks.invalidate_controller_views_cache, "run") as invalidate,
        ):
            workflow.apply(throw=True).get()
            workflow.apply(throw=True).get()
        self.assertEqual(deactivation.call_count, 1)
        self.assertEqual(invalidate.call_count, 2)
        invalidate.assert_called_with(str(organization.pk))
        self.assertEqual(tasks.deactivate_organization_devices.acks_late, True)
        self.assertEqual(
            tasks.deactivate_organization_devices.reject_on_worker_lost, True
        )

    @patch("openwisp_controller.config.handlers.chain")
    def test_deactivation_preserves_changes_to_pending_devices(self, mocked_chain):
        first_device = self._create_device()
        second_device = self._create_device(
            name="pending", mac_address="00:11:22:33:44:02"
        )
        self._create_config(device=first_device)
        self._create_config(device=second_device)
        organization = first_device.organization
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        deactivate = Device.deactivate

        def update_pending_device(device):
            if device.pk == first_device.pk:
                Device.objects.filter(pk=second_device.pk).update(last_ip="192.0.2.10")
            return deactivate(device)

        with patch.object(
            Device, "deactivate", autospec=True, side_effect=update_pending_device
        ):
            tasks.deactivate_organization_devices(organization.pk)
        second_device.refresh_from_db()
        self.assertEqual(second_device.last_ip, "192.0.2.10")
        self.assertEqual(second_device.is_deactivated(), True)

    @patch("openwisp_controller.config.handlers.chain")
    def test_deactivation_rechecks_devices_processed_by_another_run(self, mocked_chain):
        first_device = self._create_device()
        second_device = self._create_device(
            name="pending", mac_address="00:11:22:33:44:02"
        )
        self._create_config(device=first_device)
        self._create_config(device=second_device)
        organization = first_device.organization
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        deactivate = Device.deactivate

        def run_again_after_first_device(device):
            result = deactivate(device)
            if device.pk == first_device.pk:
                tasks.deactivate_organization_devices(organization.pk)
            return result

        with patch.object(
            Device,
            "deactivate",
            autospec=True,
            side_effect=run_again_after_first_device,
        ) as mocked_deactivate:
            tasks.deactivate_organization_devices(organization.pk)
        self.assertEqual(mocked_deactivate.call_count, 2)

    @patch("openwisp_controller.config.handlers.chain")
    def test_deactivation_skips_deleted_pending_device(self, mocked_chain):
        first_device = self._create_device()
        second_device = self._create_device(
            name="pending", mac_address="00:11:22:33:44:02"
        )
        organization = first_device.organization
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        deactivate = Device.deactivate

        def delete_pending_device(device):
            if device.pk == first_device.pk:
                second_device.delete(check_deactivated=False)
            return deactivate(device)

        with patch.object(
            Device, "deactivate", autospec=True, side_effect=delete_pending_device
        ):
            tasks.deactivate_organization_devices(organization.pk)
        self.assertEqual(Device.objects.filter(pk=second_device.pk).exists(), False)

    @patch("openwisp_controller.config.handlers.chain")
    def test_deactivation_timeout_rolls_back_device_and_allows_resume(
        self, mocked_chain
    ):
        first_device = self._create_device()
        second_device = self._create_device(
            name="interrupted", mac_address="00:11:22:33:44:02"
        )
        self._create_config(device=first_device)
        second_config = self._create_config(device=second_device)
        original_config = second_config.config
        organization = first_device.organization
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        deactivate = Device.deactivate

        def interrupt_second_device(device):
            deactivate(device)
            if device.pk == second_device.pk:
                raise SoftTimeLimitExceeded()

        with patch.object(
            Device, "deactivate", autospec=True, side_effect=interrupt_second_device
        ):
            with self.assertRaises(SoftTimeLimitExceeded):
                tasks.deactivate_organization_devices(organization.pk)
        first_device.refresh_from_db()
        second_device.refresh_from_db()
        second_config.refresh_from_db()
        self.assertEqual(first_device.is_deactivated(), True)
        self.assertEqual(second_device.is_deactivated(), False)
        self.assertEqual(second_config.config, original_config)
        with patch.object(
            Device, "deactivate", autospec=True, side_effect=deactivate
        ) as mocked_deactivate:
            tasks.deactivate_organization_devices(organization.pk)
        self.assertEqual(mocked_deactivate.call_count, 1)
        second_device.refresh_from_db()
        self.assertEqual(second_device.is_deactivated(), True)
