from ipaddress import ip_network

import swapper
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _

from openwisp_users.mixins import OrgMixin
from openwisp_utils.base import TimeStampedEditableModel

from .. import settings as app_settings


class AbstractSubnetDivisionRule(TimeStampedEditableModel, OrgMixin):
    in_use_error_code = "subnet_division_rule_in_use"
    _subnet_division_rule_update_queue = dict()
    # It is used to monitor changes in fields of a SubnetDivisionRule object
    # An entry is added to the queue from pre_save signal in the following format
    #
    # '<rule-uid>: {
    #   '<field-name>': '<old-value>',
    # }
    #
    # In post_save signal, it is checked whether entry for SubnetDivisionRule object
    # exists in this queue. If it exists changes are made to related objects.

    type = models.CharField(max_length=200, choices=app_settings.SUBNET_DIVISION_TYPES)
    master_subnet = models.ForeignKey(
        swapper.get_model_name("openwisp_ipam", "Subnet"), on_delete=models.CASCADE
    )
    label = models.CharField(
        max_length=30,
        help_text=_("Label used to calculate the configuration variables"),
    )
    number_of_subnets = models.PositiveSmallIntegerField(
        verbose_name=_("Number of Subnets"),
        help_text=_("Indicates how many subnets will be created"),
        validators=[MinValueValidator(1)],
    )
    size = models.PositiveSmallIntegerField(
        verbose_name=_("Size of subnets"),
        help_text=_("Indicates the size of each created subnet"),
    )
    number_of_ips = models.PositiveSmallIntegerField(
        verbose_name=_("Number of IPs"),
        help_text=_("Indicates how many IP addresses will be created for each subnet"),
        validators=[MinValueValidator(1)],
    )

    class Meta:
        abstract = True
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "label"],
                name="unique_subnet_division_rule_label",
            ),
            models.UniqueConstraint(
                fields=["organization", "label", "type", "master_subnet"],
                name="unique_subnet_division_rule",
            ),
        ]

    def __str__(self):
        return f"{self.label}"

    @property
    def rule_class(self):
        return import_string(self.type)

    def clean(self):
        super().clean()
        self._validate_label()
        self._validate_master_subnet_validity()
        self._validate_master_subnet_consistency()
        self._validate_ip_address_consistency()
        if not self._state.adding:
            self._validate_existing_fields()

    def _validate_label(self):
        if not self.label.isidentifier():
            raise ValidationError(
                {
                    "label": _(
                        "Only alphanumeric characters and underscores are allowed."
                    )
                }
            )

    def _validate_master_subnet_validity(self):
        try:
            master_subnet = self.master_subnet
        except ObjectDoesNotExist:
            raise ValidationError(
                {"master_subnet": _("Invalid master subnet.")}
            ) from None
        if not master_subnet.subnet:
            raise ValidationError({"master_subnet": _("Invalid master subnet.")})

    def _validate_existing_fields(self):
        db_instance = self._meta.model.objects.get(id=self.id)
        # The size field should not be changed
        if self.size != db_instance.size:
            raise ValidationError({"size": _("Subnet size cannot be changed")})
        # Number of IPs should not decreased
        if self.number_of_ips < db_instance.number_of_ips:
            raise ValidationError(
                {"number_of_ips": _("Number of IPs cannot be decreased")}
            )
        # Number of subnets should not be changed
        if self.number_of_subnets != db_instance.number_of_subnets:
            raise ValidationError(
                {"number_of_subnets": _("Number of Subnets cannot be changed")}
            )

    def _validate_master_subnet_consistency(self):
        master_subnet = self.master_subnet.subnet
        # Try to generate subnets and validate size
        try:
            next(master_subnet.subnets(new_prefix=self.size))
        # if size is not consistent, raise error
        except ValueError:
            raise ValidationError(
                {
                    "size": _(
                        "Master subnet cannot accommodate subnets of size /{0}".format(
                            self.size
                        )
                    )
                }
            )
        # Ensure that master subnet can accommodate
        # the required number of generated subnets
        available = 2 ** (self.size - master_subnet.prefixlen)
        # Account for the reserved subnet
        available -= 1
        if self.number_of_subnets >= available:
            raise ValidationError(
                {
                    "number_of_subnets": _(
                        "The master subnet is too small to accommodate the "
                        'requested "number of subnets" plus the reserved '
                        "subnet, please increase the size of the master "
                        'subnet or decrease the "size of subnets" field.'
                    )
                }
            )
        # Validate organization of master subnet
        if (
            self.master_subnet.organization is not None
            and self.master_subnet.organization != self.organization
        ):
            raise ValidationError(
                {"organization": _("Organization should be same as the subnet")}
            )

    def _validate_ip_address_consistency(self):
        if not self.number_of_ips:
            # The field validator rejects missing or zero counts.
            return
        Subnet = swapper.load_model("openwisp_ipam", "Subnet")
        # Validate capacity independently of occupied ranges and parent endpoints.
        # Use the last child network to avoid IPv6's special :: and ::1 addresses
        # when the master starts at zero; actual candidates are checked later.
        subnet = Subnet(
            subnet=ip_network(
                (self.master_subnet.subnet.broadcast_address, self.size), strict=False
            )
        )
        # Match provisioning: start at zero only when consuming the whole subnet
        # (valid for point-to-point and host-route networks).
        first_ip = 0 if self.number_of_ips == subnet.subnet.num_addresses else 1
        try:
            # The planned range is contiguous, so IPAM's endpoint restrictions
            # can be checked at its boundaries without enumerating every IP.
            usable = all(
                subnet.is_ip_usable(subnet.subnet[index])
                for index in (first_ip, first_ip + self.number_of_ips - 1)
            )
        except IndexError:
            usable = False
        if not usable:
            raise ValidationError(
                {
                    "number_of_ips": _(
                        f"Generated subnets of size /{self.size} cannot accommodate "
                        f"{self.number_of_ips} IP Addresses."
                    )
                }
            )

    def check_and_queue_modified_fields(self):
        try:
            db_instance = self._meta.model.objects.get(id=self.id)
        except self._meta.model.DoesNotExist:
            # This rule does not exists in database.
            # No operation is needed to be performed.
            return
        else:
            # Check which fields of instance is modified
            # NOTE: Open-ended implementation to allow change in all
            # fields of SubnetDivisionRule in future.
            # Currently only changing label and number of IPs is allowed.
            modified_fields = {}
            for field in db_instance._meta.fields:
                instance_value = getattr(self, field.name)
                db_value = getattr(db_instance, field.name)
                if instance_value != db_value:
                    modified_fields[field.name] = db_value
            if modified_fields:
                self._subnet_division_rule_update_queue[str(self.id)] = modified_fields

    def update_related_objects(self):
        from .. import tasks

        # Update related objects appropriately.
        # NOTE: Currently only changing label and number of IPs is implemented/allowed.
        try:
            modified_fields = self._subnet_division_rule_update_queue.pop(str(self.id))
        except KeyError:
            return
        else:
            if "label" in modified_fields:
                tasks.update_subnet_division_index.delay(rule_id=str(self.id))
                tasks.update_subnet_name_description(rule_id=str(self.id))
            if "number_of_ips" in modified_fields:
                tasks.provision_extra_ips.delay(
                    rule_id=str(self.id),
                    old_number_of_ips=modified_fields["number_of_ips"],
                )

    def delete_provisioned_subnets(self):
        # Deleting an object of SubnetDivisionRule will set the rule field
        # of related SubnetDivisionIndex to "None" due to "on_delete=SET_NULL".
        # These indexes are used delete subnets that were provisioned by the
        # deleted rule. Deleting a Subnet object will automatically delete
        # related IpAddress objects.
        Subnet = swapper.load_model("openwisp_ipam", "Subnet")
        SubnetDivisionIndex = swapper.load_model(
            "subnet_division", "SubnetDivisionIndex"
        )
        SubnetDivisionRule = swapper.load_model("subnet_division", "SubnetDivisionRule")

        cleanup_candidates = Subnet.objects.filter(
            id__in=SubnetDivisionIndex.objects.filter(rule_id=None).values("subnet_id")
        )

        def has_protection(subnet_ids):
            index_protected = SubnetDivisionIndex.objects.filter(
                rule_id__isnull=False
            ).filter(
                models.Q(subnet_id__in=subnet_ids)
                | models.Q(ip__subnet_id__in=subnet_ids)
            )
            return (
                index_protected.exists()
                or SubnetDivisionRule.objects.filter(
                    master_subnet_id__in=subnet_ids
                ).exists()
            )

        def is_protected(candidate_id):
            if has_protection([candidate_id]):
                return True
            # Depth-first walk over descendants. Each stack frame holds one
            # batch of at most 100 subnets plus a cursor over their children,
            # so memory grows with tree depth, not with the subtree size.
            stack = [([candidate_id], None)]
            while stack:
                parent_ids, last_child = stack[-1]
                children = Subnet.objects.filter(
                    master_subnet_id__in=parent_ids
                ).order_by("pk")
                if last_child is not None:
                    children = children.filter(pk__gt=last_child)
                child_ids = list(children.values_list("pk", flat=True)[:100])
                if not child_ids:
                    stack.pop()
                    continue
                stack[-1] = (parent_ids, child_ids[-1])
                if has_protection(child_ids):
                    return True
                # Nested subnets have strictly longer prefixes, so a valid
                # tree is never deeper than 128 levels. Anything deeper means
                # corrupted (cyclic) data: keep the subnet rather than loop.
                if len(stack) > 128:
                    return True
                stack.append((child_ids, None))
            return False

        last_id = None
        while True:
            batch = cleanup_candidates.order_by("pk")
            if last_id is not None:
                batch = batch.filter(pk__gt=last_id)
            candidate_ids = list(batch.values_list("pk", flat=True)[:100])
            if not candidate_ids:
                return
            for candidate_id in candidate_ids:
                if not is_protected(candidate_id):
                    Subnet.objects.filter(pk=candidate_id).delete()
            last_id = candidate_ids[-1]

    @classmethod
    def filter_in_use(cls, queryset=None):
        """Returns rules referenced by at least one device configuration."""
        if queryset is None:
            queryset = cls.objects.all()
        return queryset.filter(subnetdivisionindex__config_id__isnull=False).distinct()

    @classmethod
    def is_in_use_error(cls, error):
        return getattr(error, "code", None) == cls.in_use_error_code

    def validate_deletion(self):
        """Raises a validation error when this rule cannot be deleted."""
        if self.filter_in_use(self.__class__.objects.filter(pk=self.pk)).exists():
            raise ValidationError(
                _(
                    "This subnet division rule is used by device configurations "
                    "and cannot be deleted."
                ),
                code=self.in_use_error_code,
            )

    @classmethod
    def pre_save(cls, instance, **kwargs):
        instance.check_and_queue_modified_fields()

    @classmethod
    def post_save(cls, instance, created, **kwargs):
        from ..tasks import provision_subnet_ip_for_existing_devices

        if created:
            transaction.on_commit(
                lambda: provision_subnet_ip_for_existing_devices.delay(
                    rule_id=instance.id
                )
            )
        else:
            transaction.on_commit(instance.update_related_objects)

    @classmethod
    def post_delete(cls, instance, **kwargs):
        transaction.on_commit(instance.delete_provisioned_subnets)


class AbstractSubnetDivisionIndex(models.Model):
    keyword = models.CharField(max_length=30)
    subnet = models.ForeignKey(
        swapper.get_model_name("openwisp_ipam", "Subnet"),
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    ip = models.ForeignKey(
        swapper.get_model_name("openwisp_ipam", "IpAddress"),
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    rule = models.ForeignKey(
        swapper.get_model_name("subnet_division", "SubnetDivisionRule"),
        null=True,
        on_delete=models.SET_NULL,
    )
    config = models.ForeignKey(
        swapper.get_model_name("config", "Config"),
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )

    class Meta:
        abstract = True
        indexes = [
            models.Index(fields=["keyword"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["keyword", "subnet", "ip", "config"],
                name="unique_subnet_division_index",
            ),
        ]
