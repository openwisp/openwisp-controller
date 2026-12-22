import json

import channels.layers
import swapper
from asgiref.sync import async_to_sync
from django.db import transaction
from django.db.models import Case, Count, Sum, When
from django.db.models.signals import post_delete, post_save
from django.utils.translation import gettext_lazy as _
from django_loci.apps import LociConfig
from swapper import get_model_name

from openwisp_controller.config.signals import (
    device_group_changed,
    whois_fetched,
    whois_lookup_skipped,
)
from openwisp_utils.admin_theme import register_dashboard_chart
from openwisp_utils.admin_theme.menu import register_menu_group

from .estimated_location.handlers import (
    register_estimated_location_notification_types,
    whois_fetched_handler,
    whois_lookup_skipped_handler,
)
from .estimated_location.service import EstimatedLocationService


class GeoConfig(LociConfig):
    name = "openwisp_controller.geo"
    label = "geo"
    verbose_name = _("Geographic Information")

    def __setmodels__(self):
        self.location_model = swapper.load_model("geo", "Location")
        self.device_model = swapper.load_model("config", "Device")
        self.device_location_model = swapper.load_model("geo", "DeviceLocation")
        self.device_group_location_model = swapper.load_model(
            "geo", "DeviceGroupLocation"
        )
        self.org_geo_settings_model = swapper.load_model(
            "geo", "OrganizationGeoSettings"
        )
        self.whois_info_model = swapper.load_model("config", "WHOISInfo")
        self.organization_model = swapper.load_model("openwisp_users", "Organization")

    def ready(self):
        super().ready()
        self.register_dashboard_charts()
        self.register_menu_groups()
        self.connect_receivers()
        register_estimated_location_notification_types()

    def connect_receivers(self):
        post_save.connect(
            self.org_geo_settings_model.organization_post_save_receiver,
            sender=self.organization_model,
            dispatch_uid="organization_geo_settings_post_save",
        )
        # invalidate cached OrganizationGeoSettings when an OrganizationGeoSettings
        # instance is updated or deleted
        post_save.connect(
            EstimatedLocationService.invalidate_org_settings_cache,
            sender=self.org_geo_settings_model,
            dispatch_uid="invalidate_org_geo_settings_cache_on_save",
        )
        post_delete.connect(
            EstimatedLocationService.invalidate_org_settings_cache,
            sender=self.org_geo_settings_model,
            dispatch_uid="invalidate_org_geo_settings_cache_on_delete",
        )
        # connect estimated location handler to whois_fetched signal
        whois_fetched.connect(
            whois_fetched_handler,
            dispatch_uid="whois_fetched_estimated_location_handler",
        )
        whois_lookup_skipped.connect(
            whois_lookup_skipped_handler,
            dispatch_uid="whois_lookup_skipped_estimated_location_handler",
        )
        device_group_changed.connect(
            self.assign_device_group_location,
            sender=self.device_model,
            dispatch_uid="assign_device_group_location_on_device_change",
        )
        post_save.connect(
            self.assign_device_group_location_on_create,
            sender=self.device_model,
            dispatch_uid="assign_device_group_location_on_device_create",
        )

    def assign_device_group_location_on_create(
        self, sender, instance, created, **kwargs
    ):
        if created and instance.group_id:
            self.assign_device_group_location(
                sender=sender, instance=instance, group_id=instance.group_id
            )

    def assign_device_group_location(
        self, sender, instance, group_id, bulk_cache=None, **kwargs
    ):
        if not group_id:
            return
        if not self.device_model.objects.filter(
            pk=instance.pk, group_id=group_id
        ).exists():
            return
        # during bulk assignment the same group is looked up for each device,
        # ``bulk_cache`` lets the caller share one lookup across the batch
        if bulk_cache is not None and group_id in bulk_cache:
            group_location = bulk_cache[group_id]
        else:
            group_location = self.device_group_location_model.objects.filter(
                content_object_id=group_id
            ).first()
            if bulk_cache is not None:
                bulk_cache[group_id] = group_location
        if not group_location or not group_location.location_id:
            return
        device_location, created = self.device_location_model.objects.get_or_create(
            content_object=instance,
            defaults={
                "location_id": group_location.location_id,
                "floorplan_id": group_location.floorplan_id,
                "indoor": group_location.indoor,
            },
        )
        if not created and not device_location.location_id:
            with transaction.atomic():
                locked_location = (
                    self.device_location_model.objects.select_for_update()
                    .filter(pk=device_location.pk)
                    .first()
                )
                if locked_location and not locked_location.location_id:
                    locked_location.location_id = group_location.location_id
                    locked_location.floorplan_id = group_location.floorplan_id
                    locked_location.indoor = group_location.indoor
                    locked_location.save(
                        update_fields=["location_id", "floorplan_id", "indoor"]
                    )

    def register_dashboard_charts(self):
        register_dashboard_chart(
            position=2,
            config={
                "name": _("Geographic positioning"),
                "query_params": {
                    "app_label": "config",
                    "model": "device",
                    "annotate": {
                        "with_geo": Count(
                            Case(
                                When(
                                    devicelocation__isnull=False,
                                    then=1,
                                )
                            )
                        ),
                        "without_geo": Count(
                            Case(
                                When(
                                    devicelocation__isnull=True,
                                    then=1,
                                )
                            )
                        ),
                    },
                    "aggregate": {
                        "with_geo__sum": Sum("with_geo"),
                        "without_geo__sum": Sum("without_geo"),
                    },
                },
                "colors": {"with_geo__sum": "#267126", "without_geo__sum": "#353c44"},
                "labels": {
                    "with_geo__sum": _("With geographic position"),
                    "without_geo__sum": _("Without geographic position"),
                },
                "filters": {
                    "key": "with_geo",
                    "with_geo__sum": "true",
                    "without_geo__sum": "false",
                },
            },
        )

    def register_menu_groups(self):
        register_menu_group(
            position=50,
            config={
                "label": "Geographic Info",
                "items": {
                    1: {
                        "label": "Locations",
                        "model": get_model_name("geo", "Location"),
                        "name": "changelist",
                        "icon": "ow-location",
                    },
                    2: {
                        "label": "Floorplans",
                        "model": get_model_name("geo", "FloorPlan"),
                        "name": "changelist",
                        "icon": "ow-floor",
                    },
                },
                "icon": "ow-geo",
            },
        )

    def _load_receivers(self):
        super()._load_receivers()
        post_save.connect(
            self._location_post_save_websocket_receiver,
            sender=self.location_model,
            dispatch_uid="geo_ws_update_mobile_location",
        )

    def _location_post_save_websocket_receiver(
        self, sender, instance, created, **kwargs
    ):
        """
        Sends location updates over websockets to organization specific channel group.
        """
        if created or not instance.geometry:
            return
        channel_layer = channels.layers.get_channel_layer()

        def _send():
            async_to_sync(channel_layer.group_send)(
                f"loci.mobile-location.organization.{instance.organization_id}",
                {
                    "type": "send_message",
                    "message": {
                        "id": str(instance.pk),
                        "geometry": json.loads(instance.geometry.geojson),
                        "address": instance.address,
                        "name": instance.name,
                        "type": instance.type,
                        "is_mobile": instance.is_mobile,
                    },
                },
            )

        transaction.on_commit(_send)


del LociConfig
