from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from .sourcing import validate_policy, validate_quote_minimum


class SourcingPolicyGuardTests(SimpleTestCase):
    @patch('configuration.models.ProcurementRule.objects')
    def test_rule_required_when_active_policies_exist(self, rules):
        rules.filter.return_value.exists.return_value = True
        document = SimpleNamespace(procurement_rule_id=None, kind='RFQ')
        with self.assertRaises(ValidationError):
            validate_policy(document, [object()])

    @patch('configuration.models.ProcurementRule.objects')
    def test_legacy_single_request_allowed_without_active_policies(self, rules):
        rules.filter.return_value.exists.return_value = False
        validate_policy(SimpleNamespace(procurement_rule_id=None, kind='RFQ'), [object()])

    @patch('requisitions.services.approval_request_total', return_value=100)
    def test_rule_requiring_rfq_rejects_rfp(self, _total):
        rule = SimpleNamespace(is_active=True, procurement_method='rfp', currency='UGX',
                               min_amount=0, max_amount=None, requires_rfq=True)
        document = SimpleNamespace(procurement_rule_id=1, procurement_rule=rule, kind='RFP')
        with self.assertRaises(ValidationError):
            validate_policy(document, [object()])

    @patch('requisitions.sourcing.SupplierQuote.objects')
    def test_award_requires_actual_supplier_quotations(self, quotes):
        document = SimpleNamespace(procurement_rule_id=1, procurement_rule=SimpleNamespace(minimum_quotes=3))
        count = quotes.filter.return_value.values.return_value.distinct.return_value.count
        count.return_value = 2
        with self.assertRaises(ValidationError):
            validate_quote_minimum(document)
        count.return_value = 3
        validate_quote_minimum(document)
