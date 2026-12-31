from django.contrib import admin
from django.contrib.admin.utils import NestedObjects
from django.core.exceptions import ValidationError
from django.db import router
from django.forms.models import BaseInlineFormSet
from django.urls import reverse
from django.utils.html import format_html
from django.utils.text import capfirst
from django.utils.translation import gettext_lazy as _
from openwisp_ipam.admin import IpAddressAdmin as BaseIpAddressAdmin
from openwisp_ipam.admin import SubnetAdmin as BaseSubnetAdmin
from swapper import load_model

from openwisp_controller.config.admin import DeviceAdmin
from openwisp_users.multitenancy import MultitenantAdminMixin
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


def affected_devices_link(rule):
    url = reverse(
        f"admin:{Device._meta.app_label}_{Device._meta.model_name}_changelist"
    )
    return format_html(
        '<a href="{}?subnet_division_rule={}">{}</a>',
        url,
        rule.pk,
        _("view affected devices"),
    )


class SubnetDivisionRuleInlineFormSet(BaseInlineFormSet):
    """
    Shows an error when deleting a rule which is used by device
    configurations from the subnet page, where rules are edited inline.
    Without this, the deletion would only be refused by the model after
    the form had been accepted.
    """

    def clean(self):
        super().clean()
        for form in self.forms:
            if not form.instance.pk or not form.cleaned_data.get("DELETE"):
                continue
            try:
                form.instance.validate_deletion()
            except ValidationError as error:
                raise ValidationError(
                    format_html(
                        "{} ({})",
                        error.message,
                        affected_devices_link(form.instance),
                    )
                )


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

    def get_deleted_objects(self, objs, request):
        deleted_objects, model_count, perms_needed, protected = (
            super().get_deleted_objects(objs, request)
        )
        # Deleting a subnet also deletes the rules of the subnet and of its
        # child subnets, which is refused while they are used by device
        # configurations. Listing those rules as protected makes the
        # confirmation page explain why the deletion is not possible.
        collector = NestedObjects(using=router.db_for_write(self.model))
        collector.collect(objs)
        rule_ids = [
            rule.pk for rule in collector.model_objs.get(SubnetDivisionRule, [])
        ]
        rules = SubnetDivisionRule.objects.filter(pk__in=rule_ids)
        for rule in SubnetDivisionRule.filter_in_use(rules):
            protected.append(
                format_html(
                    "{}: {} ({})",
                    capfirst(SubnetDivisionRule._meta.verbose_name),
                    rule.label,
                    affected_devices_link(rule),
                )
            )
        return deleted_objects, model_count, perms_needed, protected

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
