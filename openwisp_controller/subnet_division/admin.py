from django.contrib import admin, messages
from django.contrib.admin.actions import delete_selected as django_delete_selected
from django.core.exceptions import ValidationError
from django.db import transaction
from django.forms.models import BaseInlineFormSet
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from openwisp_ipam.admin import IpAddressAdmin as BaseIpAddressAdmin
from openwisp_ipam.admin import SubnetAdmin as BaseSubnetAdmin
from swapper import load_model

from openwisp_controller.config.admin import DeviceAdmin
from openwisp_users.multitenancy import MultitenantAdminMixin, MultitenantOrgFilter
from openwisp_utils.admin import HelpTextStackedInline, TimeReadonlyAdminMixin

from . import settings as app_settings
from .filters import (
    DeviceFilter,
    DeviceSubnetDivisionRuleFilter,
    SubnetDivisionRuleFilter,
    SubnetFilter,
    VpnFilter,
)

SubnetDivisionRule = load_model("subnet_division", "SubnetDivisionRule")
SubnetDivisionIndex = load_model("subnet_division", "SubnetDivisionIndex")
Subnet = load_model("openwisp_ipam", "Subnet")
IpAddress = load_model("openwisp_ipam", "IpAddress")
Device = load_model("config", "Device")


def affected_devices_url(rule):
    return (
        reverse(f"admin:{Device._meta.app_label}_{Device._meta.model_name}_changelist")
        + f"?subnet_division_rule={rule.pk}"
    )


# caps how many affected-device links an error message lists
IN_USE_LINKS_LIMIT = 10


def in_use_rules_message(message, rules_queryset):
    """Appends links to the devices of the in-use rules to ``message``.

    The rules are bounded by the caller's queryset and further capped,
    so the message never embeds an unbounded list.
    """
    rules = list(
        SubnetDivisionRule.filter_in_use(rules_queryset).order_by("label")[
            : IN_USE_LINKS_LIMIT + 1
        ]
    )
    truncated = len(rules) > IN_USE_LINKS_LIMIT
    links = format_html_join(
        ", ",
        '<a href="{}">{}</a>',
        (
            (affected_devices_url(rule), rule.label)
            for rule in rules[:IN_USE_LINKS_LIMIT]
        ),
    )
    message = format_html("{} {}", message, links)
    if truncated:
        message = format_html(
            "{} {}",
            message,
            _("Only the first %(limit)s rules are listed.")
            % {"limit": IN_USE_LINKS_LIMIT},
        )
    return message


class SubnetDivisionRuleInlineFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        for form in self.forms:
            if not form.cleaned_data.get("DELETE") or not form.instance.pk:
                continue
            try:
                form.instance.validate_deletion()
            except ValidationError as error:
                if not SubnetDivisionRule.is_in_use_error(error):
                    raise
                raise ValidationError(
                    format_html(
                        '{} <a href="{}">{}</a>',
                        error.message,
                        affected_devices_url(form.instance),
                        _("View affected devices"),
                    ),
                    code=SubnetDivisionRule.in_use_error_code,
                ) from None


class SubnetDivisionRuleInlineAdmin(
    MultitenantAdminMixin, TimeReadonlyAdminMixin, HelpTextStackedInline
):
    model = SubnetDivisionRule
    formset = SubnetDivisionRuleInlineFormSet
    extra = 0
    help_text = {
        "text": _(
            "Please keep in mind that once the subnet division rule is created "
            'changing "Size", "Number of Subnets" or decreasing '
            '"Number of IPs" will not be possible.'
        ),
        "documentation_url": (
            "https://openwisp.io/docs/stable/controller/user/subnet-division-rules.html"
            "#limitations-of-subnet-division-rules"
        ),
    }

    class Media:
        js = ["admin/js/jquery.init.js", "subnet-division/js/subnet-division.js"]


@admin.register(SubnetDivisionRule)
class SubnetDivisionRuleAdmin(
    MultitenantAdminMixin, TimeReadonlyAdminMixin, admin.ModelAdmin
):
    list_display = ["label", "organization", "type", "master_subnet"]
    list_filter = [MultitenantOrgFilter, "type"]
    search_fields = ["label"]
    actions = ["delete_selected"]
    multitenant_shared_relations = ("master_subnet",)
    # fields which cannot change once the rule exists, the model rejects
    # changes to them (see _validate_existing_fields)
    readonly_fields_after_creation = ("master_subnet", "size", "number_of_subnets")

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj=obj))
        if obj is not None:
            readonly_fields += [
                field
                for field in self.readonly_fields_after_creation
                if field not in readonly_fields
            ]
        return readonly_fields

    def _in_use_error(self, request, obj):
        messages.error(
            request,
            format_html(
                _(
                    "This subnet division rule is used by device "
                    "configurations and cannot be deleted. "
                    '<a href="{}">View affected devices</a>'
                ),
                affected_devices_url(obj),
            ),
        )

    def _bulk_in_use_error(self, request, queryset):
        """Reports in-use rules with a link to their affected devices."""
        messages.error(
            request,
            in_use_rules_message(
                _(
                    "The following subnet division rules are used by device "
                    "configurations and cannot be deleted:"
                ),
                queryset,
            ),
        )

    def delete_view(self, request, object_id, extra_context=None):
        # Warn on the confirmation page already, instead of only after
        # the user confirms a deletion which is going to be refused.
        if request.method == "GET":
            obj = self.get_object(request, object_id)
            if (
                obj is not None
                and SubnetDivisionRule.filter_in_use(
                    SubnetDivisionRule.objects.filter(pk=obj.pk)
                ).exists()
            ):
                self._in_use_error(request, obj)
        try:
            # The deletion and its log entry are wrapped in a transaction so
            # that a refusal rolls back both before the error is reported.
            with transaction.atomic():
                return super().delete_view(
                    request, object_id, extra_context=extra_context
                )
        except ValidationError as e:
            if not SubnetDivisionRule.is_in_use_error(e):
                raise
            obj = self.get_object(request, object_id)
            if obj is not None:
                self._in_use_error(request, obj)
            return HttpResponseRedirect(
                reverse(
                    f"admin:{self.opts.app_label}_{self.opts.model_name}_changelist"
                )
            )

    @admin.action(
        description=django_delete_selected.short_description, permissions=["delete"]
    )
    def delete_selected(self, request, queryset):
        # warn on the confirmation step, before "post" is submitted
        if not request.POST.get("post") and (
            SubnetDivisionRule.filter_in_use(queryset).exists()
        ):
            self._bulk_in_use_error(request, queryset)
        try:
            with transaction.atomic():
                return django_delete_selected(self, request, queryset)
        except ValidationError as e:
            if not SubnetDivisionRule.is_in_use_error(e):
                raise
            self._bulk_in_use_error(request, queryset)


# Monkey patching DeviceAdmin to allow filtering using subnet
DeviceAdmin.list_filter.append(SubnetFilter)
DeviceAdmin.list_filter.append(DeviceSubnetDivisionRuleFilter)

# NOTE: Monkey patching SubnetAdmin didn't work for adding readonly_field
# to change_view because of TimeReadonlyAdminMixin.

admin.site.unregister(Subnet)
admin.site.unregister(IpAddress)


@admin.register(Subnet)
class SubnetAdmin(BaseSubnetAdmin):
    list_filter = BaseSubnetAdmin.list_filter + [
        SubnetDivisionRuleFilter,
        VpnFilter,
        DeviceFilter,
    ]
    inlines = [SubnetDivisionRuleInlineAdmin] + list(BaseSubnetAdmin.inlines)
    list_display = BaseSubnetAdmin.list_display
    list_display.insert(list_display.index("created"), "related_device")
    actions = ["delete_selected"]

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        try:
            with transaction.atomic():
                return super().changeform_view(
                    request,
                    object_id=object_id,
                    form_url=form_url,
                    extra_context=extra_context,
                )
        except ValidationError as error:
            if not SubnetDivisionRule.is_in_use_error(error):
                raise
            rule = SubnetDivisionRule.filter_in_use(
                SubnetDivisionRule.objects.filter(master_subnet_id=object_id)
            ).first()
            if rule is not None:
                messages.error(
                    request,
                    format_html(
                        '{} <a href="{}">{}</a>',
                        error.message,
                        affected_devices_url(rule),
                        _("View affected devices"),
                    ),
                )
            return HttpResponseRedirect(
                reverse(
                    f"admin:{self.opts.app_label}_{self.opts.model_name}_change",
                    args=[object_id],
                )
            )

    @admin.action(
        description=django_delete_selected.short_description, permissions=["delete"]
    )
    def delete_selected(self, request, queryset):
        # warn on the confirmation step, before "post" is submitted
        if not request.POST.get("post") and self._has_in_use_rules(queryset):
            messages.error(request, self._in_use_message(queryset))
        try:
            with transaction.atomic():
                return django_delete_selected(self, request, queryset)
        except ValidationError as e:
            if not SubnetDivisionRule.is_in_use_error(e):
                raise
            messages.error(request, self._in_use_message(queryset))

    @staticmethod
    def _rules_of(subnets):
        """Rules of ``subnets`` and of their descendants.

        Deleting a subnet cascades to its child subnets, so the rules of
        any descendant can block the deletion as well.
        """
        subnet_ids = set(subnets.values_list("pk", flat=True))
        children = subnet_ids
        while children:
            children = set(
                Subnet.objects.filter(master_subnet__in=children)
                .exclude(pk__in=subnet_ids)
                .values_list("pk", flat=True)
            )
            subnet_ids |= children
        return SubnetDivisionRule.objects.filter(master_subnet__in=subnet_ids)

    def _in_use_message(self, subnets):
        return in_use_rules_message(
            _(
                "Subnets cannot be deleted while their subnet division rules "
                "are used by device configurations:"
            ),
            self._rules_of(subnets),
        )

    def _has_in_use_rules(self, subnets):
        return SubnetDivisionRule.filter_in_use(self._rules_of(subnets)).exists()

    def delete_view(self, request, object_id, extra_context=None):
        # get_object() returns None for unknown or malformed ids,
        # those are left to the default view
        obj = self.get_object(request, object_id)
        subnets = Subnet.objects.filter(pk=obj.pk) if obj else Subnet.objects.none()
        if request.method == "GET" and self._has_in_use_rules(subnets):
            messages.error(request, self._in_use_message(subnets))
        # Deleting a subnet cascades to its subnet division rules, which
        # refuse the deletion when they are in use. Without this the
        # ValidationError would propagate out of the request as a server
        # error instead of being reported to the user.
        try:
            with transaction.atomic():
                return super().delete_view(
                    request, object_id, extra_context=extra_context
                )
        except ValidationError as e:
            if not SubnetDivisionRule.is_in_use_error(e):
                raise
            messages.error(request, self._in_use_message(subnets))
            return HttpResponseRedirect(
                reverse(
                    f"admin:{self.opts.app_label}_{self.opts.model_name}_change",
                    args=[object_id],
                )
            )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        subnet_division_index_qs = (
            SubnetDivisionIndex.objects.filter(
                subnet_id__in=qs.filter(master_subnet__isnull=False).values("id"),
                ip__isnull=True,
            )
            .select_related("config__device")
            .values_list("subnet_id", "config__device__name")
        )
        self._lookup = {}
        for subnet_id, device_name in subnet_division_index_qs:
            self._lookup[subnet_id] = device_name

        if app_settings.HIDE_GENERATED_SUBNETS:
            qs = qs.exclude(
                id__in=SubnetDivisionIndex.objects.filter(
                    ip__isnull=True, subnet__isnull=False
                ).values_list("subnet_id")
            )

        return qs

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj is not None and "related_device" not in fields:
            fields = ("related_device",) + fields
        return fields

    def related_device(self, obj):
        app_label = Device._meta.app_label
        url = reverse(f"admin:{app_label}_device_changelist")
        if obj.master_subnet is None:
            return format_html(
                '<a href="{}?subnet={}">{}</a>',
                url,
                str(obj.subnet),
                _("See all devices"),
            )
        else:
            if obj.id in self._lookup:
                return format_html(
                    '<a href="{}?subnet={}">{}</a>',
                    url,
                    str(obj.subnet),
                    self._lookup[obj.id],
                )

    def has_change_permission(self, request, obj=None):
        permission = super().has_change_permission(request, obj)
        if not obj:
            return permission
        automated = SubnetDivisionIndex.objects.filter(subnet_id=obj.id).exists()
        return permission and not automated


@admin.register(IpAddress)
class IpAddressAdmin(BaseIpAddressAdmin):
    def get_queryset(self, request):
        qs = super().get_queryset(request)

        if app_settings.HIDE_GENERATED_SUBNETS:
            qs = qs.exclude(
                id__in=SubnetDivisionIndex.objects.filter(ip__isnull=False).values_list(
                    "ip_id"
                )
            )
        return qs

    def has_change_permission(self, request, obj=None):
        permission = super().has_change_permission(request, obj)
        if not obj:
            return permission
        automated = SubnetDivisionIndex.objects.filter(ip_id=obj.id).exists()
        return permission and not automated
