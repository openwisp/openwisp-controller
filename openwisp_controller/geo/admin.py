import reversion
from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from django_loci.base.admin import (
    AbstractFloorPlanAdmin,
    AbstractFloorPlanForm,
    AbstractFloorPlanInline,
    AbstractLocationAdmin,
    AbstractLocationForm,
    AbstractObjectLocationForm,
    ObjectLocationMixin,
)
from swapper import load_model

from openwisp_controller.config import settings as config_app_settings
from openwisp_users.admin import OrganizationAdmin
from openwisp_users.multitenancy import MultitenantOrgFilter

from ..admin import MultitenantAdminMixin
from ..config.admin import (
    ConfigSettingsInline,
    DeactivatedDeviceReadOnlyMixin,
    DeviceAdminExportable,
    DeviceGroupAdmin,
)
from .estimated_location.service import EstimatedLocationService
from .exportable import GeoDeviceResource

DeviceGroupLocation = load_model("geo", "DeviceGroupLocation")
DeviceLocation = load_model("geo", "DeviceLocation")
FloorPlan = load_model("geo", "FloorPlan")
Location = load_model("geo", "Location")
OrganizationGeoSettings = load_model("geo", "OrganizationGeoSettings")


class FloorPlanForm(AbstractFloorPlanForm):
    class Meta(AbstractFloorPlanForm.Meta):
        model = FloorPlan
        exclude = ("organization",)  # automatically managed


class FloorPlanInline(AbstractFloorPlanInline):
    form = FloorPlanForm
    model = FloorPlan


class FloorPlanAdmin(MultitenantAdminMixin, AbstractFloorPlanAdmin):
    form = FloorPlanForm
    list_filter = [MultitenantOrgFilter, "created"]


FloorPlanAdmin.list_display.insert(1, "organization")


class _BaseOrgObjectLocationForm(AbstractObjectLocationForm):
    def _get_location_instance(self):
        location = super()._get_location_instance()
        location.organization_id = self.data.get("organization")
        return location

    def _get_floorplan_instance(self):
        floorplan = super()._get_floorplan_instance()
        floorplan.organization_id = self.data.get("organization")
        return floorplan


class ObjectLocationForm(_BaseOrgObjectLocationForm):
    class Meta(AbstractObjectLocationForm.Meta):
        model = DeviceLocation

    def save(self, commit=True):
        if self.instance._state.adding and self.instance.content_object_id:
            existing = DeviceLocation.objects.filter(
                content_object_id=self.instance.content_object_id
            ).first()
            if existing:
                data = self.cleaned_data
                has_manual_location = bool(
                    data.get("location") or data.get("name") or data.get("geometry")
                )
                if not has_manual_location:
                    return existing
                self.instance.pk = existing.pk
                self.instance._state.adding = False
        return super().save(commit=commit)

    def _get_initial_location(self):
        """
        Returns initial location for the device.

        Attempts to get the initial location by calling parent class method.
        If location is not found (e.g. when recovering a deleted device),
        returns None instead of raising Location.DoesNotExist.

        Returns:
            Location instance or None if location does not exist
        """
        try:
            return super()._get_initial_location()
        except Location.DoesNotExist:
            return None

    def _get_initial_floorplan(self):
        """
        Returns initial floorplan for the device.

        Attempts to get the initial floorplan by calling parent class method.
        If floorplan is not found (e.g. when recovering a deleted device),
        returns None instead of raising FloorPlan.DoesNotExist.

        Returns:
            FloorPlan instance or None if floorplan does not exist
        """
        try:
            return super()._get_initial_floorplan()
        except FloorPlan.DoesNotExist:
            return None


class LocationForm(AbstractLocationForm):
    class Meta(AbstractLocationForm.Meta):
        model = Location


class LocationAdmin(MultitenantAdminMixin, AbstractLocationAdmin):
    form = LocationForm
    inlines = [FloorPlanInline]
    list_select_related = ("organization",)
    change_form_template = "admin/geo/location/change_form.html"

    # Adding is_estimated field via 'get_' methods to allow testing in
    # isolation as class level insertions are evaluated at import time
    # making it unsuitable as per current testing setup.
    def get_list_display(self, request):
        list_display = list(super().get_list_display(request))  # makes a copy
        if config_app_settings.WHOIS_CONFIGURED:
            list_display.insert(list_display.index("created"), "is_estimated")
        return list_display

    def get_list_filter(self, request):
        list_filter = list(super().get_list_filter(request))  # makes a copy
        if config_app_settings.WHOIS_CONFIGURED:
            list_filter.append("is_estimated")
        return list_filter

    def get_fields(self, request, obj=None):
        fields = list(super().get_fields(request, obj))  # makes a copy
        # do not show the is_estimated field on add pages
        # or if the estimated location feature is not enabled for the organization
        if not obj or not EstimatedLocationService.check_estimated_location_enabled(
            obj.organization_id
        ):
            fields.remove("is_estimated")
        return fields

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj and EstimatedLocationService.check_estimated_location_enabled(
            obj.organization_id
        ):
            fields = ("is_estimated",) + fields  # creates a new tuple
        return fields

    def change_view(self, request, object_id, form_url="", extra_context=None):
        obj = self.get_object(request, object_id)
        org_id = obj.organization_id if obj else None
        estimated_enabled = EstimatedLocationService.check_estimated_location_enabled(
            org_id
        )
        extra_context = extra_context or {}
        extra_context["estimated_enabled"] = estimated_enabled
        return super().change_view(request, object_id, form_url, extra_context)


LocationAdmin.list_display.insert(1, "organization")
LocationAdmin.list_filter.insert(0, MultitenantOrgFilter)


class DeviceLocationInline(
    ObjectLocationMixin, DeactivatedDeviceReadOnlyMixin, admin.StackedInline
):
    model = DeviceLocation
    form = ObjectLocationForm
    verbose_name = _("Map")
    verbose_name_plural = verbose_name
    template = "admin/geo/device_location_inline.html"

    def get_formset(self, request, obj=None, **kwargs):
        formset = super().get_formset(request, obj, **kwargs)
        formset.estimated_location_enabled = (
            obj
            and EstimatedLocationService.check_estimated_location_enabled(
                obj.organization_id
            )
        )
        return formset


admin.site.register(FloorPlan, FloorPlanAdmin)
admin.site.register(Location, LocationAdmin)
reversion.register(model=Location)


class DeviceLocationFilter(admin.SimpleListFilter):
    title = _("has geographic position set?")
    parameter_name = "with_geo"

    def __init__(self, request, params, model, model_admin):
        super().__init__(request, params, model, model_admin)
        if config_app_settings.WHOIS_CONFIGURED:
            self.title = _("geographic position")

    def lookups(self, request, model_admin):
        if config_app_settings.WHOIS_CONFIGURED:
            return (
                ("outdoor", _("Outdoor")),
                ("indoor", _("Indoor")),
                ("estimated", _("Estimated")),
                ("false", _("No Location")),
            )
        return (
            ("true", _("Yes")),
            ("false", _("No")),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if not value:
            return queryset
        if config_app_settings.WHOIS_CONFIGURED:
            if value == "estimated":
                return queryset.filter(devicelocation__location__is_estimated=True)
            elif value in ("indoor", "outdoor"):
                # estimated locations are outdoor by default
                # so we need to exclude them from the result
                return queryset.filter(
                    devicelocation__location__type=value,
                    devicelocation__location__is_estimated=False,
                )
        return queryset.filter(devicelocation__isnull=self.value() == "false")


class GeoSettingsInline(admin.StackedInline):
    model = OrganizationGeoSettings
    can_delete = False
    max_num = 1

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        # If WHOIS is NOT configured, make the estimated_location_enabled
        # field readonly so it cannot be toggled in the admin.
        if (
            not config_app_settings.WHOIS_CONFIGURED
            and "estimated_location_enabled" not in fields
        ):
            fields = ["estimated_location_enabled"] + fields
        return fields


class DeviceGroupObjectLocationForm(_BaseOrgObjectLocationForm):
    class Meta(AbstractObjectLocationForm.Meta):
        model = DeviceGroupLocation


class DeviceGroupLocationInline(ObjectLocationMixin, admin.StackedInline):
    model = DeviceGroupLocation
    form = DeviceGroupObjectLocationForm
    verbose_name = _("Map")
    verbose_name_plural = verbose_name


OrganizationAdmin.inlines.insert(
    max(0, OrganizationAdmin.inlines.index(ConfigSettingsInline) + 1),
    GeoSettingsInline,
)
# Prepend DeviceLocationInline to config.DeviceAdminExportable
DeviceAdminExportable.inlines.insert(1, DeviceLocationInline)
DeviceAdminExportable.list_filter.append(DeviceLocationFilter)
DeviceAdminExportable.resource_class = GeoDeviceResource
reversion.register(model=DeviceLocation, follow=["device", "location"])
DeviceAdminExportable.add_reversion_following(follow=["devicelocation"])
DeviceGroupAdmin.inlines = [*DeviceGroupAdmin.inlines, DeviceGroupLocationInline]
