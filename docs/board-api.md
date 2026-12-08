# Board Member API

All paths below are relative to /api/evaluations/.

## Collective Board review

- GET board/requisitions-for-review/ lists pending decisions available to the authenticated voter, with review reason, deadline, assigned count, votes cast, majority required, and the voter's clarification requests.
- POST board/requisitions/{id}/decision/ accepts decision (approved, rejected, or abstained) and comment (required for rejection). Each eligible member votes once. The first vote freezes the electorate; at least three eligible members are required. The existing workflow advances only when a majority is reached, or rejects when a majority becomes impossible.
- GET board/my-decisions/ lists only the caller's votes, receipts, and Board outcomes (including superseded submission rounds).
- POST board/requisitions/{id}/clarifications/ accepts question. It does not return or reject the requisition. Submitted request versions remain locked; resubmission starts a new ballot round.
- Permanent members with the Board role are automatically eligible at explicit Board stages; external members require an accepted invitation for the request. The requester is excluded. Evaluation Committee stages are not Board stages.

## CFO coordination

- GET/POST board/requisitions/{id}/invitations/ retains the existing invitation process and exposes participation status and collective outcome, not individual vote choices.
- POST board/requisitions/{id}/deadline/ accepts decision_due (YYYY-MM-DD). A common deadline applies to all voters in that submission. Existing invitation-specific deadlines remain the fallback.
- POST board/requisitions/{id}/remind/{member_id}/ records an in-app reminder for a pending voter, deduplicated by member, request, submission and day.
- POST board/requisitions/{id}/clarifications/{question_id}/respond/ accepts response. Only the CFO can respond.
- Invitations cannot change the electorate after voting begins. A deadline can be extended by the CFO; expiry prevents further votes but does not automatically reject the requisition. A separate governance decision is required before adding automatic expiry resolution.

## Routing and deployment

- An active UGX procurement value band marked requires_board_approval selects a matching configured route with a required explicit Board stage. If none exists, submission fails with a configuration error rather than skipping the required stage. Exception authorization also requires a Board stage when the value band requires one.
- Ordinary requests retain existing route selection. No threshold or route is created automatically. Administrators must configure the appropriate Board route and eligible members before enabling a Board-required value band.
- Migration 0010_boardclarification adds the BoardClarification and BoardReviewDeadline tables; existing ballot and vote records are retained.
- No production migration is run by development or tests. Deployment requires the standard reviewed migration process.

## Legacy Board APIs

Profile-only legacy Board approvals remain at board/member/requisitions-for-review/ and board/member/requisitions/{id}/decision/. Existing package, document, exception, report and notification endpoints remain available under their existing permission checks. Collective Board stages cannot be decided through the older single-reviewer API or general requisition approve/reject path.
