from django.test import TestCase

from core.record_codes import preview_record_code, reserve_record_code
from departments.models import Department


class DepartmentCodeTests(TestCase):
    def test_existing_code_and_reserved_codes_are_not_reused(self):
        Department.objects.create(name='Existing', code='DEP-0001')
        self.assertEqual(preview_record_code('department'), 'DEP-0002')
        self.assertEqual(reserve_record_code('department', for_proposal=True), 'DEP-0002')
        self.assertEqual(preview_record_code('department'), 'DEP-0003')
        self.assertEqual(reserve_record_code('department', for_proposal=True), 'DEP-0003')
