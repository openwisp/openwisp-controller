import hashlib
import logging
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import reversion
import swapper
from django import forms
from django.contrib import admin, messages
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db.models import Count, Prefetch
from django.http import (
    HttpResponseForbidden,
    HttpResponseNotAllowed,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, resolve, reverse
from django.utils.html import format_html, format_html_join
from django.utils.http import urlencode
from django.utils.safestring import mark_safe
from django.utils.timezone import localtime
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from openwisp_users.multitenancy import MultitenantOrgFilter
from openwisp_utils.admin import ReadOnlyAdmin, TimeReadonlyAdminMixin

from ..admin import MultitenantAdminMixin
from ..config.admin import DeactivatedDeviceReadOnlyMixin, DeviceAdmin
from .commands import ORGANIZATION_COMMAND_SCHEMA
from .filters import GroupFilter, LocationFilter, TypeFilter
from .schema import schema
from .utils import format_localized_datetime
from .widgets import (
    BatchCommandSchemaWidget,
    CommandSchemaWidget,
    CredentialsSchemaWidget,
    OrganizationScopedSelect,
)

logger = logging.getLogger(__name__)

Credentials = swapper.load_model("connection", "Credentials")
DeviceConnection = swapper.load_model("connection", "DeviceConnection")
Command = swapper.load_model("connection", "Command")
BatchCommand = swapper.load_model("connection", "BatchCommand")
Device = swapper.load_model("config", "Device")
DeviceGroup = swapper.load_model("config", "DeviceGroup")
Location = swapper.load_model("geo", "Location")
Organization = swapper.load_model("openwisp_users", "Organization")


class CredentialsForm(forms.ModelForm):
    class Meta:
        exclude = []
        widgets = {"params": CredentialsSchemaWidget}


class CommandForm(forms.ModelForm):
    class Meta:
        exclude = []
        widgets = {"input": CommandSchemaWidget}


class BatchCommandExecutionForm(forms.ModelForm):
    required_css_class = "required"
    devices = forms.CharField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = BatchCommand
        fields = [
            "organization",
            "label",
            "notes",
            "type",
            "input",
            "group",
            "location",
        ]
        widgets = {
            "label": forms.TextInput(attrs={"class": "vTextField ow-text-field"}),
            "notes": forms.Textarea(attrs={"rows": 3}),
            "input": BatchCommandSchemaWidget,
            "group": OrganizationScopedSelect,
            "location": OrganizationScopedSelect,
        }

    class Media:
        js = [
            "admin/js/vendor/jquery/jquery.min.js",
            "admin/js/vendor/select2/select2.full.min.js",
            "admin/js/jquery.init.js",
            "connection/js/execute-command.js",
        ]
        css = {
            "screen": [
                "admin/css/vendor/select2/select2.min.css",
                "admin/css/autocomplete.css",
            ]
        }

    def __init__(
        self, *args, request=None, device_ids=None, system_wide=False, **kwargs
    ):
        super().__init__(*args, **kwargs)
        self.request = request
        self.system_wide = system_wide
        self.device_ids = self._scope_devices(device_ids)
        if self.device_ids:
            self.fields["devices"].initial = ",".join(self.device_ids)
            for field_name in ("organization", "group", "location"):
                self.fields[field_name].disabled = True
            self.fields["organization"].initial = self._selected_organization_id()
        self.fields["organization"].queryset = Organization.active.all()
        for field_name in ("group", "location"):
            self.fields[field_name].queryset = self.fields[field_name].queryset.filter(
                organization__is_active=True
            )
        if request is None or request.user.is_superuser:
            # Only regular users need choices restricted to their managed
            # organizations. A form without a request has no user to check.
            return
        organization_ids = request.user.organizations_managed
        self.fields["organization"].queryset = self.fields[
            "organization"
        ].queryset.filter(id__in=organization_ids)
        for field_name in ("group", "location"):
            self.fields[field_name].queryset = self.fields[field_name].queryset.filter(
                organization_id__in=organization_ids
            )
        allowed_commands = {}
        for organization_id in organization_ids:
            allowed_commands.update(
                dict(Command.get_org_allowed_commands(organization_id=organization_id))
            )
        # unlike the fields above, "type" is not a queryset but a static
        # list of choices, so replacing it drops the "Select an option"
        # placeholder: without it a command type select button is preselected with
        # first available command type
        empty_choices = [
            choice for choice in self.fields["type"].choices if not choice[0]
        ]
        self.fields["type"].choices = empty_choices + list(allowed_commands.items())

    def _scope_devices(self, device_ids):
        """Keeps only the selected devices that exist and that the user can use.

        Returns the IDs of accessible devices. It also records their
        organizations and whether any selected device was dropped
        because it was deleted or the user does not manage its organization,
        so that clean() can reject the form in those cases.
        """
        self._organization_ids = set()
        self._dropped_devices = False
        if not device_ids:
            return []
        devices = Device.objects.filter(pk__in=device_ids)
        if self.request is not None and not self.request.user.is_superuser:
            devices = devices.filter(
                organization_id__in=self.request.user.organizations_managed
            )
        rows = list(devices.values_list("pk", "organization_id"))
        self._organization_ids = {row[1] for row in rows}
        self._dropped_devices = len(rows) != len(set(device_ids))
        return [str(row[0]) for row in rows]

    def _selected_organization_id(self):
        """Returns the organization of the selected devices, or None.

        When devices are picked from the device list, the organization field
        is locked and filled in with their organization, so the user can see
        where the command will run. This works only when all the devices
        belong to one organization: if they belong to several, None is
        returned and clean() rejects the form.
        """
        if len(self._organization_ids) != 1:
            return None
        return str(next(iter(self._organization_ids)))

    def clean(self):
        cleaned_data = super().clean()
        if self._dropped_devices:
            raise ValidationError(
                _("Some of the selected devices are no longer available.")
            )
        if len(self._organization_ids) > 1:
            raise ValidationError(
                _("All devices must belong to the same organization.")
            )
        if self.request is None or self.request.user.is_superuser:
            return cleaned_data
        organization = cleaned_data.get("organization")
        group = cleaned_data.get("group")
        location = cleaned_data.get("location")
        # a batch without any target would run on every device of the
        # deployment, which only superusers are allowed to do
        if not self.device_ids and not any([organization, group, location]):
            raise ValidationError(
                _(
                    "Please select at least one of: organization, device group,"
                    " or location."
                )
            )
        return cleaned_data

    def fieldsets(self):
        """Returns the sections of the first step with their bound fields.

        The page is not an admin change form, so Django does not group the
        fields: the sections are listed here, in the order they are shown,
        and the template renders each field with the admin markup.
        """
        sections = [(_("Command"), ("type", "input", "label", "notes"))]
        if not self.system_wide:
            targets = ("organization",)
            if not self.device_ids:
                targets += ("location", "group")
            sections.append((_("Targets"), targets))
        return [
            (title, [self[field_name] for field_name in field_names])
            for title, field_names in sections
        ]

    def to_session(self):
        """Returns the cleaned values as JSON serializable primitives.

        The session uses the JSON serializer, so model instances and UUIDs
        cannot be stored as they are.
        """

        def _pk(value):
            return str(value.pk) if value else None

        return {
            # Identifies this wizard among the ones the session keeps, so
            # that a tab executes the mass command it reviewed even when
            # another tab started a different one in the meantime. It is not
            # the token below, which is reissued when the targeted devices
            # change: the key of a wizard has to stay the same for its whole
            # life.
            "id": uuid4().hex,
            # Namespaces the device selection the confirm page keeps in
            # sessionStorage, which lives as long as the browser tab: without
            # it a wizard would inherit the devices unselected by a previous
            # one. It has to be issued here rather than by the browser,
            # because the session is shared between tabs and sessionStorage
            # is not. It is also submitted back on execution, which runs
            # only the wizard the confirm page was rendered with.
            "token": uuid4().hex,
            "type": self.cleaned_data["type"],
            "label": self.cleaned_data["label"],
            "notes": self.cleaned_data.get("notes") or "",
            "input": self.cleaned_data.get("input"),
            "organization_id": _pk(self.cleaned_data.get("organization")),
            "group_id": _pk(self.cleaned_data.get("group")),
            "location_id": _pk(self.cleaned_data.get("location")),
            "device_ids": self.device_ids,
        }


@admin.register(Credentials)
class CredentialsAdmin(MultitenantAdminMixin, TimeReadonlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "name",
        "organization",
        "connector",
        "auto_add",
        "created",
        "modified",
    )
    list_filter = [MultitenantOrgFilter, "connector"]
    list_select_related = ("organization",)
    form = CredentialsForm
    fields = [
        "connector",
        "name",
        "organization",
        "auto_add",
        "params",
        "created",
        "modified",
    ]

    def get_urls(self):
        options = getattr(self.model, "_meta")
        url_prefix = f"{options.app_label}_{options.model_name}"
        return [
            path(
                "ui/schema.json",
                self.admin_site.admin_view(self.schema_view),
                name=f"{url_prefix}_schema",
            )
        ] + super().get_urls()

    def schema_view(self, request):
        return JsonResponse(schema)


class DeviceConnectionInline(
    MultitenantAdminMixin, DeactivatedDeviceReadOnlyMixin, admin.StackedInline
):
    model = DeviceConnection
    verbose_name = _("Credentials")
    verbose_name_plural = verbose_name
    exclude = ["params", "created", "modified"]
    readonly_fields = ["is_working", "failure_reason", "last_attempt"]
    extra = 0

    multitenant_shared_relations = ("credentials",)

    def get_queryset(self, request):
        """
        Override MultitenantAdminMixin.get_queryset() because it breaks
        """
        return super(admin.StackedInline, self).get_queryset(request)


class LimitedCommandResults(forms.models.BaseInlineFormSet):
    """Limits results to 30"""

    def get_queryset(self):
        return super().get_queryset()[0:30]


class CommandInline(admin.StackedInline):
    model = Command
    verbose_name = _("Recent Commands")
    verbose_name_plural = verbose_name
    fields = [
        "status_display",
        "type",
        "input_data",
        "output_data",
        "batch_command",
        "created",
        "modified",
    ]
    readonly_fields = [
        "status_display",
        "type",
        "input_data",
        "output_data",
        "batch_command",
        "created",
        "modified",
    ]
    formset = LimitedCommandResults

    def get_queryset(self, request, select_related=True):
        """
        Return the most recent commands for this device
        (created within the last 7 days)
        """
        qs = super().get_queryset(request)
        resolved = resolve(request.path_info)
        if "object_id" in resolved.kwargs:
            seven_days = localtime() - timedelta(days=7)
            qs = qs.filter(
                device_id=resolved.kwargs["object_id"], created__gte=seven_days
            ).order_by("-created")
        if select_related:
            # a device moved to another organization keeps the commands of
            # the mass commands of the previous one, which are shown only
            # to the users who can see them
            batches = BatchCommand.objects.all()
            if not request.user.is_superuser:
                batches = batches.filter(
                    organization_id__in=request.user.organizations_managed
                )
            qs = qs.select_related("device__organization").prefetch_related(
                Prefetch("batch_command", queryset=batches)
            )
        return qs

    def input_data(self, obj):
        # the password stays in the input until the command is executed
        if obj.type == "change_password":
            return "********"
        return obj.input_data

    def output_data(self, obj):
        if obj.status == "in-progress":
            return mark_safe('<div class="loader recent-commands-loader"></div>')
        return obj.output

    def status_display(self, obj):
        status_value = obj.status
        css_class = f"command-status {status_value}"
        return format_html(
            '<span class="{0}">{1}</span>',
            css_class,
            obj.get_status_display(),
        )

    input_data.short_description = _("input")
    output_data.short_description = _("output")
    status_display.short_description = _("status")

    def _get_conditional_queryset(self, request, obj, select_related=False):
        return self.get_queryset(request, select_related=select_related).exists()

    def has_delete_permission(self, request, obj):
        return False

    def has_add_permission(self, request, obj):
        return False

    def has_change_permission(self, request, obj):
        return False


class CommandWritableInline(DeactivatedDeviceReadOnlyMixin, admin.StackedInline):
    model = Command
    extra = 1
    form = CommandForm
    fields = ["type", "input"]

    def get_queryset(self, request, select_related=True):
        return self.model.objects.none()

    def _get_conditional_queryset(self, request, obj, select_related=False):
        return bool(obj) and self.has_change_permission(request, obj)

    def get_urls(self):
        options = self.model._meta
        url_prefix = f"{options.app_label}_{options.model_name}"
        return [
            path(
                f"{options.app_label}/{options.model_name}/ui/schema.json",
                self.admin_site.admin_view(self.schema_view),
                name=f"{url_prefix}_schema",
            ),
        ]

    def schema_view(self, request):
        organization_id = request.GET.get("organization_id")
        if not request.user.is_superuser and (
            not organization_id or not request.user.is_manager(organization_id)
        ):
            return HttpResponseForbidden()
        result = self.model.get_org_schema(organization_id=organization_id)
        return JsonResponse(result)


DeviceAdmin.inlines += [DeviceConnectionInline]
reversion.register(model=DeviceConnection, follow=["device"])
DeviceAdmin.conditional_inlines += [
    CommandWritableInline,
    # this inline must come after CommandWritableInline
    # or the JS logic will not work
    CommandInline,
]
DeviceAdmin.add_reversion_following(follow=["deviceconnection_set"])


class BatchCommandDeviceAdminMixin:
    """Applied on top of the ModelAdmin registered for Device, for
    openwisp-monitoring which replaces that registration and
    its extra columns must appear.

    Filters and search are emptied because the devices are already chosen on
    the execute page, this table only excludes some of them.
    """

    list_display_links = ["name"]
    list_filter = []
    search_fields = []
    actions = None
    list_per_page = 20
    change_list_template = "admin/connection/batch_command/confirm_command.html"
    import_export_change_list_template = None

    def __init__(self, model, admin_site, devices=None):
        super().__init__(model, admin_site)
        self.devices = devices

    def get_list_display(self, request):
        return ["select_device"] + list(super().get_list_display(request))

    def get_queryset(self, request):
        return super().get_queryset(request).filter(pk__in=self.devices)

    @admin.display(description="")
    def select_device(self, obj):
        # the checkbox has no "name" because it is never submitted: it sits
        # in the changelist form, not the execute form, and only exists for
        # the current page, so the JS stores the unchecked devices in the
        # browser's sessionStorage to keep them across pages, and submits
        # them in the hidden "excluded" field instead
        return format_html(
            '<input type="checkbox" class="device-checkbox" value="{}"'
            ' aria-label="{}" checked>',
            obj.pk,
            _("Include {}").format(obj.name),
        )


class BatchCommandAdmin(MultitenantAdminMixin, ReadOnlyAdmin):
    execute_command_template = "admin/connection/batch_command/execute_command.html"
    confirm_command_template = "admin/connection/batch_command/confirm_command.html"
    change_form_template = (
        "admin/connection/batch_command/batch_command_change_form.html"
    )
    session_key = "batch_command_wizards"
    wizard_claim_timeout = 60
    max_wizards = 5
    list_display = [
        "label",
        "organization_display",
        "colored_status",
        "type",
        "affected_devices",
        "created",
    ]
    ordering = ("-created",)
    list_filter = [
        MultitenantOrgFilter,
        "status",
        TypeFilter,
        GroupFilter,
        LocationFilter,
    ]
    list_select_related = ("organization",)
    search_fields = [
        "label",
        "notes",
        "organization__name",
        "devices__name",
        "location__name",
        "group__name",
    ]
    device_commands_per_page = 20
    exclude = ("devices",)
    fields = [
        "organization_display",
        "label",
        "notes",
        "colored_status",
        "type",
        "formatted_input",
        "affected_devices",
        "display_skipped_devices",
        "group",
        "location",
        "created",
        "modified",
    ]
    readonly_fields = [
        "organization_display",
        "colored_status",
        "formatted_input",
        "affected_devices",
        "display_skipped_devices",
    ]

    class Media:
        css = {
            "all": [
                "admin/css/changelists.css",
                "admin/css/ow-filters.css",
                "connection/css/batch-command.css",
            ]
        }

    def lookup_allowed(self, lookup, value, request):
        # the input can hold a password until the commands are created
        if lookup == "input" or lookup.startswith("input__"):
            return False
        return super().lookup_allowed(lookup, value, request)

    def get_urls(self):
        options = self.model._meta
        return [
            path(
                "execute/",
                self.admin_site.admin_view(self.execute_command_view),
                name=f"{options.app_label}_{options.model_name}_execute",
            ),
            path(
                "confirm/<uuid_any:wizard_id>/",
                self.admin_site.admin_view(self.confirm_command_view),
                name=f"{options.app_label}_{options.model_name}_confirm",
            ),
            path(
                "ui/schema.json",
                self.admin_site.admin_view(self.schema_view),
                name=f"{options.app_label}_{options.model_name}_schema",
            ),
        ] + super().get_urls()

    def _check_add_permission(self, request):
        permission = f"{self.opts.app_label}.add_{self.opts.model_name}"
        if not request.user.has_perm(permission):
            raise PermissionDenied

    def schema_view(self, request):
        """Returns the schemas of the command types the wizard offers.

        The type choices are the union over the organizations the user
        manages, so the schemas are too: the editor fetches them once on
        page load, before an organization has been picked.
        """
        self._check_add_permission(request)
        schemas = {}
        if request.user.is_superuser:
            for organization_schemas in ORGANIZATION_COMMAND_SCHEMA.values():
                schemas.update(organization_schemas)
        else:
            for organization_id in request.user.organizations_managed:
                schemas.update(
                    Command.get_org_schema(organization_id=organization_id) or {}
                )
        return JsonResponse(schemas)

    @staticmethod
    def _wizard_initial(wizard):
        return {
            "type": wizard.get("type"),
            "input": wizard.get("input"),
            "label": wizard.get("label"),
            "notes": wizard.get("notes"),
            "organization": wizard.get("organization_id"),
            "group": wizard.get("group_id"),
            "location": wizard.get("location_id"),
        }

    def execute_command_view(self, request):
        """First step of the mass command workflow: collect the details.
        A valid submission goes to the session and redirects to the confirm
        page, so that its device table can be paginated with plain GETs.
        """
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        self._check_add_permission(request)
        if request.method == "POST":
            form = BatchCommandExecutionForm(
                request.POST,
                request=request,
                device_ids=self._get_pk_list(request.POST, "devices"),
            )
            if form.is_valid():
                # the POST on the confirm page requires the data of this step,
                # hidden inputs cannot carry it because changing the page of
                # the paginated device table refreshes the page and loses it,
                # so it is stored in the session
                wizard = form.to_session()
                self._save_wizard(request, wizard)
                return self._redirect_to_confirm(wizard)
        else:
            wizard = self._get_wizard(request, request.GET.get("wizard"))
            if request.GET.get("back") and wizard:
                form = BatchCommandExecutionForm(
                    initial=self._wizard_initial(wizard),
                    request=request,
                    device_ids=wizard.get("device_ids"),
                )
            else:
                # the wizard is left in the session: another tab may be
                # reviewing it, and opening this page must not discard it
                form = BatchCommandExecutionForm(request=request)
        return self._render_execute_page(request, form)

    @staticmethod
    def _with_skipped_message(message, skipped):
        if not skipped:
            return message
        skipped_message = ngettext(
            "%(count)d selected device belongs to a disabled"
            " organization and was skipped.",
            "%(count)d selected devices belong to disabled"
            " organizations and were skipped.",
            skipped,
        ) % {"count": skipped}
        return f"{message} {skipped_message}" if message else skipped_message

    def _render_execute_page(self, request, form, skipped=0):
        device_count = len(form.device_ids)
        message = None
        if device_count:
            message = ngettext(
                "The command will run on the device you selected.",
                "The command will run on the %(count)d devices you selected.",
                device_count,
            ) % {"count": device_count}
        elif form.system_wide:
            message = _("The command will run on all devices.")
        message = self._with_skipped_message(message, skipped)
        if message:
            messages.warning(request, message)
        context = {
            **self.admin_site.each_context(request),
            "title": _("Execute mass command"),
            "opts": self.opts,
            "form": form,
            "media": form.media,
            "has_view_permission": self.has_view_permission(request),
            "device_count": device_count,
        }
        return TemplateResponse(request, self.execute_command_template, context)

    def confirm_command_view(self, request, wizard_id):
        """Second step: review the targeted devices and dispatch the command.
        Dispatching is decided by the HTTP method alone.
        """
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        self._check_add_permission(request)
        if request.method == "POST":
            return self._execute_batch_command(request, wizard_id.hex)
        wizard = self._get_wizard(request, wizard_id.hex)
        if not wizard:
            return self._restart(request)
        devices = self._resolve_target_queryset(request, wizard)
        digest = self._devices_digest(devices.values_list("pk", flat=True))
        if wizard.get("devices_digest") not in (None, digest):
            wizard["token"] = uuid4().hex
        wizard["devices_digest"] = digest
        self._save_wizard(request, wizard)
        device_admin = self.get_device_admin(devices)
        # changelist_view() assembles the whole changelist context (cl,
        # media, pagination) and renders the change_list_template of the
        # mixin, which is the confirm page extending the stock changelist
        # template
        return device_admin.changelist_view(
            request, extra_context=self._confirm_context(request, wizard, devices)
        )

    def get_device_admin(self, devices):
        """Builds the ModelAdmin rendering the device table of the confirm page.
        Composed with whichever ModelAdmin is registered for Device, so the
        table shows the columns of the device changelist as it actually is:
        openwisp-monitoring replaces that registration to add its own.
        Resolved per request, when the registration is final.
        """
        registered = self.admin_site.get_model_admin(Device).__class__
        # the mixin comes first so that its attributes win over the
        # registered admin's
        device_admin_class = type(
            "BatchCommandDeviceAdmin",
            (BatchCommandDeviceAdminMixin, registered),
            {"readonly_fields": list(registered.readonly_fields)},
        )
        return device_admin_class(Device, self.admin_site, devices=devices)

    def get_device_changelist_template(self):
        """The template the registered Device admin renders its changelist with.
        The confirm page extends it rather than the stock one, because that
        is where other modules load the assets their columns need. Read from
        the class: django-import-export rewrites it on the instance.
        """
        registered = self.admin_site.get_model_admin(Device).__class__
        return getattr(registered, "change_list_template", None) or (
            "admin/change_list.html"
        )

    def _restart(self, request, message=None):
        """Sends the user back to step one when there is no wizard to show."""
        self.message_user(
            request,
            message or _("Please fill in the mass command details to continue."),
            messages.WARNING,
        )
        return redirect(f"admin:{self.opts.app_label}_{self.opts.model_name}_execute")

    def _resolve_target_queryset(self, request, wizard):
        """Return the devices to show on the wizard's review page.

        Use the devices selected in the device list, if any. Otherwise, use
        the batch model's dry run to match the chosen organization, group and
        location. Using the model's targeting rules keeps the preview
        consistent with batch creation.

        Non-superusers only see devices in organizations they manage.
        """
        device_ids = wizard.get("device_ids")
        if device_ids:
            devices = Device.filter_operational(
                Device.objects.filter(pk__in=device_ids)
            )
        else:
            try:
                devices = BatchCommand.dry_run(
                    organization_id=wizard.get("organization_id"),
                    group_id=wizard.get("group_id"),
                    location_id=wizard.get("location_id"),
                )["devices"]
            except (ObjectDoesNotExist, ValidationError) as error:
                logger.warning(
                    "Failed to resolve devices for mass command wizard"
                    " (organization_id=%s, group_id=%s, location_id=%s): %s",
                    wizard.get("organization_id"),
                    wizard.get("group_id"),
                    wizard.get("location_id"),
                    error,
                )
                return Device.objects.none()
        if not request.user.is_superuser:
            devices = devices.filter(
                organization_id__in=request.user.organizations_managed
            )
        return devices.distinct()

    def _get_wizards(self, request):
        return request.session.get(self.session_key) or {}

    def _get_wizard(self, request, wizard_id):
        """Returns the wizard of the given id.

        The session is shared by every browser tab, so the wizards are kept
        in a dictionary and the pages of a wizard carry its id: each tab
        gets its own wizard even when another one was started after it.
        """
        return self._get_wizards(request).get(wizard_id)

    def _save_wizard(self, request, wizard):
        """Stores a wizard, dropping the least recently saved ones.

        Every review page which is abandoned leaves its wizard behind,
        so only the last "max_wizards" are kept.
        """
        wizards = self._get_wizards(request)
        # Reinsert the wizard at the end so eviction removes the least
        # recently saved entry, not the one created earliest.
        wizards.pop(wizard["id"], None)
        wizards[wizard["id"]] = wizard
        for stale in list(wizards)[: -self.max_wizards]:
            del wizards[stale]
        request.session[self.session_key] = wizards

    def _discard_wizard(self, request, wizard):
        wizards = self._get_wizards(request)
        wizards.pop(wizard["id"], None)
        request.session[self.session_key] = wizards

    def _claim_wizard(self, wizard):
        """Claims a wizard for execution, returning False when it was claimed.

        Two overlapping requests read the wizard from the session before
        either of them saves its removal, so deleting it from the session
        does not stop the second one: adding a key to the cache does, because
        only one request can add it.
        """
        return cache.add(
            f"{self.session_key}-claim:{wizard['token']}",
            True,
            timeout=self.wizard_claim_timeout,
        )

    def _release_wizard(self, wizard):
        cache.delete(f"{self.session_key}-claim:{wizard['token']}")

    def _devices_digest(self, device_ids):
        """Identifies the set of devices a confirm page was rendered with,
        so that only the reviewed set is executed.
        """
        pks = sorted(str(pk) for pk in device_ids)
        return hashlib.sha256(",".join(pks).encode()).hexdigest()

    def _redirect_to_confirm(self, wizard):
        return redirect(
            f"admin:{self.opts.app_label}_{self.opts.model_name}_confirm",
            wizard["id"],
        )

    def _confirm_context(self, request, wizard, devices):
        device_count = devices.count()
        targets = []
        for model, key in (
            (Organization, "organization_id"),
            (DeviceGroup, "group_id"),
            (Location, "location_id"),
        ):
            if not wizard.get(key):
                continue
            target = model.objects.filter(pk=wizard[key]).first()
            if target:
                targets.append(str(target))
        command_types = dict(BatchCommand._meta.get_field("type").choices)
        return {
            "title": _("Review mass command"),
            "batch_opts": self.opts,
            # the template this page extends, see get_device_changelist_template()
            "device_changelist_template": self.get_device_changelist_template(),
            "wizard": wizard,
            "back_url": "{}?{}".format(
                reverse(f"admin:{self.opts.app_label}_{self.opts.model_name}_execute"),
                urlencode({"back": 1, "wizard": wizard["id"]}),
            ),
            "command_type_display": command_types.get(wizard["type"], wizard["type"]),
            "command_description": self._describe_input(wizard.get("input")),
            "targets_display": self._targets_display(wizard, targets, device_count),
            "device_count": device_count,
            "has_view_permission": self.has_view_permission(request),
        }

    def _targets_display(self, wizard, targets, device_count):
        if wizard.get("device_ids"):
            return ngettext(
                "%(count)d selected device", "%(count)d selected devices", device_count
            ) % {"count": device_count}
        return ", ".join(targets) if targets else _("All devices")

    def _describe_input(self, command_input):
        """Renders the submitted input for the review step, so that every
        registered command type is shown and not only custom ones.
        """
        if not isinstance(command_input, dict):
            return ""
        if "command" in command_input:
            return command_input["command"]
        return ", ".join(
            f"{key}: {value}"
            for key, value in command_input.items()
            if "password" not in key.lower()
        )

    def _execute_batch_command(self, request, wizard_id):
        """Runs the mass command shown on the confirm page.

        A cache claim prevents overlapping submissions from executing the
        same wizard. The wizard is then removed from the session before
        creating the command. If validation fails or targets change, the
        claim is released and the wizard is restored for another review.

        The possible outcomes are:

        - the wizard of the page is gone, because it already ran or newer
          wizards replaced it: go back to the first step and say why
        - the token does not match, because the page was rendered before
          the targeted devices changed: go back to the first step and say
          why
        - the devices changed since the page was opened: keep the wizard
          and ask the user to review them again
        - the organization, group or location was deleted: log it and go
          back to the first step
        - the command is invalid: keep the wizard and show the error
        - otherwise: run it on the reviewed devices, minus the unchecked
          ones, and open the new mass command
        """
        wizard = self._get_wizard(request, wizard_id)
        if not wizard:
            # the wizard of the page which was submitted is gone: it already
            # ran, or too many other wizards were started after it
            return self._restart(
                request,
                _(
                    "This mass command is not available anymore, so it was not"
                    " executed. Please fill in the details again."
                ),
            )
        if request.POST.get("token") != wizard.get("token"):
            return self._restart(
                request,
                _(
                    "The devices targeted by this mass command changed after this page"
                    " was opened, so the command was not executed. Please fill in the"
                    " details again."
                ),
            )
        if not self._claim_wizard(wizard):
            return self._restart(request)
        self._discard_wizard(request, wizard)
        devices = self._resolve_target_queryset(request, wizard)
        device_ids = list(devices.values_list("pk", flat=True))
        if self._devices_digest(device_ids) != wizard.get("devices_digest"):
            self._release_wizard(wizard)
            self._save_wizard(request, wizard)
            self.message_user(
                request,
                _("The targeted devices changed, please review them again."),
                messages.WARNING,
            )
            return self._redirect_to_confirm(wizard)
        # The confirm page only lists the devices matched on the execute
        # page, so the selection can only ever remove from that set: the
        # browser never supplies a device to add.
        excluded = self._get_pk_list(request.POST, "excluded")
        selection = Device.objects.filter(pk__in=device_ids).exclude(pk__in=excluded)
        kwargs = {
            "type": wizard["type"],
            "label": wizard["label"],
            "input": wizard.get("input"),
            "notes": wizard.get("notes") or "",
            "organization_id": wizard.get("organization_id"),
            "group_id": wizard.get("group_id"),
            "location_id": wizard.get("location_id"),
            "devices": list(selection),
            "system_wide": request.user.is_superuser
            and not any(
                (
                    wizard.get("organization_id"),
                    wizard.get("group_id"),
                    wizard.get("location_id"),
                )
            ),
        }
        try:
            batch = BatchCommand.execute(**kwargs)
        except ObjectDoesNotExist as error:
            self._release_wizard(wizard)
            logger.warning(
                "Failed to execute mass command wizard"
                " (organization_id=%s, group_id=%s, location_id=%s): %s",
                wizard.get("organization_id"),
                wizard.get("group_id"),
                wizard.get("location_id"),
                error,
            )
            return self._restart(request)
        except ValidationError as error:
            # put the wizard back so the user can correct the selection
            self._release_wizard(wizard)
            self._save_wizard(request, wizard)
            self.message_user(request, error.messages[0], messages.ERROR)
            return self._redirect_to_confirm(wizard)
        self.message_user(
            request, _("Mass command executed successfully."), messages.SUCCESS
        )
        return redirect(
            f"admin:{self.opts.app_label}_{self.opts.model_name}_change", batch.pk
        )

    @staticmethod
    def _get_uuid(value):
        try:
            return str(UUID(str(value)))
        except (AttributeError, TypeError, ValueError):
            return ""

    @staticmethod
    def _get_pk_list(source, name):
        pks = (
            BatchCommandAdmin._get_uuid(pk) for pk in source.get(name, "").split(",")
        )
        return [pk for pk in pks if pk]

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return fields + list(self.__class__.readonly_fields)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(_affected_devices=Count("batch_commands", distinct=True))
        )

    def get_object(self, request, object_id, from_field=None):
        """Avoids duplicating queries in change_view custom logic"""
        cache_attr = f"_cached_object_{object_id}_{from_field}"
        if not hasattr(request, cache_attr):
            setattr(
                request, cache_attr, super().get_object(request, object_id, from_field)
            )
        return getattr(request, cache_attr)

    def _get_commands(self, request, obj):
        qs = Command.objects.filter(batch_command=obj).select_related("device")
        return BatchCommand.scope_commands(qs, request.user)

    @admin.display(description=_("organization"), ordering="organization")
    def organization_display(self, obj):
        if obj.organization:
            return obj.organization.name
        # TODO: Will return Shared systemwide (no organization) after
        # https://github.com/openwisp/openwisp-users/issues/238
        return _("All")

    @admin.display(description=_("status"))
    def colored_status(self, obj):
        css_class = f"command-status {obj.status}"
        return format_html(
            '<span class="{0}">{1}</span>',
            css_class,
            obj.get_status_display(),
        )

    @admin.display(description=_("input"))
    def formatted_input(self, obj):
        if not obj.input:
            return "-"
        if obj.type == "change_password":
            return "********"
        return self._describe_input(obj.input) or "-"

    @admin.display(description=_("affected devices"), ordering="_affected_devices")
    def affected_devices(self, obj):
        count = getattr(obj, "_affected_devices", None)
        if count is None:
            count = obj.affected_devices
        return count

    @admin.display(description=_("skipped devices"))
    def display_skipped_devices(self, obj):
        if not obj.skipped_count:
            return "-"
        rows = obj.get_skipped_preview()
        lines = [str(obj.skipped_count)]
        lines += [
            format_html("{}: {}", row["device_name"], row["output"]) for row in rows
        ]
        if len(rows) < obj.skipped_count:
            lines.insert(-1, "\u2026")
        return format_html(
            '<div class="skipped-devices-list">{}</div>',
            format_html_join(mark_safe("<br>"), "{}", ((line,) for line in lines)),
        )

    def _build_filter_specs(
        self,
        request,
        obj,
        current_status,
        current_location=None,
        current_group=None,
        current_org=None,
    ):
        """Builds the filters of the command table.

        The table is not a changelist, so Django does not build its filters:
        each one is a title and a list of choices, and every choice carries
        the query string which applies it. Filters which cannot narrow the
        table are left out.
        """
        filter_specs = []
        params = request.GET.copy()
        # the filtered table is shorter, so the page being viewed may not
        # exist in it: every choice starts again from the first page
        params.pop("page", None)

        def _make_choice(current_value, display, param_name, value):
            q = params.copy()
            q.pop(param_name, None)
            if value:
                q[param_name] = value
            qs = q.urlencode()
            query_string = f"?{qs}"
            return {
                "display": display,
                "selected": current_value == value,
                "query_string": query_string,
            }

        # the statuses a command can have, plus "skipped" for the devices
        # no command was created for and "All" to clear the filter
        status_choices = []
        for status_value, display_name in (
            (("", _("All")),) + Command.STATUS_CHOICES + (("skipped", _("skipped")),)
        ):
            status_choices.append(
                _make_choice(current_status, display_name, "status", status_value)
            )
        filter_specs.append(SimpleNamespace(title=_("status"), choices=status_choices))
        # the locations and groups offered are those of the devices of the
        # mass command, and only those the user is allowed to see
        devices = obj.devices.all()
        locations = Location.objects.filter(
            devicelocation__content_object__in=devices
        ).distinct()
        groups = DeviceGroup.objects.filter(device__in=devices).distinct()
        if obj.organization_id:
            locations = locations.filter(organization_id=obj.organization_id)
            groups = groups.filter(organization_id=obj.organization_id)
        if not request.user.is_superuser:
            locations = locations.filter(
                organization_id__in=request.user.organizations_managed
            )
            groups = groups.filter(
                organization_id__in=request.user.organizations_managed
            )
        # a mass command sent to a single location: every row already has
        # that location, so the filter is not created
        location_spec = None
        if not obj.location_id:
            location_spec = self._build_related_filter(
                _("location"),
                "location_id",
                current_location or "",
                locations.values_list("id", "name"),
                _make_choice,
            )
        if location_spec:
            filter_specs.append(location_spec)
        # the same when the mass command was sent to a single device group
        group_spec = None
        if not obj.group_id:
            group_spec = self._build_related_filter(
                _("device group"),
                "group_id",
                current_group or "",
                groups.values_list("id", "name"),
                _make_choice,
            )
        if group_spec:
            filter_specs.append(group_spec)
        # devices of different organizations only meet in a mass command
        # which is system wide, and those are triggered by superusers only
        if request.user.is_superuser and not obj.organization_id:
            org_spec = self._build_related_filter(
                _("organization"),
                "organization_id",
                current_org or "",
                Organization.objects.filter(device__in=devices)
                .distinct()
                .values_list("id", "name"),
                _make_choice,
            )
            if org_spec:
                filter_specs.append(org_spec)
        return filter_specs

    def _build_related_filter(self, title, param_name, current_value, qs, make_choice):
        choices = [make_choice(current_value, _("All"), param_name, "")]
        for obj_id, obj_name in qs:
            if obj_id:
                choices.append(
                    make_choice(current_value, obj_name, param_name, str(obj_id))
                )
        if len(choices) <= 1:
            return None
        return SimpleNamespace(title=title, choices=choices)

    @staticmethod
    def _command_row(command):
        return {
            "device_name": command.device.name,
            "device": command.device.pk,
            "status": command.status,
            "status_display": command.get_status_display(),
            "output": command.output_preview,
            "modified_display": format_localized_datetime(command.modified),
            "is_skipped": False,
        }

    def _paginate_commands(
        self, batch, commands_qs, skipped_items, page_param, per_page=None
    ):
        """Returns one page of rows without loading the whole batch in memory.
        Commands keep the ordering of ``AbstractCommand.Meta`` ("created"),
        so the newest is always last and the change page can append results
        live. Skipped devices are not Command rows, they come as a list and
        follow the commands.
        """
        per_page = per_page or self.device_commands_per_page
        commands_count = commands_qs.count()
        total = commands_count + len(skipped_items)
        paginator = Paginator(range(total), per_page)
        try:
            page_obj = paginator.page(page_param or 1)
        except (PageNotAnInteger, EmptyPage):
            page_obj = paginator.page(1)
        start = (page_obj.number - 1) * per_page
        end = start + per_page
        commands_end = min(end, commands_count)
        rows = [
            self._command_row(command) for command in commands_qs[start:commands_end]
        ]
        skipped_start = max(0, start - commands_count)
        skipped_end = max(0, end - commands_count)
        rows += batch.get_skipped_rows(skipped_start, skipped_end, items=skipped_items)
        return page_obj, paginator, rows

    def _get_active_filters(self, request):
        return {
            "q": request.GET.get("q", ""),
            "status": request.GET.get("status", ""),
            "location_id": self._get_uuid(request.GET.get("location_id", "")),
            "group_id": self._get_uuid(request.GET.get("group_id", "")),
            "organization_id": self._get_uuid(request.GET.get("organization_id", "")),
        }

    def change_view(self, request, object_id, form_url="", extra_context=None):
        extra_context = extra_context or {}
        obj = self.get_object(request, object_id)
        if obj:
            commands_qs = self._get_commands(request, obj)
            filters = self._get_active_filters(request)
            commands_qs = obj.filter_commands(commands_qs, filters)
            skipped_items = []
            if obj.skipped_count and filters["status"] in ("", "skipped"):
                skipped_items = obj.filter_skipped_items(filters)
            page_obj, paginator, commands = self._paginate_commands(
                obj, commands_qs, skipped_items, request.GET.get("page", 1)
            )
            filter_specs = self._build_filter_specs(
                request,
                obj,
                filters["status"],
                current_location=filters["location_id"],
                current_group=filters["group_id"],
                current_org=filters["organization_id"],
            )
            extra_context.update(
                {
                    "commands": commands,
                    "page_obj": page_obj,
                    "paginator": paginator,
                    "filter_specs": filter_specs,
                    "has_active_filters": any(
                        value for key, value in filters.items() if key != "q"
                    ),
                    "device_opts": Device._meta,
                    "status_labels": {
                        status: str(label)
                        for status, label in (
                            *BatchCommand.STATUS_CHOICES,
                            *Command.STATUS_CHOICES,
                            ("skipped", _("skipped")),
                        )
                    },
                }
            )
        return super().change_view(request, object_id, extra_context=extra_context)

    @staticmethod
    @MultitenantAdminMixin.allow_disabled_organizations
    @admin.action(description=_("Execute mass command"), permissions=["change"])
    def execute_mass_command_admin_action(modeladmin, request, queryset):
        """Second entry point of the mass command workflow: the devices are
        picked one by one instead of being matched by organization, group or
        location. The selection reaches the first step in a hidden field and
        is then saved with the wizard, so it cannot leak into another wizard
        or outlive it.
        """
        batch_admin = modeladmin.admin_site.get_model_admin(BatchCommand)
        batch_admin._check_add_permission(request)
        skipped = queryset.filter(organization__is_active=False).count()
        eligible = Device.filter_operational(queryset)
        organization_count = (
            eligible.order_by().values("organization_id").distinct().count()
        )
        if not organization_count:
            modeladmin.message_user(
                request,
                batch_admin._with_skipped_message(
                    _("No devices match the specified criteria."), skipped
                ),
                messages.ERROR,
            )
            return HttpResponseRedirect(request.get_full_path())
        if organization_count > 1:
            if (
                request.user.is_superuser
                and not Device.objects.exclude(pk__in=queryset.values("pk")).exists()
            ):
                return batch_admin._render_execute_page(
                    request,
                    BatchCommandExecutionForm(request=request, system_wide=True),
                    skipped=skipped,
                )
            modeladmin.message_user(
                request,
                batch_admin._with_skipped_message(
                    _("All devices must belong to the same organization."), skipped
                ),
                messages.ERROR,
            )
            return HttpResponseRedirect(request.get_full_path())
        form = BatchCommandExecutionForm(
            request=request,
            device_ids=[str(pk) for pk in eligible.values_list("pk", flat=True)],
        )
        return batch_admin._render_execute_page(request, form, skipped=skipped)


admin.site.register(BatchCommand, BatchCommandAdmin)
DeviceAdmin.actions += [BatchCommandAdmin.execute_mass_command_admin_action]
