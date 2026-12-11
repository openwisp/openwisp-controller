from django.contrib import admin
from django.db.models import CharField, OuterRef, Subquery, UUIDField
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils.html import format_html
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
    IpAddressFilter,
    SubnetDivisionRuleFilter,
    SubnetFilter,
    VpnFilter,
)

SubnetDivisionRule = load_model("subnet_division", "SubnetDivisionRule")
SubnetDivisionIndex = load_model("subnet_division", "SubnetDivisionIndex")
Subnet = load_model("openwisp_ipam", "Subnet")
IpAddress = load_model("openwisp_ipam", "IpAddress")
Device = load_model("config", "Device")
VpnClient = load_model("config", "VpnClient")


class SubnetDivisionRuleInlineAdmin(
    MultitenantAdminMixin, TimeReadonlyAdminMixin, HelpTextStackedInline
):
    model = SubnetDivisionRule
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


# Monkey patching DeviceAdmin to allow filtering using subnet and IP address
DeviceAdmin.list_filter.extend([SubnetFilter, IpAddressFilter])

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
                str(obj.pk),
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
    list_display = list(BaseIpAddressAdmin.list_display)
    list_display.insert(list_display.index("created"), "related_device")

    def _build_device_subquery(self, model, field, extra_filters):
        return Subquery(
            model.objects.filter(ip_id=OuterRef("pk"), **extra_filters)
            .order_by("pk")
            .values(field)[:1]
        )

    def get_queryset(self, request):
        qs = super().get_queryset(request)

        if app_settings.HIDE_GENERATED_SUBNETS:
            qs = qs.exclude(
                id__in=SubnetDivisionIndex.objects.filter(ip__isnull=False).values_list(
                    "ip_id"
                )
            )
        org_filter = {}
        if not request.user.is_superuser:
            org_filter["config__device__organization_id__in"] = (
                request.user.organizations_managed
            )
        index_filters = {"config__isnull": False, **org_filter}
        return qs.annotate(
            _related_device_id=Coalesce(
                self._build_device_subquery(VpnClient, "config__device_id", org_filter),
                self._build_device_subquery(
                    SubnetDivisionIndex, "config__device_id", index_filters
                ),
                output_field=UUIDField(),
            ),
            _related_device_name=Coalesce(
                self._build_device_subquery(
                    VpnClient, "config__device__name", org_filter
                ),
                self._build_device_subquery(
                    SubnetDivisionIndex, "config__device__name", index_filters
                ),
                output_field=CharField(),
            ),
        )

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj is not None and "related_device" not in fields:
            fields = ("related_device",) + fields
        return fields

    def related_device(self, obj):
        device_id = getattr(obj, "_related_device_id", None)
        device_name = getattr(obj, "_related_device_name", None)
        if not device_id or not device_name:
            return None
        app_label = Device._meta.app_label
        url = reverse(f"admin:{app_label}_device_change", args=[device_id])
        return format_html('<a href="{}">{}</a>', url, device_name)

    related_device.short_description = _("related device")

    def has_change_permission(self, request, obj=None):
        permission = super().has_change_permission(request, obj)
        if not obj:
            return permission
        automated = SubnetDivisionIndex.objects.filter(ip_id=obj.id).exists()
        return permission and not automated
