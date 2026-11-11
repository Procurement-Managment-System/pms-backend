# PMS API access inventory for SSO enforcement

Prepared from the current `dev` source tree before changing enforcement. No access-control code was changed for this inventory.

## Current baseline

- DRF authentication: `SessionAuthentication`.
- DRF default permission: `IsAuthenticated`.
- `PMS_AUTH_ENFORCED` is not currently defined in this branch.
- `PMS_OPEN_ACCESS` currently defaults to `False`; current `core.permissions` no longer consults it.
- Thus a route marked `IsAuthenticated` is session-protected; named custom permissions apply the conditions below.
- Current staff/superuser shortcuts are still present in `IsSystemAdmin`, `IsStrictSystemAdmin`, `CanAccessProcurement`, `CanAccessFinance`, and `IsAdminOrReadOnly` write access. These need PMS group-role replacements in the enforcement step.
- `AllowAny` DRF views below are public. The user-facing supplier invite is explicitly token-addressed and must remain public.
- Django Admin is a separate `AdminSite`, not governed by DRF defaults: `/admin/login/` is public; admin index and model operations require staff/admin permission. Caddy also serves static assets publicly.

## DRF and plain Django API views

| View | Effective permission today | Route(s) |
|---|---|---|
| `approvals.views.ApprovalLevelDetailView` | `IsAdminOrReadOnly` | `/api/approval-levels/<int:pk>/` |
| `approvals.views.ApprovalLevelListCreateView` | `IsAdminOrReadOnly` | `/api/approval-levels/` |
| `approvals.views.ApprovalRuleDetailView` | `IsAdminOrReadOnly` | `/api/approval-rules/<int:pk>/` |
| `approvals.views.ApprovalRuleListCreateView` | `IsAdminOrReadOnly` | `/api/approval-rules/` |
| `approvals.views.DelegationDetailView` | `IsAdminOrReadOnly` | `/api/delegations/<int:pk>/` |
| `approvals.views.DelegationListCreateView` | `IsAdminOrReadOnly` | `/api/delegations/` |
| `audit.views.AuditLogDetailView` | `CanAccessProcurement` | `/api/audit-logs/<int:pk>/` |
| `audit.views.AuditLogListView` | `CanAccessProcurement` | `/api/audit-logs/` |
| `audit.views.FinanceAuditLogListView` | `CanAccessFinance` | `/api/finance/audit-logs/` |
| `catalogue.views.CatalogueCategoryDetailView` | `IsAdminOrReadOnly` | `/api/frontend/categories/<int:pk>/` |
| `catalogue.views.CatalogueCategoryListView` | `IsAdminOrReadOnly` | `/api/frontend/categories/` |
| `catalogue.views.CatalogueItemDetailView` | `IsAdminOrReadOnly` | `/api/catalogue/items/<int:pk>/` |
| `catalogue.views.CatalogueItemListView` | `IsAdminOrReadOnly` | `/api/catalogue/items/` |
| `catalogue.views.CatalogueReviewView` | `IsActiveUser` | `/api/catalogue/submissions/<int:pk>/review/` |
| `catalogue.views.CatalogueSourceView` | `IsActiveUser` | `/api/catalogue/submissions/<int:pk>/source/` |
| `catalogue.views.CatalogueSubmissionView` | `IsActiveUser` | `/api/catalogue/submissions/` |
| `catalogue.views.FrontendCatalogueDetailView` | `IsAdminOrReadOnly` | `/api/frontend/catalogue/<int:pk>/` |
| `catalogue.views.FrontendCatalogueListView` | `IsAdminOrReadOnly` | `/api/frontend/catalogue/` |
| `configuration.views.ArchiveEligibleRequisitionListView` | `IsStrictSystemAdmin` | `/api/archive/requisitions/eligible/` |
| `configuration.views.ArchiveRequisitionDetailView` | `IsStrictSystemAdmin` | `/api/archive/requisitions/<int:pk>/` |
| `configuration.views.ArchiveRequisitionListView` | `IsStrictSystemAdmin` | `/api/archive/requisitions/` |
| `configuration.views.ArchiveRequisitionView` | `IsStrictSystemAdmin` | `/api/archive/requisitions/<int:pk>/archive/` |
| `configuration.views.ConfigurationChangeDetailView` | `IsSystemAdmin` | `/api/configuration/changes/<int:pk>/` |
| `configuration.views.ConfigurationChangeListView` | `IsAuthenticated (method-dependent; see notes)` | `/api/configuration/changes/` |
| `configuration.views.ConfigurationChangeReviewView` | `IsAuthenticated` | `/api/configuration/changes/<int:pk>/review/` |
| `configuration.views.ConfigurationCodeView` | `IsAuthenticated` | `/api/configuration/codes/` |
| `configuration.views.ConfigurationNotificationPreviewView` | `IsSystemAdmin` | `/api/configuration/notification-preview/` |
| `configuration.views.ConfigurationOverviewView` | `IsSystemAdmin` | `/api/configuration/overview/` |
| `configuration.views.ConfigurationRouteSimulationView` | `IsSystemAdmin` | `/api/configuration/simulate/` |
| `configuration.views.ConfigurationWorkspaceView` | `IsSystemAdmin` | `/api/configuration/workspace/` |
| `configuration.views.DocumentTemplateDownloadView` | `IsSystemAdmin` | `/api/configuration/document-templates/<int:pk>/download/` |
| `configuration.views.DocumentTemplateGenerateView` | `CanAccessProcurement` | `/api/configuration/document-templates/generate/` |
| `configuration.views.DocumentTemplateUploadView` | `IsSystemAdmin` | `/api/configuration/document-templates/` |
| `configuration.views.EscalationRuleDetailView` | `IsAdminOrReadOnly` | `/api/escalation-rules/<int:pk>/` |
| `configuration.views.EscalationRuleListCreateView` | `IsAdminOrReadOnly` | `/api/escalation-rules/` |
| `configuration.views.FinancialPeriodDetailView` | `IsAdminOrReadOnly` | `/api/financial-periods/<int:pk>/` |
| `configuration.views.FinancialPeriodListCreateView` | `IsAdminOrReadOnly` | `/api/financial-periods/` |
| `configuration.views.ProcurementRuleDetailView` | `IsAdminOrReadOnly` | `/api/procurement-rules/<int:pk>/` |
| `configuration.views.ProcurementRuleListCreateView` | `IsAdminOrReadOnly` | `/api/procurement-rules/` |
| `configuration.views.RestoreRequisitionView` | `IsStrictSystemAdmin` | `/api/archive/requisitions/<int:pk>/restore/` |
| `configuration.views.RetentionPolicyDetailView` | `IsStrictSystemAdmin` | `/api/retention-policies/<int:pk>/` |
| `configuration.views.RetentionPolicyListCreateView` | `IsStrictSystemAdmin` | `/api/retention-policies/` |
| `configuration.views.SystemSettingDetailView` | `IsAdminOrReadOnly` | `/api/system-settings/<int:pk>/` |
| `configuration.views.SystemSettingListCreateView` | `IsAdminOrReadOnly` | `/api/system-settings/` |
| `configuration.views.WorkflowRouteDetailView` | `IsAdminOrReadOnly` | `/api/workflow-routes/<int:pk>/` |
| `configuration.views.WorkflowRouteListCreateView` | `IsAdminOrReadOnly` | `/api/workflow-routes/` |
| `configuration.views.WorkflowRouteStageDetailView` | `IsAdminOrReadOnly` | `/api/workflow-route-stages/<int:pk>/` |
| `configuration.views.WorkflowRouteStageListCreateView` | `IsAdminOrReadOnly` | `/api/workflow-route-stages/` |
| `dashboard.views.AdminDashboardSummaryView` | `IsSystemAdmin` | `/admin/dashboard/summary/`<br>`/api/admin/dashboard/summary/` |
| `dashboard.views.AdminUserRoleAssignmentView` | `IsSystemAdmin` | `/admin/users/<int:user_id>/role`<br>`/api/admin/users/<int:user_id>/role` |
| `dashboard.views.DepartmentDashboardView` | `IsAuthenticated` | `/api/department/dashboard/` |
| `dashboard.views.FinanceBudgetDashboardView` | `CanAccessFinance` | `/api/finance/budget-dashboard/` |
| `dashboard.views.FrontendAdminDashboardView` | `CanViewWorkspace` | `/admin/dashboard/`<br>`/api/admin/dashboard/`<br>`/api/frontend/dashboard/` |
| `deliveries.views.DeliveryConfirmView` | `IsAuthenticated` | `/api/requisitions/<int:pk>/delivery/confirm/` |
| `deliveries.views.DeliveryDetailView` | `IsAuthenticated` | `/api/requisitions/<int:pk>/delivery/` |
| `deliveries.views.DeliveryListAPIView` | `IsAuthenticated` | `/api/deliveries/` |
| `deliveries.views.DeliveryRecordView` | `IsSystemAdmin` | `/api/requisitions/<int:pk>/delivery/record/` |
| `deliveries.views.DeliveryReportView` | `IsAuthenticated` | `/api/requisitions/<int:pk>/delivery/report/` |
| `departments.views.AssignDepartmentHeadView` | `IsSystemAdmin` | `/api/departments/<int:pk>/assign-head/` |
| `departments.views.AssignableUserListView` | `IsSystemAdmin` | `/api/department-head-candidates/` |
| `departments.views.CampusDetailView` | `IsSystemAdmin` | `/api/campuses/<int:pk>/` |
| `departments.views.CampusListCreateView` | `IsSystemAdmin (method-dependent; see notes)` | `/api/campuses/` |
| `departments.views.CostCenterDetailView` | `IsSystemAdmin` | `/api/cost-centers/<int:pk>/` |
| `departments.views.CostCenterListCreateView` | `IsSystemAdmin` | `/api/cost-centers/` |
| `departments.views.DepartmentDetailView` | `IsSystemAdmin` | `/api/departments/<int:pk>/` |
| `departments.views.DepartmentListCreateView` | `IsSystemAdmin (method-dependent; see notes)` | `/api/departments/` |
| `departments.views.DepartmentMembershipDetailView` | `IsSystemAdmin` | `/api/department-memberships/<int:pk>/` |
| `departments.views.DepartmentMembershipListCreateView` | `IsSystemAdmin` | `/api/department-memberships/` |
| `departments.views.RemoveDepartmentHeadView` | `IsSystemAdmin` | `/api/departments/<int:pk>/remove-head/` |
| `drf_spectacular.views.SpectacularAPIView` | `AllowAny` | `/api/schema/` |
| `drf_spectacular.views.SpectacularRedocView` | `AllowAny` | `/api/redoc/` |
| `drf_spectacular.views.SpectacularSwaggerView` | `AllowAny` | `/api/docs/`<br>`/` |
| `notifications.views.FinanceNotificationDetailView` | `CanAccessFinance` | `/api/finance/notifications/<int:pk>/` |
| `notifications.views.FinanceNotificationListView` | `CanAccessFinance` | `/api/finance/notifications/` |
| `notifications.views.FinanceNotificationOpenView` | `CanAccessFinance` | `/api/finance/notifications/<int:pk>/open/` |
| `notifications.views.FinanceNotificationReadAllView` | `CanAccessFinance` | `/api/finance/notifications/read-all/` |
| `notifications.views.FinanceNotificationReadView` | `CanAccessFinance` | `/api/finance/notifications/<int:pk>/read/` |
| `notifications.views.NotificationDetailView` | `IsActiveUser` | `/api/notifications/<int:pk>/` |
| `notifications.views.NotificationListView` | `IsActiveUser` | `/api/notifications/` |
| `notifications.views.NotificationOpenView` | `IsActiveUser` | `/api/notifications/<int:pk>/open/` |
| `notifications.views.NotificationReadAllView` | `IsActiveUser` | `/api/notifications/read-all/` |
| `notifications.views.NotificationReadView` | `IsActiveUser` | `/api/notifications/<int:pk>/read/` |
| `notifications.views.NotificationRuleDetailView` | `IsAdminOrReadOnly` | `/api/notification-rules/<int:pk>/` |
| `notifications.views.NotificationRuleListView` | `IsAdminOrReadOnly` | `/api/notification-rules/` |
| `notifications.views.NotificationTemplateDetailView` | `IsAdminOrReadOnly` | `/api/notification-templates/<int:pk>/` |
| `notifications.views.NotificationTemplateListView` | `IsAdminOrReadOnly` | `/api/notification-templates/` |
| `reports.views.ReportDetailView` | `IsAuthenticated` | `/api/reports/<int:pk>/` |
| `reports.views.ReportExportView` | `IsAuthenticated` | `/api/reports/<int:pk>/export/` |
| `reports.views.ReportListCreateView` | `IsAuthenticated` | `/api/reports/` |
| `reports.views.ReportTypeListView` | `IsAuthenticated` | `/api/reports/types/` |
| `requisitions.views.BidEvaluationDetailView` | `CanAccessProcurement` | `/api/procurement/bid-evaluations/<int:pk>/` |
| `requisitions.views.BidEvaluationListCreateView` | `CanAccessProcurement` | `/api/procurement/bid-evaluations/` |
| `requisitions.views.ConflictOfInterestDeclarationDetailView` | `CanAccessProcurement` | `/api/procurement/coi-declarations/<int:pk>/` |
| `requisitions.views.ConflictOfInterestDeclarationListCreateView` | `CanAccessProcurement` | `/api/procurement/coi-declarations/` |
| `requisitions.views.DepartmentBudgetView` | `IsAuthenticated` | `/api/requisitions/budget/` |
| `requisitions.views.ExternalApprovalDecisionView` | `CanAccessProcurement` | `/api/procurement/external-approvals/<uuid:token>/decision/` |
| `requisitions.views.ExternalApprovalLinkDetailView` | `CanAccessProcurement` | `/api/procurement/external-approvals/<int:pk>/` |
| `requisitions.views.ExternalApprovalLinkListCreateView` | `CanAccessProcurement` | `/api/procurement/external-approvals/` |
| `requisitions.views.FinanceDocumentVerificationDecisionView` | `CanAccessFinance` | `/api/finance/document-verifications/<int:pk>/decision/` |
| `requisitions.views.FinanceDocumentVerificationListView` | `CanAccessFinance` | `/api/finance/document-verifications/` |
| `requisitions.views.FinanceRequisitionRejectView` | `CanAccessFinance` | `/api/finance/review/<int:pk>/reject/` |
| `requisitions.views.FinanceRequisitionReturnView` | `CanAccessFinance` | `/api/finance/review/<int:pk>/return/` |
| `requisitions.views.FinanceReviewDetailView` | `CanAccessFinance` | `/api/finance/review/<int:pk>/` |
| `requisitions.views.FinanceReviewListView` | `CanAccessFinance` | `/api/finance/review/` |
| `requisitions.views.MyRequisitionAttachmentDetailView` | `IsAuthenticated` | `/api/requisitions/my/<int:pk>/attachments/<int:attachment_id>/` |
| `requisitions.views.MyRequisitionAttachmentListCreateView` | `IsAuthenticated` | `/api/requisitions/my/<int:pk>/attachments/` |
| `requisitions.views.MyRequisitionDetailView` | `IsAuthenticated` | `/api/requisitions/my/<int:pk>/` |
| `requisitions.views.MyRequisitionListCreateView` | `IsAuthenticated` | `/api/requisitions/my/` |
| `requisitions.views.MyRequisitionSubmitView` | `IsAuthenticated` | `/api/requisitions/my/<int:pk>/submit/` |
| `requisitions.views.PaymentConfirmView` | `CanAccessFinance` | `/api/finance/payments/confirm/` |
| `requisitions.views.PaymentDetailView` | `CanAccessFinance` | `/api/finance/payments/<int:pk>/` |
| `requisitions.views.PaymentEvidenceView` | `CanAccessFinance` | `/api/finance/payments/<int:pk>/evidence/` |
| `requisitions.views.PaymentListView` | `CanAccessFinance` | `/api/finance/payments/` |
| `requisitions.views.RequisitionApprovalHistoryView` | `IsAuthenticated` | `/api/requisitions/<int:pk>/approval-history/` |
| `requisitions.views.RequisitionApproveView` | `IsAuthenticated` | `/api/requisitions/<int:pk>/approve/` |
| `requisitions.views.RequisitionAuthorizeExceptionView` | `CanAccessFinance` | `/api/requisitions/<int:pk>/authorize-exception/` |
| `requisitions.views.RequisitionDetailView` | `IsAuthenticated` | `/api/requisitions/<int:pk>/` |
| `requisitions.views.RequisitionFinanceBudgetValidationView` | `CanAccessFinance` | `/api/requisitions/<int:pk>/finance-budget-validation/` |
| `requisitions.views.RequisitionListCreateView` | `IsAuthenticated` | `/api/requisitions/` |
| `requisitions.views.RequisitionReceiveView` | `IsSystemAdmin` | `/api/requisitions/<int:pk>/receive/` |
| `requisitions.views.RequisitionRejectView` | `IsAuthenticated` | `/api/requisitions/<int:pk>/reject/` |
| `requisitions.views.RequisitionReturnView` | `IsAuthenticated` | `/api/requisitions/<int:pk>/return/` |
| `requisitions.views.RequisitionReviewDetailView` | `IsAuthenticated` | `/api/requisitions/review/<int:pk>/` |
| `requisitions.views.RequisitionReviewListView` | `IsAuthenticated` | `/api/requisitions/review/` |
| `requisitions.views.RequisitionSubmitView` | `IsAuthenticated` | `/api/requisitions/<int:pk>/submit/` |
| `requisitions.views.RequisitionTrackingView` | `IsAuthenticated` | `/api/requisitions/<int:pk>/tracking/` |
| `requisitions.views.SingleSourcePurchaseDetailView` | `CanAccessProcurement` | `/api/requisitions/single-source/<int:pk>/` |
| `requisitions.views.SingleSourcePurchaseListCreateView` | `CanAccessProcurement` | `/api/requisitions/single-source/` |
| `requisitions.views.SolicitationDetailView` | `CanAccessProcurement` | `/api/requisitions/solicitations/<int:pk>/` |
| `requisitions.views.SolicitationListCreateView` | `CanAccessProcurement` | `/api/requisitions/solicitations/` |
| `requisitions.views.SolicitationPublishView` | `CanAccessProcurement` | `/api/requisitions/solicitations/<int:pk>/publish/` |
| `requisitions.views.SolicitationQuotesView` | `CanAccessProcurement` | `/api/requisitions/solicitations/<int:pk>/quotes/` |
| `requisitions.views.SolicitationRetryView` | `CanAccessProcurement` | `/api/requisitions/solicitations/<int:pk>/retry-invitations/` |
| `requisitions.views.SpecificationDelegateView` | `IsAuthenticated` | `/api/requisitions/<int:pk>/delegate/` |
| `requisitions.views.SpecificationDelegationListView` | `IsAuthenticated` | `/api/requisitions/specification-delegations/` |
| `requisitions.views.SupplierSolicitationView` | `AllowAny` | `/api/requisitions/supplier-invitations/<uuid:token>/` |
| `requisitions.views.TechnicalSpecificationView` | `IsAuthenticated` | `/api/requisitions/<int:pk>/specifications/` |
| `suppliers.views.FrontendSupplierDetailView` | `IsAdminOrReadOnly` | `/api/frontend/suppliers/<int:pk>/` |
| `suppliers.views.FrontendSupplierListView` | `IsAdminOrReadOnly` | `/api/frontend/suppliers/` |
| `suppliers.views.SupplierDetailView` | `IsSystemAdmin` | `/api/suppliers/suppliers/<int:pk>/` |
| `suppliers.views.SupplierFollowUpDetailView` | `CanAccessProcurement` | `/api/suppliers/suppliers/performance/follow-ups/<int:pk>/` |
| `suppliers.views.SupplierFollowUpListView` | `CanAccessProcurement` | `/api/suppliers/suppliers/performance/follow-ups/` |
| `suppliers.views.SupplierListCreateView` | `IsSystemAdmin` | `/api/suppliers/suppliers/` |
| `suppliers.views.SupplierPerformanceView` | `CanAccessProcurement` | `/api/suppliers/suppliers/performance/` |
| `users.auth_views.login_view` | `Public plain Django view (POST mutations require CSRF)` | `/api/auth/login/` |
| `users.auth_views.logout_view` | `Public plain Django view (POST mutations require CSRF)` | `/api/auth/logout/` |
| `users.auth_views.session_view` | `Public plain Django view (POST mutations require CSRF)` | `/api/auth/session/` |
| `users.views.PersonalProfileView` | `IsActiveUser` | `/api/users/me/` |
| `users.views.RoleDetailView` | `IsStrictSystemAdmin` | `/api/roles/<int:pk>/` |
| `users.views.RoleListCreateView` | `IsStrictSystemAdmin` | `/api/roles/` |
| `users.views.UserDetailView` | `IsStrictSystemAdmin` | `/api/users/<int:pk>/` |
| `users.views.UserListCreateView` | `IsStrictSystemAdmin` | `/api/users/` |

## Permission behavior

- `IsAuthenticated`: any signed-in active session accepted by Django/DRF; object/queryset scoping may further restrict data.
- `IsActiveUser`: authenticated and active account.
- `IsSystemAdmin`: authenticated `is_staff` or `is_superuser` (not PMS group roles today).
- `IsStrictSystemAdmin`: active, authenticated staff or superuser.
- `CanAccessProcurement`: active authenticated user who is staff/superuser or in a group matching procurement/procurement officer/procurement manager.
- `CanAccessFinance`: active authenticated user who is staff/superuser or in a finance/finance officer/CFO/chief financial officer group.
- `IsAdminOrReadOnly`: authenticated users can use safe methods; writes require staff/superuser.
- `CanViewWorkspace`: currently delegates to the staff/superuser `IsSystemAdmin` rule.
- `DepartmentListCreateView` and `CampusListCreateView`: GET uses `IsSystemAdmin`; POST uses `IsActiveUser` (their `get_permissions()` overrides the class default).
- `ConfigurationChangeListView`: GET uses `IsAuthenticated`; POST uses `IsSystemAdmin`.
- Additional domain checks use `is_staff` / `is_superuser` in audit, catalogue, delivery, reporting, requisition, and configuration service/view logic. Request workflow visibility also checks group names matching Finance (`finance`, `finance officer`, `cfo`, `chief financial officer`) and Budget Holder (`budget holder`, `budget_holder`, `budget-holder`); approval-level routing uses the configured role name in Django groups. These helper checks must also be converted during enforcement, not just DRF permission classes.
- Native `/api/auth/session/`, `/api/auth/login/`, `/api/auth/logout/` are plain Django functions, not DRF views: session GET and login POST are public; login/logout POST require CSRF. Login/logout are current password/session authentication.

## Public endpoints to preserve or explicitly decide

- `/api/requisitions/supplier-invitations/<uuid:token>/` — `SupplierSolicitationView`, `AllowAny`; access relies on the invitation token and must remain public.
- `/api/schema/`, `/api/docs/`, `/api/redoc/`, `/` — schema/docs views use `AllowAny`; decide whether production docs should remain public.
- `/api/auth/session/`, `/api/auth/login/`, `/api/auth/logout/` — native plain Django login/session endpoints. Preserve for the current login path while SSO/enforcement switches are off.
- `/admin/login/` and static assets are public infrastructure routes. Admin data/actions remain staff-protected by Django AdminSite.
- The React supplier-onboarding page is a public frontend page, but its current calls to `/api/frontend/session/` and `/api/frontend/supplier-onboarding/` have no matching backend URL patterns. They currently 404, so neither should be marked public by assumption; the page’s intended session/verification contract needs to be decided before enforcement.

## SSO routing gap to address before go-live

- `shared_auth/urls.py` defines the BFF `login/`, `callback/`, `session/`, and `logout/` views, but current `core/urls.py` does not include `shared_auth.urls`. These BFF routes are therefore not currently routable. The enforcement/backend integration step must mount them (without replacing the native endpoints until the switch behavior is specified).
- Current production `/backend/` prefix is stripped by Caddy; after mounting under `auth/`, the external callback will be `/backend/auth/callback/` and Django route `/auth/callback/`.

## Group names and future Auth role codes

These are the proposed exact PMS Django group names, based on the role identifiers you supplied; their group rows and membership counts were not inspected because the database is out of scope. The Auth codes can map to them when the Auth team adds PMS roles:

| PMS Django group | Future Auth role code |
|---|---|
| `system_administrator` | `pms.system_administrator` |
| `general_user` | `pms.general_user` |
| `department_head` | `pms.department_head` |
| `budget_holder` | `pms.budget_holder` |
| `finance` | `pms.finance` |
| `procurement_officer` | `pms.procurement_officer` |
| `cfo` | `pms.cfo` |
| `store_manager` | `pms.store_manager` |

This is a source-level inventory. The next enforcement step must explicitly select the public allowlist, then test those endpoints anonymously with enforcement enabled before enabling the switch.
- Django Admin route family: `admin.site.urls` provides `/admin/` index, `/admin/login/`, logout, password change, model changelist/add/change/delete/history and model redirect routes for registered models under `auth`, `audit`, `notifications`, `approvals`, `configuration`, `departments`, `reports`, `users`, `suppliers`, `requisitions`, `catalogue`, and `deliveries`. `/admin/login/` is public; AdminSite data/actions and model redirect handlers require an authorized staff session. These use Django AdminSite checks, not DRF permissions.
