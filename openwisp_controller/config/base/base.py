import hashlib
import json
import logging
from copy import deepcopy

from cache_memoize import cache_memoize
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.db.models import JSONField
from django.utils.functional import cached_property
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _
from netjsonconfig.exceptions import ValidationError as SchemaError

from openwisp_utils.base import TimeStampedEditableModel

from .. import settings as app_settings

logger = logging.getLogger(__name__)

_SAVE_PARAMS = ("force_insert", "force_update", "using", "update_fields")


def normalize_save_args(args, kwargs):
    """Translate legacy positional Model.save() arguments to keywords."""
    if not args:
        return kwargs
    if len(args) > len(_SAVE_PARAMS):
        raise TypeError(
            f"save() takes from 1 to {len(_SAVE_PARAMS) + 1} positional arguments "
            f"but {len(args) + 1} were given"
        )
    for name, value in zip(_SAVE_PARAMS, args):
        if name in kwargs:
            raise TypeError(f"save() got multiple values for argument '{name}'")
        kwargs[name] = value
    return kwargs


def get_cached_args_rewrite(instance):
    """
    Use only the PK parameter for calculating the cache key
    """
    return instance.pk.hex


class ChecksumCacheMixin:
    """
    Mixin that provides caching for checksum.
    """

    _CHECKSUM_CACHE_TIMEOUT = 60 * 60 * 24 * 30  # 30 days

    @cache_memoize(
        timeout=_CHECKSUM_CACHE_TIMEOUT, args_rewrite=get_cached_args_rewrite
    )
    def get_cached_checksum(self):
        """
        Handles caching,
        timeout=None means value is cached indefinitely
        (invalidation handled on post_save/post_delete signal)
        """
        logger.debug(f"calculating checksum for {self.__class__.__name__} ID {self.pk}")
        return self.checksum

    @classmethod
    def bulk_invalidate_get_cached_checksum(cls, query_params):
        """
        Bulk invalidate checksum cache for multiple instances
        """
        for instance in cls.objects.only("id").filter(**query_params).iterator():
            instance.get_cached_checksum.invalidate(instance)

    def invalidate_checksum_cache(self):
        """
        Invalidate the checksum cache for this instance
        """
        self.get_cached_checksum.invalidate(self)
        logger.debug(
            f"invalidated checksum cache for {self.__class__.__name__} ID {self.pk}"
        )


class ConfigChecksumCacheMixin(ChecksumCacheMixin):
    """
    Mixin that provides caching for both checksum and configuration.
    """

    @cache_memoize(
        timeout=ChecksumCacheMixin._CHECKSUM_CACHE_TIMEOUT,
        args_rewrite=get_cached_args_rewrite,
    )
    def get_cached_configuration(self):
        """
        Returns cached configuration
        """
        return self.generate()

    def invalidate_configuration_cache(self):
        """
        Invalidate the configuration cache for this instance
        """
        self.get_cached_configuration.invalidate(self)
        logger.debug(
            f"invalidated configuration cache for {self.__class__.__name__}"
            f" ID {self.pk}"
        )

    def invalidate_checksum_cache(self):
        super().invalidate_checksum_cache()
        self.invalidate_configuration_cache()


class BaseModel(TimeStampedEditableModel):
    """
    Shared logic
    """

    name = models.CharField(max_length=64, db_index=True)

    class Meta:
        abstract = True

    def __str__(self):
        return self.name


class BaseConfig(BaseModel):
    """
    Base configuration management model logic shared between models
    """

    backend = models.CharField(
        _("backend"),
        choices=app_settings.BACKENDS,
        max_length=128,
        help_text=_(
            'Select <a href="http://netjsonconfig.openwisp.org/en/'
            'stable/" target="_blank">netjsonconfig</a> backend'
        ),
    )
    config = JSONField(
        _("configuration"),
        default=dict,
        help_text=_("configuration in NetJSON DeviceConfiguration format"),
        encoder=DjangoJSONEncoder,
    )

    __template__ = False
    __vpn__ = False

    class Meta:
        abstract = True

    def clean(self):
        """
        * ensures config is not ``None``
        * performs netjsonconfig backend validation
        """
        if self.config is None:
            self.config = {}
        if not isinstance(self.config, dict):
            raise ValidationError({"config": _("Unexpected configuration format.")})
        # perform validation only if backend is defined, otherwise
        # django will take care of notifying blank field error
        if not self.backend:
            return
        try:
            backend = self.backend_instance
        except ImportError as e:
            message = 'Error while importing "{0}": {1}'.format(self.backend, e)
            raise ValidationError({"backend": message})
        else:
            self.clean_netjsonconfig_backend(backend)

    def get_config(self):
        """
        config preprocessing (skipped for templates):
            * inserts hostname automatically if not present in config
        """
        config = self.config or {}  # might be ``None`` in some corner cases
        if self.__template__:
            return config
        c = deepcopy(config)
        is_config = not any([self.__template__, self.__vpn__])
        if all(("hostname" not in c.get("general", {}), is_config, self.name)):
            c.setdefault("general", {})
            c["general"]["hostname"] = self.name.replace(":", "-")
        return c

    def get_context(self):
        return app_settings.CONTEXT.copy()

    @classmethod
    def validate_netjsonconfig_backend(cls, backend):
        """
        calls ``validate`` method of netjsonconfig backend
        might trigger SchemaError
        """
        # the following line is a trick needed to avoid cluttering
        # an eventual ``ValidationError`` message with ``OrderedDict``
        # which would make the error message hard to read
        backend.config = json.loads(json.dumps(backend.config))
        backend.validate()

    @classmethod
    def clean_netjsonconfig_backend(cls, backend):
        """
        catches any ``SchemaError`` which will be redirected
        to ``django.core.exceptions.ValdiationError``
        """
        try:
            cls.validate_netjsonconfig_backend(backend)
        except SchemaError as e:
            path = [str(el) for el in e.details.path]
            trigger = "/".join(path)
            error = e.details.message
            message = (
                'Invalid configuration triggered by "#/{0}", '
                "validator says:\n\n{1}".format(trigger, error)
            )
            raise ValidationError(message)

    @cached_property
    def backend_class(self):
        """
        returns netjsonconfig backend class
        """
        return import_string(self.backend)

    @cached_property
    def backend_instance(self):
        """
        returns netjsonconfig backend instance
        """
        return self.get_backend_instance()

    def get_backend_instance(self, template_instances=None, context=None, **kwargs):
        """
        allows overriding config and templates
        needed for pre validation of m2m
        """
        backend = self.backend_class
        kwargs.update({"config": self.get_config()})
        context = context or {}
        # determine if we can pass templates
        # expecting a many2many relationship
        if hasattr(self, "templates"):
            if template_instances is None:
                template_instances = self.templates.all()
            templates_list = list()
            for t in template_instances:
                templates_list.append(t.config)
                context.update(t.get_context())
            kwargs["templates"] = templates_list
        # pass context to backend if get_context method is defined
        if hasattr(self, "get_context"):
            context.update(self.get_context())
            kwargs["context"] = context
        backend_instance = backend(**kwargs)
        # remove accidentally duplicated files when combining config and templates
        # this may happen if a device uses multiple VPN client templates
        # which share the same Certification Authority, hence the CA
        # is defined twice, which would raise ValidationError
        if template_instances:
            self._remove_duplicated_files(backend_instance)
        return backend_instance

    @classmethod
    def _remove_duplicated_files(cls, backend_instance):
        if "files" not in backend_instance.config:
            return
        unique_files = []
        for file in backend_instance.config["files"]:
            if file not in unique_files:
                unique_files.append(file)
        backend_instance.config["files"] = unique_files

    def generate(self):
        """
        shortcut for self.backend_instance.generate()
        """
        return self.backend_instance.generate()

    @property
    def checksum(self):
        """
        returns checksum of configuration
        """
        config = self.generate().getvalue()
        return hashlib.md5(config).hexdigest()

    def json(self, dict=False, **kwargs):
        """
        returns JSON representation of object
        """
        config = self.backend_instance.config
        if dict:
            return config
        return json.dumps(config, **kwargs)
