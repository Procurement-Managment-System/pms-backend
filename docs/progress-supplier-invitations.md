# Supplier invitation progress

Local isolated PostgreSQL baseline: 1,590 tests, 30 failures and 8 errors.
Sorted failure IDs: `/tmp/baseline-failures.txt`.
OpenAPI baseline: 67 warnings (63 unique), 268 errors (50 unique).
The existing feature branch predates the email-polish merge.

| Task | Status | Commit | Notes |
|---|---|---|---|
| S1 | DONE | `cc124bb` | Full suite matched the 38 baseline IDs. |
| S2 | BLOCKED | | Four existing tests in suppliers/tests.py assert 201 or 400 on manual POST. The allowed class-level override cannot preserve those assertions with the required 410. No implementation edited or stashed. |
| S3 | DONE | `74ebf87`, `3e44cb8`, `25ad057` | 1,597 tests, same 38 baseline IDs. Schema counts unchanged. |
| S4 | DONE | `1a044a4`, `132d035` | 1,602 tests, same 38 baseline IDs. |
| S5 | DONE | `2563c2f` | 1,602 tests, same 38 baseline IDs. Django and migration checks clean. Schema 67 warnings and 268 errors, unchanged. |

## S1 inventory

- `SupplierListCreateView.post` writes a supplier through `SupplierSerializer` and `audited_create`. Procurement and permitted administrators can use it. The separate supplier detail API and the frontend registry list and detail APIs can read or update existing suppliers, with no create method.
- The public code request issues and emails a code without creating a supplier. `SupplierOnboardingVerifyView.post` verifies it and calls `create_supplier_user`, which creates a pending supplier, enabled native user, Supplier group membership and primary supplier account link. The old direct public route already returns 410.
- `SupplierAdmin` permits normal Django admin creation to staff granted model add permission. The supplier account admin and procurement account-link view link existing records. No management command, seed, or fixture that creates a supplier was found. Test setup creates model rows directly in audit-related lifecycle, configuration, contracts, evaluations, invoices, reports, requisitions, stores and supplier test suites. These helpers are unreachable from the application.
- Siama Ismail introduced the OTP views in `suppliers/views.py`, request and verify serializers in `suppliers/serializers.py`, service functions in `suppliers/services.py`, the model in `suppliers/models.py` and migration 0008, and their initial routes in `suppliers/urls.py`. The URLs file was most recently changed by tendo-angella for attachment downloads.
- Staff POST coverage in `suppliers/tests.py`: `test_anonymous_requests_are_rejected_on_all_endpoints`, `test_non_admin_is_forbidden_on_all_endpoints`, `test_admin_creates_supplier_and_records_audit`, `test_invalid_supplier_data_returns_400`, `test_registration_number_must_be_unique_when_provided`, and `test_sup_001_rejection_reason_migration_field_and_system_admin_supplier_permissions`. `audit/tests.py::test_auditor_cannot_mutate_domain_endpoints` asserts denial.
- Public POST coverage in `suppliers/tests.py`: `SupplierLegacyRegistrationTests.test_legacy_registration_endpoint_is_disabled`, and the nine `SupplierOnboardingOTPTests` covering issuing, verifying, incorrect and expired codes, existing email, missing or configured transport, form validation and duplicate registration numbers. `core/test_e2e_lifecycle.py::P8LifecycleTests.test_p8_purchase_request_runs_from_request_to_payment` requests and verifies a code as part of the test. Supplier and Store Manager resolver tests allowlist all public registration routes.
- `publish_solicitation` checks requisition permissions, policy, time and the minimum number of active suppliers before publishing. It creates one invitation per chosen supplier, queues `deliver_invitation` after commit, and alerts linked users. Delivery locks the invitation, rechecks solicitation and supplier eligibility, and sends the PDF and private response link to the saved email. It records delivery status and supports existing retries.
- `SupplierApproveView.post` locks and transitions a pending supplier to active, records the change, then alerts enabled linked users. It does not change the user account or issue an RFQ invitation.
