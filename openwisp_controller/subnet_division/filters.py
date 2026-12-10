from ipaddress import ip_address, ip_network

from django.contrib import admin, messages
from django.utils.translation import gettext_lazy as _
from swapper import load_model

from openwisp_controller.config.utils import (
    filter_ipam_queryset,
    get_devices_for_ip_queryset,
    get_devices_for_subnet_queryset,
)
from openwisp_utils.admin_theme.filters import AutocompleteFilter, SimpleInputFilter

from . import settings as app_settings

SubnetDivisionIndex = load_model("subnet_division", "SubnetDivisionIndex")
SubnetDivisionRule = load_model("subnet_division", "SubnetDivisionRule")
IpAddress = load_model("openwisp_ipam", "IpAddress")
Subnet = load_model("openwisp_ipam", "Subnet")
Vpn = load_model("config", "Vpn")


class SubnetDivisionRuleFilter(admin.SimpleListFilter):
    title = _("Subnet division rule type")
    parameter_name = "rule_type"

    def lookups(self, request, model_admin):
        return SubnetDivisionRule.type.field.get_choices(include_blank=False)

    def queryset(self, request, queryset):
        if self.value() is not None:
            return queryset.filter(
                id__in=SubnetDivisionRule.objects.filter(type=self.value()).values_list(
                    "master_subnet_id"
                )
            )


class SubnetFilter(SimpleInputFilter):
    parameter_name = "subnet"
    title = _("subnet")

    def queryset(self, request, queryset):
        value = (self.value() or "").strip()
        if not value:
            return queryset
        try:
            subnet_qs = filter_ipam_queryset(
                Subnet.objects.all(),
                value=value,
                parser=lambda val: ip_network(val, strict=False),
                field="subnet",
                request=request,
                org_field="organization",
            )
        except ValueError:
            messages.error(request, _("Invalid subnet."))
            return queryset.none()
        return queryset.filter(get_devices_for_subnet_queryset(subnet_qs)).distinct()


class IpAddressFilter(SimpleInputFilter):
    """
    Filters Device queryset for input IP address
    using SubnetDivisionIndex and VpnClient
    """

    parameter_name = "ip_address"
    title = _("IP address")

    def queryset(self, request, queryset):
        value = (self.value() or "").strip()
        if not value:
            return queryset
        try:
            ip_qs = filter_ipam_queryset(
                IpAddress.objects.all(),
                value=value,
                parser=ip_address,
                field="ip_address",
                request=request,
                org_field="subnet__organization",
            )
        except ValueError:
            messages.error(request, _("Invalid IP address."))
            return queryset.none()
        return queryset.filter(get_devices_for_ip_queryset(ip_qs)).distinct()


class DeviceFilter(SimpleInputFilter):
    """
    Filters Subnet queryset for input device name
    using SubnetDivisionIndex
    """

    parameter_name = "device"
    title = _("device name")

    def queryset(self, request, queryset):
        if self.value() is not None:
            return queryset.filter(
                id__in=SubnetDivisionIndex.objects.filter(
                    config__device__name=self.value()
                ).values_list("subnet_id")
            )


class VpnFilter(AutocompleteFilter):
    """
    Filters Subnet by VPN
    autocomplete on inverse relation
    """

    title = _("VPN Server")
    field_name = "vpn"
    parameter_name = "vpn"


class SubnetListFilter(admin.RelatedFieldListFilter):
    def field_choices(self, field, request, model_admin):
        if app_settings.HIDE_GENERATED_SUBNETS and field.name == "subnet":
            return field.get_choices(
                include_blank=False,
                limit_choices_to={
                    "id__in": Subnet.objects.exclude(
                        id__in=SubnetDivisionIndex.objects.filter(
                            ip__isnull=True, subnet__isnull=False
                        ).values_list("subnet_id")
                    )
                },
            )
        choices = super().field_choices(field, request, model_admin)
        return choices
