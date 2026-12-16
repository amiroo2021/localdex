# LocalDex ladder execution policy

Applies to all current and future exchange adapters, including
Telegram futures, Telegram spot and WebTrade.

- Prefer qualified native batch or bulk order submission.
- Preserve exchange-specific batch sizes and rate limits.
- Preserve existing signing, nonce and client-order-ID requirements.
- Retain explicit sequential overrides where supported.
- Use individual orders when native batching is unavailable
  or has not been qualified.
- Never confuse concurrent individual requests or pacing groups
  with native exchange batching.
- Never blindly replay ambiguous or partially accepted batches.
- Reconcile uncertain submissions before any further action.
- Report actual acknowledged child orders through the shared
  ladder progress interface.
- Preserve ladder mathematics, margin modes, verification,
  and partial-execution reporting.
- New batch transports require documented API support and
  focused regression qualification before production use.
