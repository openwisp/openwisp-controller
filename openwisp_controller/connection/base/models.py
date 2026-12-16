import logging
from itertools import islice
from uuid import UUID

import jsonschema
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DatabaseError, models, transaction
from django.db.models import JSONField
from django.db.models.signals import post_save
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.module_loading import import_string
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from jsonschema.exceptions import ValidationError as SchemaError
from swapper import get_model_name, load_model

from openwisp_controller.config.base.base import BaseModel
from openwisp_users.mixins import ValidateOrgMixin
from openwisp_utils.base import TimeStampedEditableModel

from ...base import ShareableOrgMixinUniqueName
from .. import settings as app_settings
from ..commands import (
    COMMAND_CHOICES,
    DEFAULT_COMMANDS,
    ORGANIZATION_COMMAND_SCHEMA,
    ORGANIZATION_ENABLED_COMMANDS,
    get_command_callable,
    get_command_choices,
    get_command_schema,
)
from ..exceptions import NoWorkingDeviceConnectionError
from ..signals import is_working_changed
from ..tasks import (
    auto_add_credentials_to_devices,
    launch_batch_command,
    launch_command,
)

logger = logging.getLogger(__name__)


def _save_without_resurrecting(instance, update_fields=None):
    """
    Save an existing object without recreating it if its row was deleted by a
    concurrent task. Plain save() may fall back to INSERT when UPDATE affects no
    rows, so use force_update=True and ignore only the missing-row case.
    """
    if instance._state.adding:
        instance.save()
        return
    save_kwargs = {"force_update": True}
    if update_fields is not None:
        save_kwargs["update_fields"] = update_fields
    try:
        instance.save(**save_kwargs)
    except DatabaseError:
        if instance._meta.model.objects.filter(pk=instance.pk).exists():
            logger.error(
                "Failed to persist %s %s", type(instance).__name__, instance.pk
            )
            raise


class ConnectorMixin(object):
    _connector_field = "connector"

    def clean(self):
        # Validate the connector field here to avoid ImportError in case that
        # it is not valid (eg. it is an empty string because the user has forgotten
        # to pick up one from the choices). The field value is validated in a later
        # stage anyways. We are returning {} to avoid showing a duplicate error
        # message for the field
        if not self._get_connector():
            raise ValidationError({})
        self._validate_connector_schema()

    def _get_connector(self):
        try:
            if not getattr(
                import_string(self.credentials.connector), "has_update_strategy"
            ):
                return self.credentials.connector
        except AttributeError:
            pass
        return getattr(self, self._connector_field)

    def _validate_connector_schema(self):
        try:
            self.connector_class.validate(self.get_params())
        except SchemaError as e:
            raise ValidationError({"params": e.message})

    def get_params(self):
        return self.params

    def get_addresses(self):
        return []

    @cached_property
    def connector_class(self):
        connector = self._get_connector()
        return import_string(connector)

    @cached_property
    def connector_instance(self):
        return self.connector_class(
            params=self.get_params(), addresses=self.get_addresses()
        )


class AbstractCredentials(ConnectorMixin, ShareableOrgMixinUniqueName, BaseModel):
    """
    Credentials for access
    """

    # Controls the number of objects which can be stored in memory
    # before committing them to database during bulk auto add operation.
    chunk_size = 1000

    connector = models.CharField(
        _("connection type"),
        choices=app_settings.CONNECTORS,
        max_length=128,
        db_index=True,
    )
    params = JSONField(
        _("parameters"),
        default=dict,
        help_text=_("global connection parameters"),
        encoder=DjangoJSONEncoder,
    )
    auto_add = models.BooleanField(
        _("auto add"),
        default=False,
        help_text=_(
            "automatically add these credentials "
            "to the devices of this organization; "
            "if no organization is specified will "
            "be added to all the new devices"
        ),
    )

    class Meta:
        verbose_name = _("Access credentials")
        verbose_name_plural = verbose_name
        unique_together = ("name", "organization")
        abstract = True

    def __str__(self):
        return "{0} ({1})".format(self.name, self.get_connector_display())

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.auto_add:
            transaction.on_commit(
                lambda: auto_add_credentials_to_devices.delay(
                    credential_id=self.pk, organization_id=self.organization_id
                )
            )

    @classmethod
    def auto_add_to_devices(cls, credential_id, organization_id):
        """
        When ``auto_add`` is ``True``, adds the credentials
        to each relevant ``Device`` and ``DeviceConnection`` objects
        """
        DeviceConnection = load_model("connection", "DeviceConnection")
        Device = load_model("config", "Device")

        # Deactivated devices are intentionally included: attaching credentials
        # is a database-only operation with no network activity (the connection
        # cannot be used while the device is deactivated), and having the
        # credentials ready avoids extra setup when the device is reactivated.
        devices = Device.objects.exclude(config=None)
        if organization_id:
            devices = devices.filter(organization_id=organization_id)
        # exclude devices which have been already added
        devices = devices.exclude(deviceconnection__credentials_id=credential_id)
        device_connections = []
        for device in devices.iterator():
            conn = DeviceConnection(
                device=device, credentials_id=credential_id, enabled=True
            )
            conn.full_clean()
            device_connections.append(conn)
            # Send create query when chunk_size is reached
            # and reset the device_connections list
            if len(device_connections) >= cls.chunk_size:
                DeviceConnection.objects.bulk_create(device_connections)
                device_connections = []
        if len(device_connections):
            DeviceConnection.objects.bulk_create(device_connections)

    @classmethod
    def auto_add_credentials_to_device(cls, instance, created, **kwargs):
        """
        Adds relevant credentials as ``DeviceConnection``
        when a device is created, this is called from a
        post_save signal receiver hooked to the ``Config`` model
        (why ``Config`` and not ``Device``? because at the moment
         we can automatically create a DeviceConnection if we have
         a ``Config`` object)
        """
        from django.contrib.contenttypes.models import ContentType
        from reversion.models import Version

        DeviceConnection = load_model("connection", "DeviceConnection")

        if not created:
            return
        device = instance.device
        # Credentials are attached even when the device is deactivated: this only
        # creates DeviceConnection rows (no network operation) and avoids extra
        # setup on reactivation. See auto_add_to_devices for the same rationale.
        # select credentials which
        #   - are flagged as auto_add
        #   - belong to the same organization of the device
        #     OR
        #     belong to no organization (hence are shared)
        where = models.Q(auto_add=True) & (
            models.Q(organization=device.organization) | models.Q(organization=None)
        )
        # Exclude credentials for which DeviceConnection object already
        # exists for the device. This condition is required when a
        # deleted device is recovered through django-reversions.
        not_where = models.Q(
            id__in=device.deviceconnection_set.values_list("credentials_id", flat=True)
        )
        # A race condition might occur while recovering a deleted device.
        # The code for creating new DeviceConnection might be executed
        # before the deleted DeviceConnection object is restored from the database.
        # Therefore, when creating DeviceConnection objects in this method,
        # we make sure to avoid creating objects for credentials which are
        # stored in the revision history of django-reversion so that when a
        # deleted device is restored from the revision history we avoid
        # this race condition which would generate two identical DeviceConnection
        # objects and hence prevent the restoration of a deleted device.
        device_connection_versions = Version.objects.filter(
            content_type=ContentType.objects.get_for_model(DeviceConnection),
            serialized_data__contains=str(device.id),
        )
        versioned_credentials = []
        for version in device_connection_versions:
            versioned_credentials.append(version.field_dict["credentials_id"])
        not_where |= models.Q(id__in=versioned_credentials)
        credentials = cls.objects.filter(where).exclude(not_where)
        for cred in credentials:
            DeviceConnection = load_model("connection", "DeviceConnection")
            conn = DeviceConnection(device=device, credentials=cred, enabled=True)
            conn.set_connector(cred.connector_instance)
            conn.full_clean()
            conn.save()


class AbstractDeviceConnection(ConnectorMixin, TimeStampedEditableModel):
    _connector_field = "update_strategy"
    device = models.ForeignKey(
        get_model_name("config", "Device"), on_delete=models.CASCADE
    )
    credentials = models.ForeignKey(
        get_model_name("connection", "Credentials"), on_delete=models.CASCADE
    )
    update_strategy = models.CharField(
        _("update strategy"),
        help_text=_("leave blank to determine automatically"),
        choices=app_settings.UPDATE_STRATEGIES,
        max_length=128,
        blank=True,
        db_index=True,
    )
    enabled = models.BooleanField(default=True, db_index=True)
    params = JSONField(
        _("parameters"),
        default=dict,
        blank=True,
        help_text=_(
            "local connection parameters (will override "
            "the global parameters if specified)"
        ),
        encoder=DjangoJSONEncoder,
    )
    # usability improvements
    is_working = models.BooleanField(null=True, blank=True, default=None)
    failure_reason = models.TextField(_("reason of failure"), blank=True)
    last_attempt = models.DateTimeField(blank=True, null=True)

    class Meta:
        verbose_name = _("Device connection")
        verbose_name_plural = _("Device connections")
        unique_together = (("device", "credentials"),)
        abstract = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._initial_is_working = self.is_working
        self._initial_failure_reason = self.failure_reason

    @classmethod
    def get_working_connection(
        cls, device, connector="openwisp_controller.connection.connectors.ssh.Ssh"
    ):
        # Deactivated devices are not filtered out here on purpose: a device that
        # is still "deactivating" needs one last connection so the cleared
        # configuration can be pushed to it. connect() below refuses fully
        # deactivated devices, so only the legitimate deactivating push gets
        # through.
        qs = cls.objects.filter(
            device=device,
            enabled=True,
            credentials__connector=connector,
        ).order_by("-is_working")
        # NoWorkingDeviceConnectionError.connection will be
        # equal to None if the device has no DeviceConnection.
        device_conn = None
        for device_conn in qs.iterator():
            is_connected = device_conn.connect()
            if is_connected:
                return device_conn
        # The device has no working connection
        raise NoWorkingDeviceConnectionError(connection=device_conn)

    def clean(self):
        cred_org = self.credentials.organization
        if cred_org and cred_org != self.device.organization:
            raise ValidationError(
                {
                    "credentials": _(
                        "The organization of these credentials doesn't "
                        "match the organization of the device"
                    )
                }
            )
        if not self.update_strategy and self.device._has_config():
            try:
                self.update_strategy = app_settings.CONFIG_UPDATE_MAPPING[
                    self.device.config.backend
                ]
            except KeyError as e:
                raise ValidationError(
                    {
                        "update_strategy": _(
                            "could not determine update strategy "
                            " automatically, exception: {0}".format(e)
                        )
                    }
                )
        elif not self.update_strategy:
            raise ValidationError(
                {
                    "update_strategy": _(
                        "the update strategy can be determined automatically "
                        "only if the device has a configuration specified, "
                        "because it is inferred from the configuration backend. "
                        "Please select the update strategy manually."
                    )
                }
            )
        self._validate_connector_schema()

    def get_addresses(self):
        """
        returns a list of ip addresses that can be used to connect to the device
        (used to pass a list of ip addresses to a DeviceConnection instance)
        """
        address_list = []
        if self.device.management_ip:
            address_list.append(self.device.management_ip)
        if (
            not app_settings.MANAGEMENT_IP_ONLY
            and self.device.last_ip
            and self.device.last_ip != self.device.management_ip
        ):
            address_list.append(self.device.last_ip)
        return address_list

    def get_params(self):
        params = self.credentials.params.copy()
        params.update(self.params)
        return params

    def set_connector(self, connector):
        self.connector_instance = connector

    def connect(self):
        # A policy refusal is not evidence that the connection stopped working.
        # Deactivating devices still need a connection for their final config.
        if not self.device.organization.is_active and not self.device.is_deactivated():
            return False
        try:
            # Refuse fully deactivated devices (device deactivated and its config
            # already "deactivated"). A device that is only "deactivating" is let
            # through so the final cleared configuration can still be pushed.
            if self.device.is_fully_deactivated():
                raise RuntimeError(_("Device is deactivated"))
            self.connector_instance.connect()
        except Exception as e:
            self.is_working = False
            self.failure_reason = str(e)
        else:
            self.is_working = True
            self.failure_reason = ""
        finally:
            self.last_attempt = timezone.now()
            # Save only the probe result. A full save would write back stale
            # values for fields changed while the slow login was running, for
            # example an operator disabling this connection in the admin.
            self._save_without_resurrecting(
                update_fields=[
                    "is_working",
                    "failure_reason",
                    "last_attempt",
                    "modified",
                ]
            )
        return self.is_working

    def disconnect(self):
        self.connector_instance.disconnect()

    def update_config(self):
        if self.connect():
            try:
                self.connector_instance.update_config()
            except Exception as e:
                logger.exception(e)
            finally:
                self.disconnect()

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.is_working != self._initial_is_working:
            self.send_is_working_changed_signal()
        self._initial_is_working = self.is_working
        self._initial_failure_reason = self.failure_reason

    def _save_without_resurrecting(self, update_fields=None):
        _save_without_resurrecting(self, update_fields=update_fields)

    def send_is_working_changed_signal(self):
        if self.device.is_fully_deactivated():
            return
        is_working_changed.send(
            sender=self.__class__,
            is_working=self.is_working,
            old_is_working=self._initial_is_working,
            failure_reason=self.failure_reason,
            old_failure_reason=self._initial_failure_reason,
            instance=self,
        )


class AbstractCommand(TimeStampedEditableModel):
    STATUS_CHOICES = (
        ("in-progress", _("in progress")),
        ("success", _("success")),
        ("failed", _("failed")),
    )
    device = models.ForeignKey(
        get_model_name("config", "Device"), on_delete=models.CASCADE
    )
    # if the related DeviceConnection is deleted,
    # set this to NULL to avoid losing history
    connection = models.ForeignKey(
        get_model_name("connection", "DeviceConnection"),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=STATUS_CHOICES[0][0]
    )
    type = models.CharField(
        max_length=16,
        # Choices must remain dynamic when commands are registered or unregistered.
        choices=get_command_choices,
    )
    input = JSONField(
        blank=True,
        null=True,
        encoder=DjangoJSONEncoder,
    )
    output = models.TextField(blank=True)
    batch_command = models.ForeignKey(
        get_model_name("connection", "BatchCommand"),
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="batch_commands",
    )

    class Meta:
        verbose_name = _("Command")
        verbose_name_plural = _("Commands")
        abstract = True
        ordering = ("created",)

    @classmethod
    def get_org_allowed_commands(self, organization_id=None):
        """
        Returns a list of allowed commands for the given organization
        """
        allowed_commands = ORGANIZATION_ENABLED_COMMANDS.get(
            str(organization_id), ORGANIZATION_ENABLED_COMMANDS.get("__all__", ())
        )
        commands_map = dict(COMMAND_CHOICES)
        return [
            (cmd, commands_map[cmd]) for cmd in allowed_commands if cmd in commands_map
        ]

    @classmethod
    def get_org_schema(self, organization_id=None):
        return ORGANIZATION_COMMAND_SCHEMA.get(
            organization_id, ORGANIZATION_COMMAND_SCHEMA.get("__all__")
        )

    def __str__(self):
        command = self.input["command"] if self.is_custom else self.get_type_display()
        limit = 32
        if len(command) > limit:
            command = f"{command[:limit]}…"
        sent = _("sent on")
        created = timezone.localtime(self.created)
        return f'«{command}» {sent} {created.strftime("%d %b %Y at %I:%M %p")}'

    def _is_device_deactivated(self):
        """Check whether this command can run during device deactivation.

        Deactivation has a transitional period before the device is fully
        deactivated. A mass command must not run once that period begins,
        matching the device API and admin. A single-device command may still
        run during that period but not after deactivation finishes.
        """
        if self.batch_command_id:
            return self.device.is_deactivated()
        return self.device.is_fully_deactivated()

    def clean(self):
        if self._is_device_deactivated():
            raise ValidationError({"device": _("Device is deactivated.")})
        if self.batch_command_id and not self.device.organization.is_active:
            raise ValidationError(
                {"device": _("This device belongs to a disabled organization.")}
            )
        self._verify_command_type_allowed()
        self._verify_connection()
        try:
            jsonschema.Draft4Validator(self._schema).validate(self.input)
        except SchemaError as e:
            raise ValidationError({"input": e.message})

    def _verify_connection(self):
        """Raises validation error if device has no connection and credentials."""
        if self.device and not self.device.deviceconnection_set.exists():
            raise ValidationError({"device": _("Device has no credentials assigned.")})

    def _verify_command_type_allowed(self):
        """Raises validation error if command type is not allowed."""
        # if device is not set, skip to avoid uncaught exception
        # (standard model validation will kick in)
        if not hasattr(self, "device"):
            return

        if self.type not in dict(
            self.get_org_allowed_commands(organization_id=self.device.organization_id)
        ):
            raise ValidationError(
                {
                    "input": _(
                        '"{command}" command is not available for this organization'
                    ).format(command=self.type)
                }
            )

    @property
    def output_preview(self):
        """Last line of the output, for tables which list many commands."""
        lines = (self.output or "").strip().splitlines()
        if not lines:
            return ""
        max_preview_length = 100
        last_line = lines[-1]
        output_was_truncated = len(lines) > 1 or len(last_line) > max_preview_length
        preview = last_line[-max_preview_length:]
        return f"… {preview}" if output_was_truncated else preview

    @property
    def is_custom(self):
        return self.type == "custom"

    @property
    def is_default_command(self):
        return self.type in DEFAULT_COMMANDS.keys()

    def save(self, *args, **kwargs):
        """
        Automatically schedules execution of
        commands in the background upon creation.
        """
        adding = self._state.adding
        if adding:
            self.full_clean()
        output = super().save(*args, **kwargs)
        if adding:
            self._schedule_command()
        if self.batch_command_id and self.status != "in-progress":
            self.batch_command.calculate_and_update_status()
        return output

    def _save_without_resurrecting(self):
        _save_without_resurrecting(self)

    def _schedule_command(self):
        """
        executes ``launch_command`` celery tasks in the background
        once changes are committed to the database
        """
        transaction.on_commit(lambda: launch_command.delay(self.pk))

    def execute(self):
        """
        Launches the execution of commands and based
        on the connection status or exit codes
        it determines if the commands succeeded or not
        """
        if self.status in ["failed", "success"]:
            raise RuntimeError(
                "This command has already been executed, " "please create a new one."
            )
        # The command may have been deleted after being scheduled. If so, do not
        # send it to the device.
        if (
            not self._state.adding
            and not self._meta.model.objects.filter(pk=self.pk).exists()
        ):
            return
        # Guard against a device that was deactivated after the command was
        # queued. Command.clean() already rejects creation for deactivated
        # devices, but the device could be deactivated while the task
        # is still pending.
        if self._is_device_deactivated():
            self.status = "failed"
            self._add_output(gettext("Device is deactivated."))
        elif not self.device.organization.is_active:
            self.status = "failed"
            self._add_output(gettext("Organization is disabled."))
        elif (
            self.batch_command_id
            and self.batch_command.organization_id
            and self.batch_command.organization_id != self.device.organization_id
        ):
            self.status = "failed"
            # the output is shown to the new organization of the device, so
            # it does not name the previous one or its mass command
            self._add_output(
                gettext(
                    "The device was moved to another organization, so the"
                    " command was not run."
                )
            )
            logger.warning(
                "Not executing command %s of batch %s: device %s belongs to"
                " organization %s instead of %s",
                self.pk,
                self.batch_command_id,
                self.device_id,
                self.device.organization_id,
                self.batch_command.organization_id,
            )
        else:
            exit_code = self._exec_command()
            # if output is None, the commands couldn't execute
            # because the system couldn't connect to the device
            if exit_code is None:
                self.status = "failed"
                self.output = self.connection.failure_reason
            # one command failed
            elif exit_code != 0:
                self.status = "failed"
            # all commands succeeded
            else:
                self.status = "success"
        self._clean_sensitive_info()
        self._save_without_resurrecting()

    def _exec_command(self):
        """
        Executes commands, stores output, returns exit_code
        """
        if not self.connection:
            DeviceConnection = load_model("connection", "DeviceConnection")
            try:
                self.connection = DeviceConnection.get_working_connection(
                    device=self.device
                )
                connected = True
            except NoWorkingDeviceConnectionError as error:
                self.connection = error.connection
                connected = False
        else:
            connected = self.connection.connect()
        # if couldn't connect to device, stop here
        if not connected:
            return None
        # custom commands, perform each one separately and save output incrementally
        if self.is_custom:
            command = self.custom_command
            output, exit_code = self.connection.connector_instance.exec_command(
                command, raise_unexpected_exit=False
            )
        # default commands
        elif self.is_default_command:
            output, exit_code = self._execute_predefined_command()
            command = self.get_type_display()
        # user registered command
        else:
            input = self.input or {}
            command = self._callable(**input)
            output, exit_code = self.connection.connector_instance.exec_command(
                command, raise_unexpected_exit=False
            )
        self._add_output(output)
        # if got non zero exit code, add extra info
        if exit_code != 0:
            self._add_output(
                gettext(f'Command "{command}" returned non-zero exit code: {exit_code}')
            )
        # loop completed (or broken), disconnect
        self.connection.disconnect()
        return exit_code

    def _execute_predefined_command(self):
        method = getattr(self.connection.connector_instance, self.type)
        return method(*self.arguments)

    def _add_output(self, output):
        """
        adds trailing new line if output doesn't have it
        """
        output = str(output)  # convert __proxy__ strings
        if not output.endswith("\n"):
            output += "\n"
        self.output += output

    def _clean_sensitive_info(self):
        """
        Removes sensitive information from input field if necessary
        """
        if self.type == "change_password":
            self.input = {"password": "********"}

    @property
    def custom_command(self):
        if not self.is_custom:
            raise TypeError(
                f"custom_commands property is not applicable in "
                f'command instance of type "{self.type}"'
            )
        return self.input["command"]

    @property
    def arguments(self):
        """
        Interprets input as comma separated arguments
        """
        self._enforce_not_custom()
        if self.input:
            return self.input.values()
        return []

    @property
    def input_data(self):
        if self.is_custom:
            return self.custom_command
        else:
            return ", ".join(str(argument) for argument in self.arguments)

    @property
    def _schema(self):
        return get_command_schema(self.type)

    @property
    def _callable(self):
        """
        Returns callable of user registered command
        """
        method = get_command_callable(self.type)
        if callable(method):
            return method
        return import_string(method)

    def _enforce_not_custom(self):
        if self.is_custom:
            raise TypeError(
                f"arguments property is not applicable in "
                f'command instance of type "{self.type}"'
            )


class AbstractBatchCommand(ValidateOrgMixin, TimeStampedEditableModel):
    STATUS_CHOICES = (
        ("idle", _("idle")),
        ("in-progress", _("in progress")),
        ("success", _("success")),
        ("failed", _("failed")),
    )
    # Mass commands targeting all devices in the system are valid and allowed.
    # Only superusers can initiate system-wide mass commands.
    organization = models.ForeignKey(
        get_model_name("openwisp_users", "Organization"),
        on_delete=models.CASCADE,
        blank=True,
        null=True,
    )
    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=STATUS_CHOICES[0][0]
    )
    type = models.CharField(
        max_length=16,
        choices=get_command_choices,
    )
    input = JSONField(blank=True, null=True, encoder=DjangoJSONEncoder)
    group = models.ForeignKey(
        get_model_name("config", "DeviceGroup"),
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        verbose_name=_("device group"),
    )
    location = models.ForeignKey(
        get_model_name("geo", "Location"),
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        verbose_name=_("location"),
    )
    label = models.CharField(
        max_length=64,
        verbose_name=_("label"),
        help_text=_("A short label to identify this batch command."),
    )
    notes = models.TextField(
        blank=True,
        default="",
        verbose_name=_("notes"),
        help_text=_("Optional notes about this batch command."),
    )
    devices = models.ManyToManyField(
        get_model_name("config", "Device"),
        blank=True,
        verbose_name=_("devices"),
    )
    skipped_devices = models.JSONField(
        blank=True,
        null=True,
        default=dict,
        verbose_name=_("skipped devices"),
        help_text=_(
            "Maps device UUIDs to the name of the device and the validation "
            "error that caused it to be skipped during command creation."
        ),
    )

    class Meta:
        abstract = True
        verbose_name = _("Mass command")
        verbose_name_plural = _("Mass commands")

    def __str__(self):
        return self.label

    @property
    def total_devices(self):
        return self.affected_devices + self.skipped_count

    @property
    def skipped_count(self):
        return len(self.skipped_devices or {})

    @property
    def skipped_device_ids(self):
        return (self.skipped_devices or {}).keys()

    @staticmethod
    def build_skipped_row(device_pk, skipped):
        return {
            "device": str(device_pk),
            "device_name": skipped["name"],
            "status": "skipped",
            "status_display": gettext("skipped"),
            "output": skipped["error"],
            "modified": None,
            "modified_display": "",
            "is_skipped": True,
        }

    @staticmethod
    def normalize_filters(filters):
        if not isinstance(filters, dict):
            filters = {}
        filters = {
            key: str(filters.get(key) or "")
            for key in ("q", "status", "location_id", "group_id", "organization_id")
        }
        # Sanitize UUID filters to ignore malformed client data.
        for key in ("location_id", "group_id", "organization_id"):
            if not filters[key]:
                continue
            try:
                filters[key] = str(UUID(filters[key]))
            except ValueError:
                filters[key] = ""
        return filters

    def filter_skipped_items(self, filters):
        """Applies the filters of the command table to the skipped devices.

        Unlike the other rows of the table, a skipped device has no Command
        object, so it has no status which the database can filter: it only
        exists in the "skipped_devices" JSON of the mass command. The table
        filters, including the "skipped" status choice, therefore look up the
        skipped devices in that JSON instead of querying the Command model.
        """
        related = (
            filters["organization_id"],
            filters["group_id"],
            filters["location_id"],
        )
        device_ids = None
        if any(related):
            organization_id, group_id, location_id = related
            Device = load_model("config", "Device")
            devices = Device.objects.filter(pk__in=self.skipped_device_ids)
            if organization_id:
                devices = devices.filter(organization_id=organization_id)
            if group_id:
                devices = devices.filter(group_id=group_id)
            if location_id:
                devices = devices.filter(devicelocation__location_id=location_id)
            device_ids = {str(pk) for pk in devices.values_list("pk", flat=True)}
        return self.get_skipped_items(query=filters["q"], device_ids=device_ids)

    @staticmethod
    def scope_commands(queryset, user):
        """Limits the commands to the devices the user is allowed to see.

        A device can be moved to another organization after its command was
        created, so belonging to the mass command is not enough: the rows of
        such a device are hidden from everyone but a superuser.
        """
        if user.is_superuser:
            return queryset
        return queryset.filter(device__organization_id__in=user.organizations_managed)

    def filter_commands(self, queryset, filters):
        status = filters["status"]
        if status == "skipped":
            return queryset.none()
        if filters["q"]:
            queryset = queryset.filter(device__name__icontains=filters["q"])
        if status:
            queryset = queryset.filter(status=status)
        if filters["location_id"]:
            queryset = queryset.filter(
                device__devicelocation__location_id=filters["location_id"]
            )
        if filters["group_id"]:
            queryset = queryset.filter(device__group_id=filters["group_id"])
        if filters["organization_id"]:
            queryset = queryset.filter(
                device__organization_id=filters["organization_id"]
            )
        return queryset

    def get_skipped_items(self, query="", device_ids=None):
        skipped_devices = self.skipped_devices or {}
        if not query and device_ids is None:
            return skipped_devices.items()
        query = query.lower()
        return [
            (pk, skipped)
            for pk, skipped in skipped_devices.items()
            if (device_ids is None or pk in device_ids)
            and (not query or query in skipped["name"].lower())
        ]

    def get_skipped_rows(self, start=0, end=None, items=None):
        if items is None:
            items = (self.skipped_devices or {}).items()
        return [
            self.build_skipped_row(pk, skipped)
            for pk, skipped in islice(items, start, end)
        ]

    def get_skipped_preview(self, limit=10):
        skipped = self.skipped_devices or {}
        if len(skipped) <= limit:
            return self.get_skipped_rows()
        last_pk = next(reversed(skipped))
        return self.get_skipped_rows(end=2) + [
            self.build_skipped_row(last_pk, skipped[last_pk])
        ]

    @staticmethod
    def get_command_row_position(command):
        """Returns where a new command appears in the table of its mass
        command, and the totals the table shows once it is added.

        Commands are listed in the order they were created, followed by
        the skipped devices, so the position of a new command is the number
        of commands created before it. The loop which creates the commands
        passes that number in "_batch_index", so they are not counted again
        for every command; otherwise they are counted here.
        """
        batch = command.batch_command
        index = getattr(command, "_batch_index", None)
        if index is None:
            index = batch.affected_devices - 1
        affected_devices = index + 1
        return {
            "index": index,
            "affected_devices": affected_devices,
            "total_rows": affected_devices + batch.skipped_count,
        }

    @property
    def affected_devices(self):
        return self.batch_commands.count()

    @property
    def successful(self):
        return self.batch_commands.filter(status="success").count()

    @property
    def failed(self):
        return self.batch_commands.filter(status="failed").count()

    @staticmethod
    def _validate_device_org(device, organization_id):
        if organization_id and device.organization_id != organization_id:
            raise ValidationError(
                {"devices": _("All devices must belong to the same organization.")}
            )

    @classmethod
    def _validate_devices_org(cls, devices, organization_id, system_wide=False):
        if not devices:
            return
        if not organization_id:
            if system_wide:
                return
            organization_id = devices[0].organization_id
        for device in devices:
            cls._validate_device_org(device, organization_id)

    def _validate_org_relations(self):
        if not self.organization_id:
            return
        self._validate_org_relation("group", field_error="group")
        self._validate_org_relation("location", field_error="location")
        if not self._state.adding and self.devices.exists():
            org_mismatch = self.devices.exclude(organization=self.organization).exists()
            if org_mismatch:
                raise ValidationError(
                    {"devices": _("All devices must belong to the same organization.")}
                )

    def clean(self):
        super().clean()
        if not self.organization_id:
            if self.group_id:
                self.organization = self.group.organization
            elif self.location_id:
                self.organization = self.location.organization
        self._validate_org_relations()
        if self.organization_id and not self.organization.is_active:
            raise ValidationError(
                {
                    "organization": _(
                        "Select an active organization to send a mass command."
                    )
                }
            )
        Command = load_model("connection", "Command")
        allowed = dict(
            Command.get_org_allowed_commands(organization_id=self.organization_id)
        )
        if self.type not in allowed:
            raise ValidationError(
                {
                    "type": _(
                        '"{command}" command is not available for the target'
                        " organization(s)"
                    ).format(command=self.type)
                }
            )
        try:
            jsonschema.Draft4Validator(get_command_schema(self.type)).validate(
                self.input
            )
        except SchemaError as e:
            raise ValidationError({"input": e.message})

    def resolve_devices(self):
        """Return the devices selected for this mass command.

        Before the batch is saved, find devices matching its organization,
        group and location. When execute() creates the batch, it saves that
        selection. Afterward, use the saved selection, excluding devices that
        have moved to a different organization.

        Do not repeat the original search for a saved batch. For example, if
        an operator selects the devices in a group and a device joins the
        group later, that new device must not receive the command. An empty
        saved selection must also stay empty if selected devices are deleted.
        Callers processing all results should use iterator().
        """
        if not self._state.adding:
            qs = self.devices.select_related("config")
            if self.organization_id:
                qs = qs.filter(organization_id=self.organization_id)
            return qs
        Device = load_model("config", "Device")
        qs = Device.objects.select_related("config")
        if self.organization_id:
            qs = qs.filter(organization=self.organization)
        if self.group:
            qs = qs.filter(group=self.group)
        if self.location:
            qs = qs.filter(devicelocation__location=self.location)
        return qs.order_by("-created")

    def _get_eligible_targets(self, devices):
        Device = load_model("config", "Device")
        if devices is None:
            return Device.filter_operational(self.resolve_devices())
        # Explicit API targets remain visible in skipped_devices if validation
        # prevents command creation. Searches include operational devices only.
        return list(devices)

    @classmethod
    def execute(cls, **kwargs):
        """
        Creates, validates, and persists the batch command, then schedules
        execution via a background task. Raises ValidationError if no
        devices match the criteria.
        """
        devices_list = kwargs.pop("devices", None)
        system_wide = kwargs.pop("system_wide", False)
        batch = cls(**kwargs)
        with transaction.atomic():
            batch.full_clean()
            cls._validate_devices_org(
                devices_list, batch.organization_id, system_wide=system_wide
            )
            targets = batch._get_eligible_targets(devices_list)
            if devices_list is None:
                targets = list(targets.values_list("pk", flat=True))
            if not targets:
                raise ValidationError(
                    _("No devices match the specified criteria."),
                )
            batch.save()
            batch.devices.set(targets)
            if devices_list is not None:
                batch._validate_org_relations()
        transaction.on_commit(lambda: launch_batch_command.delay(batch.pk))
        return batch

    @classmethod
    def dry_run(cls, **kwargs):
        """
        Returns the devices that would be targeted by this batch command
        without executing it. Skips full validation when command type is
        not provided case for GET request.
        """
        devices_list = kwargs.pop("devices", None)
        cmd_type = kwargs.pop("type", None)
        kwargs.pop("label", None)
        kwargs.pop("notes", None)
        batch = cls(**kwargs)
        if cmd_type:
            batch.type = cmd_type
            if not batch.label:
                batch.label = "dry-run"
            batch.full_clean()
        else:
            batch._validate_org_relations()
        cls._validate_devices_org(devices_list, batch.organization_id)
        return {"devices": batch._get_eligible_targets(devices_list)}

    def _clean_sensitive_info(self):
        if self.type == "change_password":
            self.input = {"password": "********"}

    def _skip_transferred_devices(self):
        """Records the devices which left the organization as skipped.

        The name is the one the device has when the batch runs, moments
        after it was created, and the device belonged to this
        organization when it was selected: only a rename made by the new
        organization in that window would differ, which is not worth
        storing a copy of every selected name up front.
        """
        if not self.pk or not self.organization_id:
            return
        transferred = self.devices.exclude(organization_id=self.organization_id)
        for device in transferred.iterator():
            self.skipped_devices[str(device.pk)] = {
                "name": device.name,
                "error": gettext(
                    'The device was moved out of "%(organization)s", the'
                    ' organization of the mass command "%(label)s", so the'
                    " command was not run."
                )
                % {"organization": self.organization, "label": self.label},
            }
            logger.warning(
                "Skipping device %s for batch %s: transferred to another"
                " organization",
                device.pk,
                self.pk,
            )

    def create_commands(self):
        """
        Creates individual Command instances for each device targeted by
        this batch command. Uses an atomic status transition to guard
        against concurrent re-invocation. Devices that fail validation
        are recorded in skipped_devices and logged.
        """
        updated = self.__class__.objects.filter(pk=self.pk, status="idle").update(
            status="in-progress"
        )
        if not updated:
            return
        self.status = "in-progress"
        self.save(update_fields=["status"])
        Command = load_model("connection", "Command")
        self.skipped_devices = {}
        created_count = 0
        self._skip_transferred_devices()
        for device in self.resolve_devices().select_related("organization").iterator():
            command = Command(
                device=device,
                type=self.type,
                input=self.input,
                batch_command=self,
            )
            try:
                command.full_clean()
                command._batch_index = created_count
                command.save()
                created_count += 1
            except ValidationError as e:
                messages = e.messages if hasattr(e, "messages") else [str(e)]
                self.skipped_devices[str(device.pk)] = {
                    "name": device.name,
                    "error": ", ".join(message.rstrip(".") for message in messages),
                }
                logger.warning(
                    "Skipping device %s for batch %s: %s",
                    device.pk,
                    self.pk,
                    e,
                )
        if self.skipped_devices:
            self.save(update_fields=["skipped_devices"])
        if not created_count and not self.skipped_devices:
            self.status = "failed"
            self.save(update_fields=["status"])
        else:
            self.calculate_and_update_status()
        self._clean_sensitive_info()
        if self.type == "change_password":
            self.save(update_fields=["input"])

    def _compute_status(self):
        stats = self.batch_commands.aggregate(
            total_operations=models.Count("id"),
            in_progress=models.Count(
                models.Case(
                    models.When(status="in-progress", then=1),
                    output_field=models.IntegerField(),
                )
            ),
            completed=models.Count(
                models.Case(
                    models.When(~models.Q(status="in-progress"), then=1),
                    output_field=models.IntegerField(),
                )
            ),
            successful=models.Count(
                models.Case(
                    models.When(status="success", then=1),
                    output_field=models.IntegerField(),
                )
            ),
            failed=models.Count(
                models.Case(
                    models.When(status="failed", then=1),
                    output_field=models.IntegerField(),
                )
            ),
        )
        if stats["total_operations"] == 0:
            if self.skipped_devices:
                return "failed"
            return "idle"
        if stats["in_progress"] > 0:
            return "in-progress"
        if stats["failed"] > 0:
            return "failed"
        if stats["successful"] > 0 and stats["completed"] == stats["total_operations"]:
            if self.skipped_devices:
                return "failed"
            return "success"
        return self.status

    @transaction.atomic
    def calculate_and_update_status(self):
        """
        Calculate batch status based on individual command statuses and update if
        changed.
        - No commands exist: status set to "idle".
        - Commands still running: status set to "in-progress".
        - Some commands failed: status set to "failed".
        - All commands completed successfully: status set to "success".
        - Status unchanged: no database write performed.
        """
        # A child can finish between the aggregate and the status update.
        # Serialize recalculations so the last one sees its completed status.
        batch = self.__class__.objects.select_for_update().get(pk=self.pk)
        new_status = batch._compute_status()
        if batch.status == new_status:
            return
        modified = timezone.now()
        if not self.__class__.objects.filter(pk=self.pk, status=batch.status).update(
            status=new_status, modified=modified
        ):
            return
        batch.status = new_status
        batch.modified = modified
        post_save.send(
            sender=self.__class__,
            instance=batch,
            created=False,
            raw=False,
            using=self._state.db,
            update_fields=frozenset({"status"}),
        )
