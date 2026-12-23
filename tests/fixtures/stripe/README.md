# Stripe webhook fixtures (T3-05)

Test-only. Built from Stripe's **public** docs on 2026-11-10. No Stripe login, no keys, no calls to api.stripe.com.

**Pinned API version: `2026-10-28.endive`**: "The current version is 2026-10-28.endive" (https://docs.stripe.com/api/versioning, read 2026-11-10). The API reference curl examples also send `Stripe-Version: 2026-10-28.endive`. Both event files set `api_version` to this value. The docs event example itself shows `"api_version": "2019-02-19"`; that value was replaced.

## Files

| File | What it is | Source (read 2026-11-10) |
|---|---|---|
| `source/checkout_session_object.json` | Verbatim example Checkout Session object | https://docs.stripe.com/api/checkout/sessions/object |
| `source/invoice_object.json` | Verbatim example Invoice object | https://docs.stripe.com/api/invoices/object |
| `source/invoice_line_item_object.json` | Verbatim example Invoice Line Item object | https://docs.stripe.com/api/invoice-line-item/object |
| `source/event_object.json` | Verbatim example Event object (a `setup_intent.created` event) | https://docs.stripe.com/api/events/object |
| `checkout.session.completed.json` | Event envelope from `event_object.json` with `data.object` = the docs Checkout Session, overrides below | as above |
| `invoice.paid.json` | Event envelope with `data.object` = the docs Invoice, with one docs line item in `lines.data`, overrides below | as above |
| `stripe_sign.py` | Stdlib signing helper: `sign(payload, secret, t) -> header` | https://docs.stripe.com/webhooks#verify-manually |

Stripe's docs don't print a full `checkout.session.completed` or `invoice.paid` event payload. These two files are **assembled**: the docs envelope plus the docs object. Every key comes from a docs example. No key was added. Only the **values** below were changed so the SPEC-slice3 checks 19–21 can run. Test ids use a `_test_fixture` suffix and are fake.

### Overrides: `checkout.session.completed.json`
- Envelope: `id` → `evt_test_fixture_checkout`, `type` → `checkout.session.completed`, `api_version` → `2026-10-28.endive`.
- Session: `id` → `cs_test_fixture` (SPEC check 19). The docs example is an *open, unpaid, payment-mode* session, so `status` `open`→`complete`, `payment_status` `unpaid`→`paid` and `mode` `payment`→`subscription` were changed (all three are documented enum values).
- `customer` → `cus_test_fixture`, `subscription` → `sub_test_fixture` (both are null in the docs).
- `success_url` → `https://example.com/success?session_id={CHECKOUT_SESSION_ID}`, `url` → `null`.
- `metadata` → `{"capstop_price_id": "price_test_fixture_pro"}`. **This is a Capstop convention, not a Stripe field.** `metadata` is the Stripe-documented free-form map. See gap 1.

### Overrides: `invoice.paid.json`
- Envelope: `id` → `evt_test_fixture_invoice_paid`, `type` → `invoice.paid`, `api_version` pinned.
- Invoice: `id` → `in_test_fixture`, `customer` → `cus_test_fixture`, `status` `draft`→`paid`, `billing_reason` `manual`→`subscription_cycle`, amounts → 1000, `attempted` → true, `attempt_count` → 1, `status_transitions.paid_at`/`finalized_at` and `period_start` → 1794268800 (2026-11-10T00:00:00Z, the spec's injected clock), and `period_end` → 1796860800 (2026-12-10).
- `lines.data` → `[docs line item]` with `pricing.price_details.price` → `price_test_fixture_pro` and `period` → 2026-11-10 to 2026-12-10, `total_count` → 1.

## Webhook signature scheme (https://docs.stripe.com/webhooks, "Verify webhook signatures manually" and "Preventing replay attacks")
- **Header format:** `Stripe-Signature: t=1492774577,v1=5257a8…,v0=6ffbb5…`. It holds a timestamp (`t`) and one or more signatures, each with a scheme prefix. "Currently, the only valid live signature scheme is `v1`." Stripe adds a fake `v0` signature for test events. "To prevent downgrade attacks, ignore all schemes that aren't `v1`." The real header is on a single line.
- **Parse:** split on `,`, then split each element on `=`. `t` is the timestamp and `v1` is the signature (or signatures). Discard other elements.
- **Signed payload:** `"{t}" + "." + raw request body` (the "actual JSON payload").
- **Expected signature:** HMAC with SHA-256, key = the endpoint signing secret (`whsec_…`), message = signed_payload (hex digest, matching the docs' sample header).
- **Compare** against *each* `v1` with a constant-time comparison, then check the timestamp age against your tolerance.
- **Raw body:** "Stripe requires the raw body of the request to perform signature verification… Any manipulation to the raw body… causes the verification to fail."
- **Tolerance:** "Our libraries have a default tolerance of 5 minutes" (= **300 s**). The docs also say: "Don't use a tolerance value of 0", because 0 disables the recency check. Cross-check: stripe-python `Webhook.DEFAULT_TOLERANCE = 300`, `EXPECTED_SCHEME = "v1"` (https://github.com/stripe/stripe-python/blob/master/stripe/_webhook.py, read 2026-11-10).
- **Secret rotation:** you can keep the previous secret active "for up to 24 hours. During this time, your endpoint has multiple active secrets and Stripe generates one signature for each secret", so one header can carry several `v1=` values. The verifier must accept a match on any of them (https://docs.stripe.com/webhooks#roll-endpoint-secrets).
- **Retries re-sign:** "If Stripe retries an event… we generate a new signature and timestamp for the new delivery attempt", so a retry is never rejected as too old.

## Delivery semantics (https://docs.stripe.com/webhooks, "Event delivery behaviours" and "Best practices")
- **Duplicates:** "Webhook endpoints might occasionally receive the same event more than once." Guard by logging the processed event IDs. **Also:** "In some cases, two separate Event objects are generated and sent. To identify these duplicates, use the ID of the object in `data.object` along with the `event.type`." (gap 2)
- **Ordering:** "Stripe doesn't guarantee the delivery of events in the order that they're generated", for example `customer.subscription.created`, `invoice.created`, `invoice.paid`, `charge.created`. "Don't use `created` to determine event order". `invoice.paid` may arrive before `checkout.session.completed`.
- **Retries:** live mode retries "for up to three days with an exponential backoff". A sandbox retries "three times over the course of a few hours". Manual resend works for 15 days in the Dashboard and 30 days with the CLI (`stripe events resend`). A manual resend doesn't cancel automatic retries.
- **Respond fast:** return 2xx "before any complex logic that might cause a timeout".
- **Webhook API version:** events use the account default version unless one is set at endpoint creation (https://docs.stripe.com/api/versioning).

## Signing helper
`stripe_sign.py`: `sign(payload: bytes, secret="whsec_test_fixture", t=<int>, extra_secrets=(), v0=None) -> "t=…,v1=…"`. `whsec_test_fixture` is the fake test secret named in SPEC-slice3 (Billing checks). It is not a real key. `extra_secrets` produces rotation headers, and `v0=` produces the v0-only and mixed-scheme cases for check 20. Sign the **exact bytes** you POST.

## Gaps / notes for T3-15
1. **Price id isn't in the checkout webhook payload.** The docs Checkout Session object has no `line_items` (they need an expanded API call, which is forbidden offline). So Capstop should set `metadata.capstop_price_id` (or a plan key) when it creates the session, and read it back. The fixture assumes this. `invoice.paid` does carry it at `lines.data[].pricing.price_details.price`.
2. **Idempotency on `event_id` alone may miss Stripe's "two separate Event objects" case.** Consider also a unique key on (`event.type`, `data.object.id`). That would be a spec change for Forge CEO and the Backend team to decide.
3. Unverified: the exact subscription-linkage fields on a subscription invoice (`parent.subscription_details`, line item `parent.type` for subscription items). The docs examples show `parent: null` and `invoice_item_details` only, so they were left as in the docs.
4. Field shapes follow the 2026-10-28.endive reference pages as rendered on 2026-11-10. Older API versions differ (for example, the line item `pricing` shape).
