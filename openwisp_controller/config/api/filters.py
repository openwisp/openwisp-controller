from ipaddress import ip_address, ip_network
from uuid import UUID

from django.utils.translation import gettext_lazy as _
from django_filters import rest_framework as filters
from django_filters.rest_framework import DjangoFilterBackend
from django_filters.utils import translate_validation
from rest_framework.exceptions import ValidationError
from swapper import load_model

from openwisp_users.api.filters import OrganizationManagedFilter

from ..utils import (
    filter_ipam_queryset,
    get_devices_for_ip_queryset,
    get_devices_for_subnet_queryset,
)

Template = load_model("config", "Template")
Vpn = load_model("config", "Vpn")
Device = load_model("config", "Device")
DeviceGroup = load_model("config", "DeviceGroup")
IpAddress = load_model("openwisp_ipam", "IpAddress")
Subnet = load_model("openwisp_ipam", "Subnet")


def _has_subnet_division():
    return (
        load_model("subnet_division", "SubnetDivisionIndex", required=False) is not None
    )


class BaseConfigAPIFilter(OrganizationManagedFilter):
    def _set_valid_filterform_lables(self):
        # When not filtering on a model field, an error message
        # with the label "[invalid_name]" will be displayed in filter form.
        # To avoid this error, we need to provide the label explicitly.
        raise NotImplementedError


class TemplateListFilter(BaseConfigAPIFilter):
    created__gte = filters.DateTimeFilter(
        field_name="created",
        lookup_expr="gte",
    )
    created__lt = filters.DateTimeFilter(
        field_name="created",
        lookup_expr="lt",
    )

    def _set_valid_filterform_lables(self):
        self.filters["backend"].label = _("Template backend")
        self.filters["type"].label = _("Template type")

    def __init__(self, *args, **kwargs):
        super(TemplateListFilter, self).__init__(*args, **kwargs)
        self._set_valid_filterform_lables()

    class Meta(BaseConfigAPIFilter.Meta):
        model = Template
        fields = BaseConfigAPIFilter.Meta.fields + [
            "backend",
            "type",
            "default",
            "required",
            "created",
        ]


class VPNListFilter(BaseConfigAPIFilter):
    def _set_valid_filterform_lables(self):
        self.filters["backend"].label = _("VPN Backend")
        self.filters["subnet"].label = _("VPN Subnet")

    def __init__(self, *args, **kwargs):
        super(VPNListFilter, self).__init__(*args, **kwargs)
        self._set_valid_filterform_lables()

    class Meta(BaseConfigAPIFilter.Meta):
        model = Vpn
        fields = BaseConfigAPIFilter.Meta.fields + ["backend", "subnet"]


class DeviceListFilterBackend(DjangoFilterBackend):
    def _filter_with_stripped_templates(self, request, queryset, view):
        filterset_class = self.get_filterset_class(view, queryset)
        if filterset_class is None:
            return queryset
        kwargs = self.get_filterset_kwargs(request, queryset, view)
        data = kwargs["data"].copy()
        data.pop("config__templates", None)
        kwargs["data"] = data
        filterset = filterset_class(**kwargs)
        if not filterset.is_valid() and self.raise_exception:
            raise translate_validation(filterset.errors)
        return filterset.qs

    def filter_queryset(self, request, queryset, view):
        """
        Validate that the request parameters contain
        a valid configuration template uuid format
        """
        if "config__templates" in request.query_params:
            config_template_uuid = (
                request.query_params.get("config__templates") or ""
            ).strip()
            if config_template_uuid:
                try:
                    # Attempt to convert the uuid string to a UUID object
                    config_template_uuid_obj = UUID(config_template_uuid)
                except ValueError:
                    raise ValidationError(
                        {"config__templates": _("Invalid UUID format")}
                    )
                queryset = queryset.filter(config__templates=config_template_uuid_obj)
            return self._filter_with_stripped_templates(request, queryset, view)
        return super().filter_queryset(request, queryset, view)


class DeviceListFilter(BaseConfigAPIFilter):
    mac_address = filters.CharFilter(
        field_name="mac_address",
        lookup_expr="icontains",
    )
    name = filters.CharFilter(
        field_name="name",
        lookup_expr="icontains",
    )
    ip_address = filters.CharFilter(
        method="filter_ip_address",
        label=_("IP address"),
    )
    subnet = filters.CharFilter(
        method="filter_subnet",
        label=_("Subnet"),
    )
    created__gte = filters.DateTimeFilter(
        field_name="created",
        lookup_expr="gte",
    )
    created__lt = filters.DateTimeFilter(
        field_name="created",
        lookup_expr="lt",
    )

    def _filter_by_ipam(
        self,
        queryset,
        name,
        value,
        ipam_queryset,
        parser,
        field,
        org_field,
        error_message,
        conditions_getter,
    ):
        """Filter devices via an org-scoped IPAM queryset for IP or subnet lookups."""
        try:
            filtered_qs = filter_ipam_queryset(
                ipam_queryset,
                value=value,
                parser=parser,
                field=field,
                request=self.request,
                org_field=org_field,
            )
        except ValueError:
            raise ValidationError({name: error_message})
        conditions = conditions_getter(
            filtered_qs, include_subnet_division=_has_subnet_division()
        )
        return queryset.filter(conditions).distinct()

    def filter_ip_address(self, queryset, name, value):
        return self._filter_by_ipam(
            queryset,
            name,
            value,
            ipam_queryset=IpAddress.objects.all(),
            parser=ip_address,
            field="ip_address",
            org_field="subnet__organization",
            error_message=_("Enter a valid IP address or UUID."),
            conditions_getter=get_devices_for_ip_queryset,
        )

    def filter_subnet(self, queryset, name, value):
        return self._filter_by_ipam(
            queryset,
            name,
            value,
            ipam_queryset=Subnet.objects.all(),
            parser=lambda val: ip_network(val, strict=False),
            field="subnet",
            org_field="organization",
            error_message=_("Enter a valid subnet CIDR or UUID."),
            conditions_getter=get_devices_for_subnet_queryset,
        )

    def _set_valid_filterform_lables(self):
        self.filters["group"].label = _("Device group")
        self.filters["config__templates"].label = _("Config template")
        self.filters["config__status"].label = _("Config status")
        self.filters["config__backend"].label = _("Config backend")

    def __init__(self, *args, **kwargs):
        super(DeviceListFilter, self).__init__(*args, **kwargs)
        self._set_valid_filterform_lables()

    class Meta(BaseConfigAPIFilter.Meta):
        model = Device
        fields = BaseConfigAPIFilter.Meta.fields + [
            "name",
            "mac_address",
            "config__status",
            "config__backend",
            "config__templates",
            "group",
            "created",
        ]


class DeviceGroupListFilter(BaseConfigAPIFilter):
    # Using filter query param name `empty`
    # which is similar to admin filter
    empty = filters.BooleanFilter(field_name="device", method="filter_device")

    def filter_device(self, queryset, name, value):
        # Returns list of device groups that have devicelocation objects
        return queryset.exclude(device__isnull=value).distinct()

    def _set_valid_filterform_lables(self):
        self.filters["empty"].label = _("Has devices?")

    def __init__(self, *args, **kwargs):
        super(DeviceGroupListFilter, self).__init__(*args, **kwargs)
        self._set_valid_filterform_lables()

    class Meta(BaseConfigAPIFilter.Meta):
        model = DeviceGroup
