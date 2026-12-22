from unittest import mock
from uuid import uuid4

import pytest
from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Permission
from django.utils import timezone
from django.utils.module_loading import import_string
from swapper import load_model

from openwisp_controller.connection.tests.utils import CreateCommandMixin

from .. import handlers
from ..channels.consumers import BatchCommandConsumer, CommandConsumer
from ..utils import format_localized_datetime
from .test_models import BaseTestModels

User = get_user_model()
Command = load_model("connection", "Command")
Device = load_model("config", "Device")
BatchCommand = load_model("connection", "BatchCommand")
OrganizationUser = load_model("openwisp_users", "OrganizationUser")


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
class TestCommandsConsumer(BaseTestModels, CreateCommandMixin):
    application = import_string(getattr(settings, "ASGI_APPLICATION"))

    async def _get_communicator(self, admin_client, device_id):
        session_id = admin_client.cookies["sessionid"].value
        communicator = WebsocketCommunicator(
            self.application,
            path=f"ws/controller/device/{device_id}/command",
            headers=[
                (
                    b"cookie",
                    f"sessionid={session_id}".encode("ascii"),
                )
            ],
        )
        connected, subprotocol = await communicator.connect()
        assert connected is True
        return communicator

    async def _create_command(self, device_conn):
        command = Command(
            device_id=device_conn.device_id,
            connection=device_conn,
            type="custom",
            input={"command": "echo test"},
        )
        await database_sync_to_async(command.full_clean)()
        with mock.patch("paramiko.SSHClient.exec_command") as mocked_exec_command:
            mocked_exec_command.return_value = self._exec_command_return_value(
                stdout="test"
            )
            await database_sync_to_async(command.save)()
            await database_sync_to_async(command.refresh_from_db)()
        return command

    def _get_expected_response(self, command):
        return {
            "model": "Command",
            "data": {
                "id": str(command.id),
                "created": timezone.localtime(command.created).isoformat(),
                "modified": timezone.localtime(command.modified).isoformat(),
                "status": command.status,
                "type": "Custom commands",
                "input": command.input_data,
                "output": command.output,
                "device": str(command.device_id),
                "connection": str(command.connection_id),
                "batch_command": None,
            },
        }

    @mock.patch("paramiko.SSHClient.connect")
    async def test_new_command_created(self, mocked_connect, admin_user, admin_client):
        device_conn = await database_sync_to_async(self._create_device_connection)()
        communicator = await self._get_communicator(admin_client, device_conn.device_id)
        command = await self._create_command(device_conn)
        response = await communicator.receive_json_from()
        expected_response = self._get_expected_response(command)
        assert response == expected_response
        await communicator.disconnect()

    @mock.patch("paramiko.SSHClient.connect")
    async def test_multiple_connections_receive_updates_with_redis(
        self, mocked_connect, admin_user, admin_client, settings
    ):
        settings.CHANNEL_LAYERS = {
            "default": {
                "BACKEND": "channels_redis.core.RedisChannelLayer",
                "CONFIG": {
                    "hosts": [("localhost", 6379)],
                },
            },
        }

        device_conn = await database_sync_to_async(self._create_device_connection)()
        communicator1 = await self._get_communicator(
            admin_client, device_conn.device_id
        )
        communicator2 = await self._get_communicator(
            admin_client, device_conn.device_id
        )
        command = await self._create_command(device_conn)
        response1 = await communicator1.receive_json_from()
        response2 = await communicator2.receive_json_from()
        expected_response = self._get_expected_response(command)
        assert response1 == expected_response
        assert response2 == expected_response
        await communicator1.disconnect()
        await communicator2.disconnect()

    async def test_device_moved_to_another_organization(self):
        """The default groups have no permissions in tests without migrations,
        so the device permissions of the operator role are assigned directly.
        """
        org = await database_sync_to_async(self._get_org)()
        org2 = await database_sync_to_async(self._create_org)(name="org2", slug="org2")
        device = await database_sync_to_async(self._create_device)(organization=org)

        def create_manager():
            user = self._create_user(
                username="manager", email="manager@test.com", is_staff=True
            )
            user.user_permissions.set(
                Permission.objects.filter(
                    codename__in=["add_device", "change_device", "delete_device"]
                )
            )
            OrganizationUser.objects.create(user=user, organization=org, is_admin=True)
            return User.objects.get(pk=user.pk)

        manager = await database_sync_to_async(create_manager)()
        communicator = WebsocketCommunicator(
            CommandConsumer.as_asgi(), f"ws/controller/device/{device.pk}/command"
        )
        communicator.scope["url_route"] = {"kwargs": {"pk": str(device.pk)}}
        communicator.scope["user"] = manager
        connected, _ = await communicator.connect()
        assert connected is True
        device.organization = org2
        await database_sync_to_async(device.save)(update_fields=["organization"])
        await get_channel_layer().group_send(
            f"config.device-{device.pk}",
            {"type": "send.update", "model": "Command", "data": {}},
        )
        assert await communicator.receive_output() == {"type": "websocket.close"}

    async def test_access_revoked(self, client):
        """The default groups have no permissions in tests without migrations,
        so the device permissions of the operator role are assigned directly.
        """
        org = await database_sync_to_async(self._get_org)()
        device = await database_sync_to_async(self._create_device)(organization=org)
        device_perm_codenames = ["add_device", "change_device", "delete_device"]
        update_event = {"type": "send.update", "model": "Command", "data": {}}

        def create_manager():
            user = self._create_user(
                username="revoked-manager",
                email="revoked-manager@test.com",
                is_staff=True,
            )
            user.user_permissions.set(
                Permission.objects.filter(
                    content_type__app_label=Device._meta.app_label,
                    codename__in=device_perm_codenames,
                )
            )
            OrganizationUser.objects.create(user=user, organization=org, is_admin=True)
            return User.objects.get(pk=user.pk)

        async def connect_user(user_pk):
            communicator = WebsocketCommunicator(
                CommandConsumer.as_asgi(), f"ws/controller/device/{device.pk}/command"
            )
            communicator.scope["url_route"] = {"kwargs": {"pk": str(device.pk)}}
            communicator.scope["user"] = await database_sync_to_async(User.objects.get)(
                pk=user_pk
            )
            connected, _ = await communicator.connect()
            assert connected is True
            return communicator

        async def send_update():
            await get_channel_layer().group_send(
                f"config.device-{device.pk}", update_event
            )

        async def assert_update_closes(communicator, reason):
            await send_update()
            assert await communicator.receive_output() == {
                "type": "websocket.close"
            }, f"Expected websocket to close after {reason}"
            await communicator.disconnect()

        manager = await database_sync_to_async(create_manager)()
        await database_sync_to_async(client.force_login)(manager)
        communicator = await self._get_communicator(client, device.pk)
        await send_update()
        assert await communicator.receive_json_from() == {
            "model": "Command",
            "data": {},
        }
        await database_sync_to_async(User.objects.filter(pk=manager.pk).update)(
            is_staff=False
        )
        await assert_update_closes(communicator, "revoking staff status")
        await database_sync_to_async(User.objects.filter(pk=manager.pk).update)(
            is_staff=True
        )
        communicator = await connect_user(manager.pk)
        delete_perm = await database_sync_to_async(Permission.objects.get)(
            content_type__app_label=Device._meta.app_label,
            codename="delete_device",
        )
        await database_sync_to_async(manager.user_permissions.remove)(delete_perm)
        await assert_update_closes(communicator, "revoking device permission")
        await database_sync_to_async(manager.user_permissions.add)(delete_perm)
        communicator = await connect_user(manager.pk)
        await database_sync_to_async(
            OrganizationUser.objects.filter(user=manager, organization=org).delete
        )()
        await assert_update_closes(communicator, "revoking organization membership")
        await database_sync_to_async(User.objects.filter(pk=manager.pk).update)(
            is_superuser=True
        )
        communicator = await connect_user(manager.pk)
        await database_sync_to_async(User.objects.filter(pk=manager.pk).update)(
            is_superuser=False
        )
        await assert_update_closes(communicator, "revoking superuser status")
        await database_sync_to_async(OrganizationUser.objects.create)(
            user=manager, organization=org, is_admin=True
        )
        communicator = await connect_user(manager.pk)
        await database_sync_to_async(User.objects.filter(pk=manager.pk).update)(
            is_active=False
        )
        await assert_update_closes(communicator, "deactivating user")
        await database_sync_to_async(User.objects.filter(pk=manager.pk).update)(
            is_active=True
        )
        communicator = await connect_user(manager.pk)
        await database_sync_to_async(User.objects.filter(pk=manager.pk).delete)()
        await assert_update_closes(communicator, "deleting user")


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
class TestBatchCommandConsumer(BaseTestModels, CreateCommandMixin):
    application = import_string(getattr(settings, "ASGI_APPLICATION"))
    path = "ws/controller/batch-command"

    async def _connect(self, pk, user=None):
        communicator = WebsocketCommunicator(
            BatchCommandConsumer.as_asgi(), f"{self.path}/{pk}"
        )
        communicator.scope["url_route"] = {"kwargs": {"pk": str(pk)}}
        if user is not None:
            communicator.scope["user"] = user
        connected, _ = await communicator.connect()
        return communicator, connected

    @database_sync_to_async
    def _create_batch(self, organization=None, **kwargs):
        return self._create_batch_command(organization=organization, **kwargs)

    @database_sync_to_async
    def _create_staff(self, username, org=None, codenames=(), is_staff=True):
        """Creates a user with only the given permissions.

        No default group grants these partial permission sets.
        """
        user = self._create_user(
            username=username, email=f"{username}@test.com", is_staff=is_staff
        )
        user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
        if org is not None:
            OrganizationUser.objects.create(user=user, organization=org, is_admin=True)
        return User.objects.get(pk=user.pk)

    @database_sync_to_async
    def _set_skipped(self, batch, count):
        batch.skipped_devices = {
            str(uuid4()): {"name": f"skipped{index}", "error": f"error {index}"}
            for index in range(count)
        }
        batch.save(update_fields=["skipped_devices"])
        batch.refresh_from_db(fields=["skipped_devices"])
        return batch.skipped_devices

    async def test_batch_command_consumer_authorization(self, admin_user, admin_client):
        async def connect_through_route(batch):
            session_id = admin_client.cookies["sessionid"].value
            communicator = WebsocketCommunicator(
                self.application,
                path=f"{self.path}/{batch.pk}",
                headers=[(b"cookie", f"sessionid={session_id}".encode("ascii"))],
            )
            connected, _ = await communicator.connect()
            return communicator, connected

        org = await database_sync_to_async(self._get_org)()
        org2 = await database_sync_to_async(self._create_org)(name="org2", slug="org2")
        batch = await self._create_batch(organization=org)
        communicator, connected = await connect_through_route(batch)
        assert connected is True
        await communicator.disconnect()
        communicator, connected = await self._connect(batch.pk)
        assert connected is False
        communicator, connected = await self._connect(batch.pk, AnonymousUser())
        assert connected is False
        communicator, connected = await self._connect(batch.pk, admin_user)
        assert connected is True
        await communicator.disconnect()
        manager = await self._create_staff(
            "manager", org=org, codenames=["view_batchcommand", "add_batchcommand"]
        )
        communicator, connected = await self._connect(batch.pk, manager)
        assert connected is True
        await communicator.disconnect()
        add_only = await self._create_staff(
            "add-only", org=org, codenames=["add_batchcommand"]
        )
        communicator, connected = await self._connect(batch.pk, add_only)
        assert connected is False
        outsider = await self._create_staff(
            "outsider", org=org2, codenames=["view_batchcommand"]
        )
        communicator, connected = await self._connect(batch.pk, outsider)
        assert connected is False
        non_staff = await self._create_staff(
            "non-staff", org=org, codenames=["view_batchcommand"], is_staff=False
        )
        communicator, connected = await self._connect(batch.pk, non_staff)
        assert connected is False
        # a batch without an organization spans every organization
        shared_batch = await self._create_batch(organization=None)
        communicator, connected = await self._connect(shared_batch.pk, manager)
        assert connected is False
        communicator, connected = await self._connect(shared_batch.pk, admin_user)
        assert connected is True
        await communicator.disconnect()
        communicator, connected = await self._connect(uuid4(), manager)
        assert connected is False
        # disconnecting a rejected connection does not fail
        await communicator.disconnect()

    @mock.patch("paramiko.SSHClient.connect")
    async def test_batch_command_consumer_current_state(
        self, mocked_connect, admin_user
    ):
        org = await database_sync_to_async(self._get_org)()
        device_conn = await database_sync_to_async(self._create_device_connection)()
        batch = await self._create_batch(organization=org)
        with mock.patch.object(Command, "_schedule_command"):
            command = await database_sync_to_async(Command.objects.create)(
                batch_command=batch,
                device=device_conn.device,
                connection=device_conn,
                type="custom",
                input={"command": "echo test"},
                status="success",
                output="line one\nline two",
            )
        skipped_pks = list(await self._set_skipped(batch, 3))
        await database_sync_to_async(batch.refresh_from_db)()
        communicator, connected = await self._connect(batch.pk, admin_user)
        assert connected is True
        with mock.patch.object(BatchCommandConsumer, "per_page", 2):
            await communicator.send_json_to(
                {"type": "request_current_state", "page": 1}
            )
            page1 = await communicator.receive_json_from()
            assert page1["type"] == "batch_state"
            assert page1["total_rows"] == 4
            batch_status = page1["batch_status"]
            assert batch_status["status"] == batch.status
            assert "status_display" not in batch_status
            assert batch_status["affected_devices"] == 1
            assert batch_status["skipped_count"] == 3
            assert [row["device"] for row in batch_status["skipped_preview"]] == (
                skipped_pks
            )
            assert "skipped_devices" not in batch_status
            assert [row["device"] for row in page1["commands"]] == [
                str(command.device_id),
                skipped_pks[0],
            ]
            command_row = page1["commands"][0]
            assert command_row["device_name"] == device_conn.device.name
            assert command_row["status"] == command.status
            assert "status_display" not in command_row
            assert command_row["output"] == "… line two"
            assert (
                command_row["modified"]
                == timezone.localtime(command.modified).isoformat()
            )
            assert command_row["modified_display"] == format_localized_datetime(
                command.modified
            )
            assert "input" not in command_row
            await communicator.send_json_to(
                {"type": "request_current_state", "page": 2}
            )
            page2 = await communicator.receive_json_from()
            assert [row["device"] for row in page2["commands"]] == skipped_pks[1:]
            assert all(row["is_skipped"] for row in page2["commands"])
            await communicator.send_json_to(
                {"type": "request_current_state", "page": 3}
            )
            clamped_page = await communicator.receive_json_from()
            assert clamped_page["page"] == 2
            assert clamped_page["commands"] == page2["commands"]
            await communicator.send_json_to(
                {
                    "type": "request_current_state",
                    "page": 1,
                    "filters": {"group_id": str(uuid4())},
                }
            )
            filtered = await communicator.receive_json_from()
            assert filtered["total_rows"] == 0
            assert filtered["commands"] == []
            for field_name in ("group_id", "location_id", "organization_id"):
                await communicator.send_json_to(
                    {
                        "type": "request_current_state",
                        "page": 1,
                        "filters": {field_name: "not-a-uuid"},
                    }
                )
                response = await communicator.receive_json_from()
                assert response["commands"] == page1["commands"]
            for value in ([1], "abc", 7):
                await communicator.send_json_to(
                    {"type": "request_current_state", "page": 1, "filters": value}
                )
                response = await communicator.receive_json_from()
                assert response["type"] == "batch_state"
                assert response["total_rows"] == page1["total_rows"]
            for page in (0, -1, "abc", None):
                await communicator.send_json_to(
                    {"type": "request_current_state", "page": page}
                )
                response = await communicator.receive_json_from()
                assert response["page"] == 1
                assert response["commands"] == page1["commands"]
            await communicator.send_json_to(
                {"type": "request_current_state", "page": 99}
            )
            clamped = await communicator.receive_json_from()
            assert clamped["page"] == 2
            assert clamped["commands"] == page2["commands"]
        await communicator.disconnect()
        communicator, connected = await self._connect(batch.pk, admin_user)
        assert connected is True
        await communicator.send_json_to({"type": "request_current_state"})
        response = await communicator.receive_json_from()
        assert response["total_rows"] == 4
        assert [row["device"] for row in response["commands"]] == [
            str(command.device_id)
        ] + skipped_pks
        # a batch deleted after the connection was accepted is not answered
        await database_sync_to_async(BatchCommand.objects.filter(pk=batch.pk).delete)()
        await communicator.send_json_to({"type": "request_current_state"})
        assert await communicator.receive_nothing() is True
        await communicator.disconnect()

    async def test_batch_command_consumer_access_revoked(self, admin_user):
        org = await database_sync_to_async(self._get_org)()
        batch = await self._create_batch(organization=org)

        def push_batch_status():
            batch.status = "in-progress"
            batch.save(update_fields=["status"])

        manager = await self._create_staff(
            "revoked-manager", org=org, codenames=["view_batchcommand"]
        )

        communicator, connected = await self._connect(batch.pk, manager)
        assert connected is True
        await database_sync_to_async(manager.user_permissions.clear)()
        await communicator.send_json_to({"type": "request_current_state", "page": 1})
        assert await communicator.receive_output() == {"type": "websocket.close"}
        await communicator.disconnect()

        await database_sync_to_async(manager.user_permissions.set)(
            await database_sync_to_async(list)(
                Permission.objects.filter(codename="view_batchcommand")
            )
        )
        communicator, connected = await self._connect(batch.pk, manager)
        assert connected is True
        await database_sync_to_async(
            OrganizationUser.objects.filter(user=manager, organization=org).delete
        )()
        await database_sync_to_async(push_batch_status)()
        assert await communicator.receive_output() == {"type": "websocket.close"}
        await communicator.disconnect()

    async def test_batch_command_consumer_invalid_messages(self, admin_user):
        org = await database_sync_to_async(self._get_org)()
        batch = await self._create_batch(organization=org)
        communicator, connected = await self._connect(batch.pk, admin_user)
        assert connected is True
        with mock.patch(
            "openwisp_controller.connection.channels.consumers.logger"
        ) as logger:
            for message in ("not json", "[]", '"string"', "null"):
                await communicator.send_to(text_data=message)
                assert await communicator.receive_nothing() is True
            for message in ({"type": "unknown"}, {}):
                await communicator.send_json_to(message)
                assert await communicator.receive_nothing() is True
            await communicator.send_to(bytes_data=b"\x00\x01")
            assert await communicator.receive_nothing() is True
            assert logger.warning.call_count == 7
        await communicator.disconnect()

    @mock.patch("paramiko.SSHClient.connect")
    async def test_batch_command_consumer_device_transferred_to_another_org(
        self, mocked_connect, admin_user
    ):
        org = await database_sync_to_async(self._get_org)()
        org2 = await database_sync_to_async(self._create_org)(name="org2", slug="org2")
        device_conn = await database_sync_to_async(self._create_device_connection)()
        batch = await self._create_batch(organization=org)
        with mock.patch.object(Command, "_schedule_command"):
            command = await database_sync_to_async(Command.objects.create)(
                batch_command=batch,
                device=device_conn.device,
                connection=device_conn,
                type="custom",
                input={"command": "echo test"},
                status="success",
                output="secret output",
            )
        # the device is moved to another organization after its command
        await database_sync_to_async(
            Device.objects.filter(pk=device_conn.device_id).update
        )(organization=org2, name="moved-to-org2")
        manager = await self._create_staff(
            "transfer-manager", org=org, codenames=["view_batchcommand"]
        )

        manager_socket, connected = await self._connect(batch.pk, manager)
        assert connected is True
        await manager_socket.send_json_to({"type": "request_current_state", "page": 1})
        state = await manager_socket.receive_json_from()
        assert state["commands"] == []
        assert state["total_rows"] == 0

        admin_socket, connected = await self._connect(batch.pk, admin_user)
        assert connected is True
        await admin_socket.send_json_to({"type": "request_current_state", "page": 1})
        state = await admin_socket.receive_json_from()
        assert [row["device"] for row in state["commands"]] == [str(command.device_id)]
        assert state["total_rows"] == 1

        # the task reloads the command, so its device is read after the transfer
        command = await database_sync_to_async(Command.objects.get)(pk=command.pk)
        command.status = "failed"
        await database_sync_to_async(command.save)()
        update = await admin_socket.receive_json_from()
        assert update["type"] == "command_update"
        assert update["status"] == "failed"
        assert "device_organization" not in update
        received = []
        while not await manager_socket.receive_nothing():
            received.append(await manager_socket.receive_json_from())
        assert [row for row in received if row.get("type") == "command_update"] == []
        await manager_socket.disconnect()
        await admin_socket.disconnect()

    @mock.patch("paramiko.SSHClient.connect")
    async def test_batch_command_consumer_updates(self, mocked_connect, admin_user):
        async def drain(communicator):
            while not await communicator.receive_nothing():
                await communicator.receive_json_from()

        async def receive_until(communicator, message_type, limit=4):
            for _ in range(limit):
                message = await communicator.receive_json_from()
                if message.get("type") == message_type:
                    return message
            raise AssertionError(f"{message_type} was never received")

        org = await database_sync_to_async(self._get_org)()
        device_conn = await database_sync_to_async(self._create_device_connection)()
        batch = await self._create_batch(organization=org)
        other_batch = await self._create_batch(organization=org, label="other")
        communicator, connected = await self._connect(batch.pk, admin_user)
        assert connected is True
        other, other_connected = await self._connect(other_batch.pk, admin_user)
        assert other_connected is True
        watcher, watcher_connected = await self._connect(batch.pk, admin_user)
        assert watcher_connected is True
        with mock.patch.object(Command, "_schedule_command"):
            command = await database_sync_to_async(Command.objects.create)(
                batch_command=batch,
                device=device_conn.device,
                connection=device_conn,
                type="custom",
                input={"command": "echo test"},
            )
        created = await receive_until(communicator, "command_update")
        assert created["id"] == str(command.pk)
        assert created["status"] == command.status
        assert "status_display" not in created
        assert created["modified"] == timezone.localtime(command.modified).isoformat()
        assert created["index"] == 0
        assert created["affected_devices"] == 1
        assert created["total_rows"] == 1
        assert created["device_name"] == device_conn.device.name
        assert "input" not in created
        assert await receive_until(watcher, "command_update") == created
        assert await communicator.receive_nothing() is True
        command.status = "success"
        command.output = "done"
        await database_sync_to_async(command.save)()
        updated = await receive_until(communicator, "command_update")
        assert updated["status"] == "success"
        assert updated["output"] == "done"
        assert "index" not in updated
        await drain(communicator)
        skipped = await self._set_skipped(batch, 2)
        status = await receive_until(communicator, "batch_status")
        assert status["skipped_count"] == 2
        assert [row["device_name"] for row in status["skipped_preview"]] == [
            row["name"] for row in skipped.values()
        ]
        assert status["affected_devices"] == 1
        assert status["total_rows"] == 3
        # updates are namespaced per batch
        assert await other.receive_nothing() is True
        with mock.patch.object(
            handlers.layers, "get_channel_layer", side_effect=RuntimeError("no layer")
        ), mock.patch.object(handlers, "logger") as logger, mock.patch.object(
            Command, "_schedule_command"
        ):
            await database_sync_to_async(Command.objects.create)(
                batch_command=batch,
                device=device_conn.device,
                connection=device_conn,
                type="custom",
                input={"command": "echo test"},
            )
            logger.exception.assert_called_once()
        assert await database_sync_to_async(batch.batch_commands.count)() == 2
        await communicator.disconnect()
        await watcher.disconnect()
        await other.disconnect()
