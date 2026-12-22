from asgiref.sync import async_to_sync
from channels.generic.websocket import WebsocketConsumer
from django.contrib.auth import get_user_model
from swapper import load_model

Device = load_model("config", "Device")


class BaseDeviceConsumer(WebsocketConsumer):
    model = Device
    channel_layer_group = "config.device"

    def _is_user_authenticated(self):
        user = self.scope.get("user")
        return user is not None and user.is_authenticated

    def is_user_authorized(self):
        user = self.scope["user"]
        if user.is_superuser:
            return True
        return (
            user.is_staff
            and self._user_has_permissions()
            and self._user_manages_object()
        )

    def _has_access(self):
        """The connected user is reloaded because permissions and organization
        memberships cached on the instance stored in the scope do not reflect
        the changes made after the socket was accepted.
        """
        user = get_user_model().objects.filter(pk=self.scope["user"].pk).first()
        if user is None or not user.is_active:
            return False
        self.scope["user"] = user
        return self.is_user_authorized()

    def _user_manages_object(self):
        """Checks that the user manages the current organization of the object."""
        organization_id = (
            self.model.objects.filter(pk=self.scope["url_route"]["kwargs"].get("pk"))
            .values_list("organization_id", flat=True)
            .first()
        )
        return bool(organization_id) and self.scope["user"].is_manager(
            str(organization_id)
        )

    def _user_has_permissions(self, add=True, change=True, delete=True):
        permissions = []
        model_identifier = "{0}.{1}_{2}".format(
            self.model._meta.app_label,
            "{permission}",
            self.model._meta.model_name,
        )
        if add:
            permissions.append(model_identifier.format(permission="add"))
        if change:
            permissions.append(model_identifier.format(permission="change"))
        if delete:
            permissions.append(model_identifier.format(permission="delete"))
        return self.scope["user"].has_perms(permissions)

    def connect(self):
        if not self._is_user_authenticated() or not self.is_user_authorized():
            self.close()
            return
        try:
            self.pk_ = self.scope["url_route"]["kwargs"]["pk"]
        except KeyError:
            self.close()
            return
        async_to_sync(self.channel_layer.group_add)(
            f"{self.channel_layer_group}-{self.pk_}", self.channel_name
        )
        self.accept()

    def disconnect(self, close_code):
        try:
            async_to_sync(self.channel_layer.group_discard)(
                f"{self.channel_layer_group}-{self.pk_}", self.channel_name
            )
        except AttributeError:
            # The "disconnect" method is called after the "close" method.
            # Termination of a connection which was never accepted also
            # triggers this method. "self.pk_" is only set for accepted
            # connections, therefore an error is raised during termination
            # of rejected connection requests which is handled by this block.
            return
