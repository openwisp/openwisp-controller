from django.test import TestCase, override_settings
from django.urls import include, path, reverse
from swapper import load_model

from openwisp_controller.pki.tests.test_admin import TestAdmin as BaseTestAdmin
from openwisp_controller.pki.tests.test_models import TestModels as BaseTestModels
from openwisp_users.tests.utils import TestOrganizationMixin

# The sample project does not normally expose the PKI API URLs.
urlpatterns = [
    path(
        "",
        include(("openwisp_controller.pki.api.urls", "pki_api"), namespace="pki_api"),
    ),
    path("", include("openwisp2.urls")),
]


class TestAdmin(BaseTestAdmin):
    app_label = "sample_pki"


class TestModels(BaseTestModels):
    pass


del BaseTestAdmin
del BaseTestModels


class TestApi(TestOrganizationMixin, TestCase):
    @override_settings(ROOT_URLCONF="openwisp2.sample_pki.tests")
    def test_ca_organization_required(self):
        ca_model = load_model("django_x509", "Ca")
        self.assertEqual(ca_model._meta.label_lower, "sample_pki.ca")
        self.client.force_login(self._create_admin())
        path = reverse("pki_api:ca_list")
        data = {"name": "Test CA", "key_length": "2048", "digest": "sha256"}
        response = self.client.post(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["organization"][0].code, "required")
        self.assertFalse(ca_model.objects.exists())
        data["organization"] = None
        response = self.client.post(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 201)
        self.assertIsNone(ca_model.objects.get().organization_id)
