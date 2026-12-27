# Troubleshooting: "I can't see a request"

Use this guide when someone says a request is missing from their queue. Work through the steps in order. Most cases end at step 1 or 2.

## 1. Find out who holds the request now

Open the request as the requester, an admin or an auditor. The **"Now with"** card names the stage, the role, the people who can act, and the next action. The same data is in the API as `current_holder` on `GET /api/requisitions/<id>/`.

- If the person asking isn't listed there, the request isn't waiting for them. Tell them who it is waiting for.
- If the card shows **Finance budget check**, school approval is done. The request now waits in the Finance approval queue (`pms.finance.review`). It goes to Procurement only after Finance approves.
- If the stage is **Sourcing** or later (Quotations, Evaluation, Award, Purchase order, Contract, Delivery, Payment), the request has moved on to Procurement. On an approved parent request the card follows its first follow-on (fulfilment) request.

## 2. Check that the person has the right permission and school

Catalogue reviews and approvals are routed by **request class** and **place**:

| Request class | Review permission | Approve permission |
| --- | --- | --- |
| Academic | `pms.requisition.review.academic` | `pms.requisition.approve.academic` |
| Non-academic | `pms.requisition.review.non_academic` | `pms.requisition.approve.non_academic` |
| Shop | `pms.requisition.review.shop` | `pms.requisition.approve.shop` |

`pms.requisition.review` and `pms.requisition.approve` cover all classes.

The person also has to be attached to the request's school or shop in GreenHill Auth. **Staff with no school or shop link cover every school.** So a missing link is rarely the cause, but a link to the *wrong* school is.

To fix it, change the role or school in GreenHill Auth. The person then signs out and back in, so the new grants reach PMS.

## 3. Check the request's status and class

- **Draft** or **Returned**: only the requester sees it until they submit it again.
- **Wrong class**: a request filed as non-academic never reaches academic-only reviewers. Ask the requester to fix the class on a returned request.
- **Already claimed**: when someone claims a review, it leaves the other reviewers' queues. The "Now with" card shows the claimant.

## 4. Check the notification

Every handoff (submitted, reviewed, approved, Finance decision, ready for sourcing, award) creates an in-app notification for the next people. If the bell shows nothing:

- No one held the needed permission when the handoff happened. Fix step 2. The request still appears in the queue once the permission is granted.
- Email is a separate channel. It needs `DEFAULT_FROM_EMAIL` and the mail transport set in production. Failed award emails create an "Award emails not sent" notification for Procurement.

## 5. Read the audit trail

Auditors and admins can open **Audit → Requests → (request) → Download trail (CSV)**. The API is `GET /api/audit/requests/<id>/history/export/`. The file lists every action on the request and on its follow-on requests, oldest first. It covers reviews, approvals, Finance decisions, sourcing, award, the order or contract, delivery and payment, with who did each and when. The last row shows where the request stopped.

## 6. Still stuck

Send the developers:

- The request reference (`REQ-0000`).
- The username of the person who can't see it.
- The audit-trail CSV.
- A screenshot of the "Now with" card.

## Settings that change the route

- `CATALOGUE_FINANCE_STEP` (default on) adds the Finance budget check before Procurement. If an inactive approval level named "Finance" exists, the step is skipped.
- Approval rules and workflow routes in **Configuration** can add higher approval levels, such as Board or CFO, above set amounts.
