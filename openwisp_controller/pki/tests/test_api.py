from cryptography import x509
from cryptography.hazmat.backends import default_backend
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from packaging.version import parse as parse_version
from rest_framework import VERSION as REST_FRAMEWORK_VERSION
from swapper import load_model

from openwisp_controller.config.tests.utils import (
    CreateConfigMixin,
    CreateTemplateMixin,
)
from openwisp_controller.tests.utils import TestAdminMixin
from openwisp_users.tests.test_api import AuthenticationMixin
from openwisp_users.tests.utils import TestOrganizationMixin
from openwisp_utils.tests import AssertNumQueriesSubTestMixin, capture_any_output

from .utils import TestPkiMixin

Ca = load_model("django_x509", "Ca")
Cert = load_model("django_x509", "Cert")
DeviceCertificate = load_model("config", "DeviceCertificate")


class TestPkiApi(
    AssertNumQueriesSubTestMixin,
    TestAdminMixin,
    TestPkiMixin,
    CreateConfigMixin,
    CreateTemplateMixin,
    TestOrganizationMixin,
    AuthenticationMixin,
    TestCase,
):
    def setUp(self):
        super().setUp()
        self._login()

    @property
    def _ca_data(self):
        return {
            "name": "Test CA",
            "organization": None,
            "key_length": "2048",
            "digest": "sha256",
        }

    @property
    def _cert_data(self):
        return {
            "name": "Test Cert",
            "organization": None,
            "ca": None,
            "key_length": "2048",
            "digest": "sha256",
            "serial_number": "",
        }

    def test_ca_post_api(self):
        self.assertEqual(Ca.objects.count(), 0)
        path = reverse("pki_api:ca_list")
        data = self._ca_data

        with self.subTest("Organization omitted"):
            missing_organization = data.copy()
            missing_organization.pop("organization")
            r = self.client.post(
                path, missing_organization, content_type="application/json"
            )
            self.assertEqual(r.status_code, 400)
            self.assertEqual(r.data["organization"][0].code, "required")
            self.assertFalse(Ca.objects.exists())

        with self.subTest("Shared CA requested explicitly"):
            with self.assertNumQueries(3):
                r = self.client.post(path, data, content_type="application/json")
            self.assertEqual(r.status_code, 201)
            self.assertEqual(Ca.objects.count(), 1)
            self.assertIsNone(Ca.objects.get().organization_id)

    def test_ca_post_with_extensions_field(self):
        self.assertEqual(Ca.objects.count(), 0)
        path = reverse("pki_api:ca_list")
        data = self._ca_data
        data["extensions"] = []
        with self.assertNumQueries(3):
            r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data["extensions"], [])
        self.assertEqual(Ca.objects.count(), 1)

    def test_ca_import_post_api(self):
        ca1 = self._create_ca()
        path = reverse("pki_api:ca_list")
        data = {
            "name": "import-ca-test",
            "organization": self._get_org().pk,
            "certificate": ca1.certificate,
            "private_key": ca1.private_key,
        }
        expected_queries = (
            6 if parse_version(REST_FRAMEWORK_VERSION) >= parse_version("3.15") else 5
        )
        with self.assertNumQueries(expected_queries):
            r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Ca.objects.count(), 2)
        self.assertEqual(r.data["serial_number"], str(ca1.serial_number))
        self.assertEqual(r.data["state"], ca1.state)
        self.assertEqual(r.data["city"], ca1.city)
        self.assertEqual(r.data["email"], ca1.email)

    def test_ca_post_with_date_none_api(self):
        self.assertEqual(Ca.objects.count(), 0)
        path = reverse("pki_api:ca_list")
        data = {
            "name": "test-ca",
            "organization": None,
            "validity_start": None,
            "validity_end": None,
        }
        with self.assertNumQueries(3):
            r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Ca.objects.count(), 1)

    def test_ca_list_api(self):
        self._create_ca()
        path = reverse("pki_api:ca_list")
        with self.assertNumQueries(3):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("passphrase", r.content.decode("utf8"))

    def test_ca_detail_api(self):
        ca1 = self._create_ca(name="ca1", organization=self._get_org())
        path = reverse("pki_api:ca_detail", args=[ca1.pk])
        with self.assertNumQueries(2):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["id"], ca1.pk)
        self.assertEqual(r.data["extensions"], [])

    def test_ca_put_api(self):
        ca1 = self._create_ca(name="ca1", organization=self._get_org())
        path = reverse("pki_api:ca_detail", args=[ca1.pk])
        org2 = self._create_org()
        data = {"name": "change-ca1", "organization": org2.pk, "notes": "change-notes"}
        with self.assertNumQueries(6):
            r = self.client.put(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["name"], "change-ca1")
        self.assertEqual(r.data["organization"], org2.pk)
        self.assertEqual(r.data["notes"], "change-notes")

    def test_ca_patch_api(self):
        ca1 = self._create_ca(name="ca1", organization=self._get_org())
        path = reverse("pki_api:ca_detail", args=[ca1.pk])
        data = {
            "name": "change-ca1",
        }
        with self.assertNumQueries(6):
            r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["name"], "change-ca1")

    def test_crl_download_api(self):
        ca1 = self._create_ca(name="ca1", organization=self._get_org())
        path = reverse("pki_api:crl_download", args=[ca1.pk])
        with self.assertNumQueries(3):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)

    def test_crl_download_api_multitenancy(self):
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        ca1 = self._create_ca(name="ca1", organization=org1)
        ca2 = self._create_ca(name="ca2", organization=org2)
        shared_ca = self._create_ca(name="shared", organization=None)
        operator = self._create_operator(organizations=[org1])
        self.client.force_login(operator)

        with self.subTest("CA of managed organization"):
            r = self.client.get(reverse("pki_api:crl_download", args=[ca1.pk]))
            self.assertEqual(r.status_code, 200)

        with self.subTest("CA of other organization"):
            r = self.client.get(reverse("pki_api:crl_download", args=[ca2.pk]))
            self.assertEqual(r.status_code, 404)

        with self.subTest("shared CA"):
            r = self.client.get(reverse("pki_api:crl_download", args=[shared_ca.pk]))
            self.assertEqual(r.status_code, 200)

    def test_ca_delete_api(self):
        ca1 = self._create_ca(name="ca1", organization=self._get_org())
        path = reverse("pki_api:ca_detail", args=[ca1.pk])
        with self.assertNumQueries(6):
            r = self.client.delete(path)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(Ca.objects.count(), 0)

    def test_ca_post_renew_api(self):
        ca1 = self._create_ca(name="ca1", organization=self._get_org())
        old_serial_num = ca1.serial_number
        path = reverse("pki_api:ca_renew", args=[ca1.pk])
        with self.assertNumQueries(7):
            r = self.client.post(path)
        ca1.refresh_from_db()
        self.assertEqual(r.status_code, 200)
        self.assertNotEqual(ca1.serial_number, old_serial_num)
        self.assertNotEqual(r.data["serial_number"], old_serial_num)

    def test_cert_post_api(self):
        path = reverse("pki_api:cert_list")
        data = self._cert_data
        data["ca"] = self._create_ca().pk
        with self.assertNumQueries(7):
            r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Cert.objects.count(), 1)

    def test_import_cert_post_api(self):
        path = reverse("pki_api:cert_list")
        ca1 = self._create_ca()
        data = {
            "name": "import-test-ca",
            "organization": self._get_org().pk,
            "ca": ca1.id,
            "serial_number": "",
            "certificate": ca1.certificate,
            "private_key": ca1.private_key,
        }
        expected_queries = (
            10 if parse_version(REST_FRAMEWORK_VERSION) >= parse_version("3.15") else 9
        )
        with self.assertNumQueries(expected_queries):
            r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Cert.objects.count(), 1)
        self.assertEqual(r.data["serial_number"], str(ca1.serial_number))
        self.assertEqual(r.data["state"], ca1.state)
        self.assertEqual(r.data["city"], ca1.city)
        self.assertEqual(r.data["email"], ca1.email)

    def test_cert_post_with_extensions_field(self):
        path = reverse("pki_api:cert_list")
        data = self._cert_data
        data["ca"] = self._create_ca().pk
        data["extensions"] = []
        with self.assertNumQueries(7):
            r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Cert.objects.count(), 1)
        self.assertEqual(r.data["extensions"], [])

    def test_cert_post_with_date_none(self):
        path = reverse("pki_api:cert_list")
        data = {
            "name": "test-cert",
            "organization": None,
            "ca": self._create_ca().pk,
            "serial_number": "",
            "validity_start": None,
            "validity_end": None,
        }
        with self.assertNumQueries(7):
            r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Cert.objects.count(), 1)

    def test_cert_list_api(self):
        self._create_cert(name="cert1")
        path = reverse("pki_api:cert_list")
        with self.assertNumQueries(3):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Cert.objects.count(), 1)
        self.assertNotIn("passphrase", r.content.decode("utf8"))

    def test_cert_detail_api(self):
        cert1 = self._create_cert(name="cert1")
        path = reverse("pki_api:cert_detail", args=[cert1.pk])
        with self.assertNumQueries(2):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["id"], cert1.pk)
        self.assertEqual(r.data["extensions"], [])

    def test_patch_bound_cert_organization_api(self):
        org1 = self._create_org(name="org1", slug="org1")
        org2 = self._create_org(name="org2", slug="org2")
        ca = self._create_ca(name="ca")
        template = self._create_template(
            name="cert-template", type="cert", ca=ca, organization=org1, config={}
        )
        device = self._create_device(organization=org1, name="bound-cert-device")
        config = self._create_config(device=device)
        config.templates.add(template)
        cert = DeviceCertificate.objects.get(config=config, template=template).cert
        path = reverse("pki_api:cert_detail", args=[cert.pk])
        r = self.client.patch(
            path,
            data={"organization": str(org2.pk)},
            content_type="application/json",
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn(
            "The organization of a certificate assigned to a device "
            "cannot be changed.",
            r.data["organization"],
        )
        cert.refresh_from_db()
        self.assertEqual(cert.organization_id, org1.pk)

    def test_cert_delete_api(self):
        cert1 = self._create_cert(name="cert1")
        path = reverse("pki_api:cert_detail", args=[cert1.pk])
        with self.assertNumQueries(7):
            r = self.client.delete(path)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(Cert.objects.count(), 0)

    def test_generated_cert_delete_api_restricted(self):
        org = self._get_org()
        ca = self._create_ca(organization=org)
        template = self._create_template(
            name="cert-template", type="cert", ca=ca, organization=org, config={}
        )
        device = self._create_device(organization=org, name="cert-device")
        config = self._create_config(device=device)
        config.templates.add(template)
        device_cert = DeviceCertificate.objects.get(config=config, template=template)
        cert = device_cert.cert
        path = reverse("pki_api:cert_detail", args=[cert.pk])
        r = self.client.delete(path)
        self.assertEqual(r.status_code, 400)
        self.assertIn("cannot be deleted", r.data["detail"])
        self.assertTrue(Cert.objects.filter(pk=cert.pk).exists())
        device_cert.refresh_from_db()
        self.assertEqual(device_cert.cert_id, cert.pk)

    def test_blueprint_cert_delete_api_restricted(self):
        org = self._get_org()
        ca = self._create_ca(organization=org)
        cert = self._create_cert(name="blueprint", ca=ca, organization=org)
        template = self._create_template(
            name="cert-template",
            type="cert",
            ca=ca,
            blueprint_cert=cert,
            organization=org,
            config={},
        )
        path = reverse("pki_api:cert_detail", args=[cert.pk])
        r = self.client.delete(path)
        self.assertEqual(r.status_code, 400)
        self.assertIn("cannot be deleted", r.data["detail"])
        self.assertTrue(Cert.objects.filter(pk=cert.pk).exists())
        template.refresh_from_db()
        self.assertEqual(template.blueprint_cert_id, cert.pk)

    def test_ca_in_cert_detail_fields(self):
        cert1 = self._create_cert(name="cert1")
        path = reverse("pki_api:cert_detail", args=[cert1.pk])
        with self.assertNumQueries(2):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["ca"], cert1.ca.id)

    @capture_any_output()
    def test_bearer_authentication(self):
        self.client.logout()
        token = self._obtain_auth_token(username="admin", password="tester")
        ca = self._create_ca()
        cert = self._create_cert(ca=ca)
        with self.subTest("Test CaListCreateView"):
            response = self.client.get(
                reverse("pki_api:ca_list"),
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test CaDetailView"):
            response = self.client.get(
                reverse("pki_api:ca_detail", args=[ca.id]),
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test CaRenewView"):
            response = self.client.post(
                reverse("pki_api:ca_renew", args=[ca.id]),
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test CertListCreateView"):
            response = self.client.get(
                reverse("pki_api:cert_list"),
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test CertDetailView"):
            response = self.client.get(
                reverse("pki_api:cert_detail", args=[cert.id]),
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test CrlDownloadView"):
            response = self.client.get(
                reverse("pki_api:crl_download", args=[ca.id]),
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test CertRenewView"):
            response = self.client.post(
                reverse("pki_api:cert_renew", args=[cert.id]),
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test CertRevokeView"):
            response = self.client.post(
                reverse("pki_api:cert_revoke", args=[cert.id]),
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            self.assertEqual(response.status_code, 200)


class TestTransactionPkiApi(
    AssertNumQueriesSubTestMixin,
    TestAdminMixin,
    TestPkiMixin,
    TestOrganizationMixin,
    AuthenticationMixin,
    TransactionTestCase,
):
    def setUp(self):
        super().setUp()
        self._login()

    def test_cert_put_api(self):
        cert1 = self._create_cert(name="cert1")
        org2 = self._create_org()
        path = reverse("pki_api:cert_detail", args=[cert1.pk])
        data = {
            "name": "cert1-change",
            "organization": org2.pk,
            "notes": "new-notes",
        }
        with self.assertNumQueries(15):
            r = self.client.put(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["name"], "cert1-change")
        self.assertEqual(r.data["organization"], org2.pk)
        self.assertEqual(r.data["notes"], "new-notes")

    def test_cert_patch_api(self):
        cert1 = self._create_cert(name="cert1")
        path = reverse("pki_api:cert_detail", args=[cert1.pk])
        data = {"name": "cert1-change"}
        with self.assertNumQueries(11):
            r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["name"], "cert1-change")

    def test_post_cert_renew_api(self):
        cert1 = self._create_cert(name="cert1")
        old_serial_num = cert1.serial_number
        path = reverse("pki_api:cert_renew", args=[cert1.pk])
        with self.assertNumQueries(11):
            r = self.client.post(path)
        self.assertEqual(r.status_code, 200)
        cert1.refresh_from_db()
        self.assertNotEqual(cert1.serial_number, old_serial_num)
        self.assertNotEqual(r.data["serial_number"], old_serial_num)

    def test_post_cert_revoke_api(self):
        cert1 = self._create_cert(name="cert1")
        self.assertFalse(cert1.revoked)
        path = reverse("pki_api:cert_revoke", args=[cert1.pk])
        with self.assertNumQueries(9):
            r = self.client.post(path)
        cert1.refresh_from_db()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(cert1.revoked)
        self.assertTrue(r.data["revoked"])

    def test_post_revoked_cert_renew_api(self):
        cert1 = self._create_cert(name="cert1")
        old_serial_num = cert1.serial_number
        revoke_path = reverse("pki_api:cert_revoke", args=[cert1.pk])
        r = self.client.post(revoke_path)
        self.assertEqual(r.status_code, 200)
        crl = x509.load_pem_x509_crl(cert1.ca.crl, default_backend())
        revoked_serials = [cert.serial_number for cert in crl]
        self.assertIn(int(old_serial_num), revoked_serials)
        renew_path = reverse("pki_api:cert_renew", args=[cert1.pk])
        r = self.client.post(renew_path)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(str(r.data[0]), "Cannot renew a revoked certificate.")
        cert1.refresh_from_db()
        self.assertEqual(int(cert1.serial_number), int(old_serial_num))
        self.assertTrue(cert1.revoked)
        crl = x509.load_pem_x509_crl(cert1.ca.crl, default_backend())
        revoked_serials = [cert.serial_number for cert in crl]
        self.assertIn(int(old_serial_num), revoked_serials)
