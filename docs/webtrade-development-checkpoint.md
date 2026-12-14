# WebTrade development checkpoint — 310J

## Baseline

Development baseline:
5f5d1544489d3a9bb41914f4b601a8027ceeb993

Production baseline: 11c845d

## Completed functionality

- Standalone WebTrade frontend.
- Futures and spot account and instrument discovery.
- Futures and spot order and ladder workflows.
- Confirmation-based live execution.
- Position management and grouped cancellation.
- MT5 ticket-based management and revalidation.
- Conservative non-MT5 position and cancellation scope checks.
- Operation-specific directional qualification registry.
- Aftermath account, cancellation and verification corrections.
- MEXC directional selection and protection verification corrections.
- Zero-price TP/SL removal for Aftermath and MEXC.
- Installation-local configuration and portable installation.
- Default WebTrade port 9001.

## Verification

- Complete WebTrade regression: 1008 passed.
- Corrected adapter regression: 357 passed, 6 expected failures.
- Portable installer and lifecycle regression: 78 passed.
- Exchange adapter imports: 26 of 26 passed.
- Installer syntax validation: passed.
- Aftermath cancellation signature validation: passed.
- Source preservation: passed.
- Git diff validation: passed.

Portability tests overlap with the WebTrade regression.
These counts must not be treated as unique test totals.

## Known limitations

- Six Aftermath diagnostic cases remain expected failures:
  four complementary-protection verification cases and
  two duplicate same-direction position selection cases.
- Additional non-MT5 hedged management permissions remain disabled.
- Directional qualification registry remains empty.
- WebTrade TP/SL removal is enabled only for Aftermath and MEXC.
- Public HTTP access requires secure transport or network restrictions.
- Production WebTrade service configuration remains pending.
- Offline regression and import checks do not constitute
  live exchange execution qualification.

## Deployment status

Development checkpoint only.
No production deployment or service restart.
