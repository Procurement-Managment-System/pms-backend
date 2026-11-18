# Goods and services catalogue

## Requirements agreed with the owner

- Keep existing item IDs, generated codes, category links and request history.
- Store item name, goods/services type, unit of measure and description on the catalogue item.
- Keep requested quantity on each requisition line. Do not import workbook quantities as catalogue quantities.
- Calculate usage from distinct submitted requests in the last 90 days: High at 5 or more requests; otherwise Low. Exclude drafts and rejected requests. Count multiple lines for the same item in one request once for frequency, while summing their quantities separately.
- Support availability on both categories and items: shared across the system, limited to a school, or limited to a department within that school.
- Keep school and department as a paired assignment. Do not use independent school and department lists that could accidentally allow the wrong combinations.
- Allow multiple explicit assignments for a shared item/category, without creating duplicate item identities or codes.
- Existing records remain shared until explicitly assigned. Do not infer school or department ownership from worksheet names.
- Validate that an assigned department belongs to the assigned school. Inactive or pending organisation records cannot receive new assignments.
- Apply availability to catalogue lists, searches, category counts, item details, cart selection and requisition validation. A direct item ID must not bypass availability.
- An item's own restrictions and its category's restrictions must both be satisfied. For an item linked to multiple categories, at least one category must be available; return only available category labels to requesters.
- Allow administrators and authorised reviewers to manage the full catalogue. Request creation must still use the requester's assigned school and department.
- Keep catalogue changes under the existing Finance review and audit process.
- Preserve category identities/codes for the later cost-centre mapping. Budget modelling is a separate task; no automatic name-based budget links yet.

## Data preparation

The owner confirmed `GHL Procurement Items and Categories (Oct 2026) (1).xlsx` on 18 November 2026. Its SHA-256 is `a8f8c92099d1f760649d2d95155523e76eadc5ea2f9a26be3e4f5b12eb769867`.
Salaries, wages, allowances and payroll benefits are outside this procurement system, including procurement budgets. Exclude their outline sections and reject manual payroll entry. Preserve procurable staff goods and services such as uniforms and training. Account-code sheets remain reference material, not item codes or automatic cost-centre assignments.

Before applying a cleanup, produce a report of category assignments, missing units, conflicting packaging/units and unmatched existing items. Do not invent units, classify services solely from worksheet formatting, overwrite existing codes, or delete records because they do not appear in a source file.

On inspection, the currently configured Neon connection contained 3 catalogue items, 7 categories and no catalogue submissions. This does not establish the contents of Render's separate production branch. No catalogue data has been changed during this inspection.

## Implementation

- `models.py` and additive migrations store units and separate item/category availability tables.
- `units.py` normalises explicit units without guessing missing packaging.
- `usage.py` calculates the agreed request counts and requested quantities in SQL.
- `availability.py` validates organisation pairs and applies visibility and requisition rules.
- Serializers validate submitted data; the existing Finance publication service applies changes atomically and keeps audit records.
- Uploads accept optional Unit, School and Department columns. School and department values may be existing codes or exact names. Explicit paired assignments can also be edited in the interface.
- Existing codes, identities, request history and category memberships are preserved. Migrations add blank units and empty availability tables; they do not infer or reassign business data.

## Confirmed school types and preparation

- PRIMARY, NURSERY and Sec Schools provide school-type applicability, not campus IDs. Kitchen items and OTHERS are shared. The owner will supply campuses separately.
- Store one item/category with a list of applicable school types. Empty lists mean shared. Repeated source entries combine their types and category links; a shared occurrence keeps the item shared. Do not duplicate catalogue identities for schools.
- A school has an explicit Nursery, Primary or Secondary type. New schools automatically see matching and shared catalogue items. Existing schools remain unclassified until an administrator selects their type; do not infer it from names.
- Type restrictions and explicit campus/department pairs must match the same school. Category restrictions are also enforced by the catalogue and requisition checks.
- `manage.py prepare_catalogue SOURCE --output CLEAN.xlsx --report REPORT.json` creates a reviewable, single-row-per-item upload without database writes. Output keeps category links in Categories and type links in School types. Payroll is excluded, source quantities are omitted and ambiguous units stay blank.
- Name cleanup removes list bullets and redundant whitespace and compares names case-insensitively. Different specifications and packaging are not fuzzy-merged. Period/class headings remain source context. Food preparation services are distinguished from purchases of the food itself.
- Prepared files still go through Finance approval. Ordinary uploads continue to skip saved items, preserving their codes and history. The explicit Update matching items option proposes corrections to matching saved identities without replacing IDs/codes or publishing changes before review. Missing source units preserve vetted saved units. Ambiguous existing duplicate identities must be resolved explicitly. No production data has been replaced by the preparation command.
