# Ladder progress policy

Progress reporting is optional and observational.

- Order execution must not depend on frontend progress delivery.
- Progress payload construction and publication must be exception-safe.
- Built-in frontend progress callbacks must not wait for UI locks.
- Intermediate updates may be coalesced or dropped.
- Telegram message edits must not delay exchange submissions.
- WebTrade browser disconnection must not cancel execution.
- Progress failures must never trigger order resubmission.
- Acknowledged orders must not be presented as verified orders.
- Final execution results remain independent of progress delivery.
- Exchange rejection, uncertainty, rate limits, and reconciliation
  safeguards remain enforced.
- Future exchange adapters must follow the same progress policy.

Direct third-party synchronous callbacks are not guaranteed to be
non-blocking. Built-in frontends must supply non-blocking observers.
