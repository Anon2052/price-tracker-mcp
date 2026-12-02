# Publishing checklist — Price Tracker Actor

Operator runbook for taking this Actor live. Steps 1–2 are service-side;
3–7 are Apify Console. Nothing here runs until Scott's taps land in
order (PR merge → Render deploy → publish).

## 1. Merge + deploy the service change

- [ ] PR `feat/apify-price-tracker-actor` reviewed and merged (Scott).
- [ ] Generate the internal key: 64 hex chars from a CSPRNG
      (e.g. `python3 -c "import secrets; print(secrets.token_hex(32))"`).
      Handle it only through the secure flow — never in chat, never in
      the repo.
- [ ] Render → price-tracker-mcp → Environment: set
      `IOCONNEX_INTERNAL_KEY` to the generated value.
- [ ] Deploy the merged image; verify `/health` 200 and the startup log
      line `Internal service bypass ENABLED for REST tool paths`.
- [ ] Smoke: `POST /price` with the key header → 200/422 (never 402);
      without the header → normal metering (402 or free-tier serve);
      `/billing/stats` shows plan_type `internal` rows after the call.

## 2. Apify account readiness

- [ ] Enroll TOTP 2FA on the `ioconnex` Apify account (Scott's
      authenticator app; pending since registration — do before
      publish/KYC given the Nov 9–10 credential breach).
- [ ] Rotate/scope any API tokens; the Actor needs no Apify API token
      of its own (platform injects run credentials).

## 3. Create + build the Actor

- [ ] `apify push` from this directory (or Console → Create Actor →
      link the GitHub repo path `apify/price-tracker-actor`).
- [ ] Build succeeds; version 0.1 tagged `latest`.
- [ ] Actor settings → Environment variables: add
      `IOCONNEX_INTERNAL_KEY` as a **secret** variable with the same
      value set on Render. (`IOCONNEX_API_BASE_URL` defaults in
      actor.json; override only for staging.)

## 4. Monetization (pay-per-event)

Console → Actor → Monetization → Pay per event. Create exactly these
events (names must match the code; the Actor fails closed at startup
if any is missing):

| Event name | Title | Price |
| --- | --- | --- |
| `product-checked` | Product price checked | $0.004 |
| `best-price-comparison` | Best-price comparison | $0.025 |
| `affiliate-link` | Affiliate link created | $0.005 |

- [ ] Leave the synthetic dataset-item event **unpriced** ($0): users
      pay only the three events above, never per row on top.
- [ ] Keep default PPE (platform costs included in event price). Do
      **not** enable the PPE+usage toggle — wrapper compute is ~1–3%
      of price and included pricing keeps the Store listing clean.
- [ ] Price changes later: 14-day notice, once per month per Actor —
      price correctly at launch.

## 5. Payout setup (Scott, ~30 min)

- [ ] Complete KYC identity verification (required before first payout).
- [ ] Payout method: PayPal or Wise ($20 minimum; bank/SWIFT minimum
      is $100 and SWIFT fees eat small payouts).
- [ ] Payout cycle: invoice on the 11th, auto-approved 14th, cash
      ~21st–25th. December earnings land late January.

## 6. Test run before publishing

- [ ] Run with the README sample input; verify dataset rows, verdicts,
      and that error rows show `charged_event: null`.
- [ ] Run with a tiny max total charge (e.g. $0.01) and confirm the
      run stops with `charge_limit_reached` skips instead of overspend.
- [ ] Check the run log: no key material, no backend URLs in rows.

## 7. Publish

- [ ] Store listing: categories **E-commerce** (+ Integrations if
      offered); README is this repo's README.md.
- [ ] Publish. The 90-day kill-criteria clock starts at first
      publish: pipeline kill < $20/mo profit at day 90 → stop, no Doc
      Convert build (see apify-port-scope-2026-12-01.md).

## Local development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -q          # unit tests (fake SDK)
.venv/bin/python tests/dry_run_local.py       # entrypoint vs local service
```

Real-SDK local run (once the SDK install is approved): set
`APIFY_LOCAL_STORAGE_DIR`, drop an `INPUT.json`, set
`ACTOR_TEST_PAY_PER_EVENT` for local PPE simulation, and run
`python -m src`.
