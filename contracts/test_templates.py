"""UAT 22 Dec (section 8): GreenHill's own Word contract, filled and exported."""
from io import BytesIO
from unittest.mock import patch
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from .models import ContractTemplate
from .templates import fill_template
from .tests import ContractWorkflowTests

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def word(body_xml):
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", f'<w:document xmlns:w="w"><w:body>{body_xml}</w:body></w:document>')
    return output.getvalue()


def body(data):
    with ZipFile(BytesIO(data)) as archive:
        return archive.read("word/document.xml").decode()


@override_settings(PMS_OPEN_ACCESS=True)
class ContractTemplateTests(ContractWorkflowTests):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.template_media = TemporaryDirectory()
        cls.template_patch = patch.object(ContractTemplate._meta.get_field("file").storage, "location", cls.template_media.name)
        cls.template_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls.template_patch.stop()
        cls.template_media.cleanup()
        super().tearDownClass()

    def test_placeholders_split_across_word_runs_are_filled(self):
        data = word('<w:p><w:r><w:t>Supplier: {{supp</w:t></w:r><w:r><w:rPr><w:b/></w:rPr><w:t>lier_name}}</w:t></w:r></w:p>'
                    '<w:p><w:r><w:t>Value: {{ value }}</w:t></w:r></w:p>')
        filled = body(fill_template(data, {"supplier_name": "Tobias & Sons", "value": "180,000"}))
        self.assertIn("Tobias &amp; Sons", filled)
        self.assertIn("180,000", filled)
        self.assertNotIn("{{", filled)

    def test_export_uses_the_default_contract_until_a_template_is_uploaded(self):
        contract = self.create()
        response = self.client.get(reverse("contract-export", args=[contract.pk]))
        self.assertEqual((response.status_code, response["Content-Type"]), (200, DOCX))
        self.assertIn("Test supplier", body(response.content))
        self.assertTrue(contract.events.filter(action="EXPORTED").exists())

    def test_an_uploaded_template_is_filled_from_the_contract(self):
        refused = self.client.post(reverse("contract-template"), {"file": SimpleUploadedFile("notes.txt", b"plain")}, format="multipart")
        self.assertEqual(refused.status_code, 400)
        template = word('<w:p><w:r><w:t>{{contract_reference}} with {{supplier_name}} for UGX {{value}}</w:t></w:r></w:p>')
        uploaded = self.client.post(reverse("contract-template"),
            {"file": SimpleUploadedFile("greenhill.docx", template, content_type=DOCX)}, format="multipart")
        self.assertEqual(uploaded.status_code, 201, uploaded.data)
        self.assertEqual(uploaded.data["placeholders"], ["contract_reference", "supplier_name", "value"])
        contract = self.create()
        filled = body(self.client.get(reverse("contract-export", args=[contract.pk])).content)
        self.assertIn(f"{contract.reference} with Test supplier for UGX 250,000", filled)
        self.assertEqual(self.client.get(reverse("contract-template")).data["template"]["name"], "greenhill.docx")
