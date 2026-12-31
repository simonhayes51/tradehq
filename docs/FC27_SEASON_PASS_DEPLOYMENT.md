# FC27 Season Pass — deployment

The personal paid product is now a single £3 GBP payment for Elite access
through 31 August 2027 (exclusive end: 2027-09-01 00:00 UTC). There is no
recurring personal checkout and no promotional deadline. Free accounts
remain free. Discord Server Feed products are not changed.

## Stripe and backend configuration

1. In the Stripe account used by the production backend, create an active
   **one-time** GBP £3.00 price on the existing FC27 Season Pass product.
   Use a sandbox equivalent for testing. Do not overwrite or delete the
   original £5 and legacy recurring Price records.
2. Set `FC27_PASS_PRICE_ID=price_...` in the backend deployment environment.
   The public catalogue and checkout verify the Stripe Price's currency,
   amount, activity and one-time type. They fail closed without valid
   configuration. `FC27_PASS_SALES_END_UTC` is no longer read.
3. Keep `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`,
   `STRIPE_MONTHLY_PRICE_ID` and `STRIPE_SEASON_PRICE_ID` in place.
   The two legacy price IDs are only used for existing subscription
   details, not new sales.
4. In Stripe Workbench, verify the existing `/api/webhooks/stripe`
   destination receives `checkout.session.completed` and
   `checkout.session.async_payment_succeeded` as well as the existing
   subscription/invoice events. Do not replace the signing secret.
5. Deploy frontend and backend together. The initial price change had no new migration; the guest checkout follow-up requires migration 105 below.
   Verify the backend's `GET /api/billing/plans` response contains only
   `fc27_pass`, configured true, price_display "£3", amount_minor 300,
   trial_days 0. A false configured flag means the price still needs setup.
6. Test with a new non-Elite account in a sandbox: Checkout displays £3
   once, a signed paid webhook grants Elite, `/api/me` and
   `/api/entitlements` reflect paid access, and the Billing page no longer
   prompts the purchaser to pay. Check the Discord role sync as well.
   Verify the old POST /api/billing/create-checkout-session returns 410.
   Verify a legacy £5 paid webhook still grants access and existing
   subscription management works.

## Existing recurring customers

Archiving a price is not cancellation. Do not delete or automatically
cancel subscriptions as part of the deploy. Review existing personal
subscriptions in Stripe and agree the migration with the owner. A fair
option is to grant current paid members access through the end of FC27,
then cancel their personal legacy subscriptions at period end. Verify
that no one loses access and that future billing stops. Do not touch
guild-scoped Discord Server Feed subscriptions. Existing paid passes
retain their expiry.

If old recurring Checkout Sessions or payment links are still open,
review them separately in Stripe; the new app prevents creating any new
ones, but deployment cannot invalidate previously issued Stripe URLs.

## Rollback

The old code used a separate hardcoded £5 price and sales-end env var.
Do not re-enable that route or old recurring checkout accidentally.
Keep the new one-time price and webhook handling available for any
already initiated £3 payments if frontend changes need rolling back.

## Payment-first guest checkout (follow-up)

The direct purchase URL is `https://app.eafc.live/#/season-pass`. It
opens Stripe immediately, without sending a guest to free signup.
When already authenticated, the route reuses the account-bound checkout
and existing Elite/subscription protections.

- Core migration `105_fc27_guest_purchases.sql` creates the durable claim
  ledger. The deployment boot runner applies it (including a targeted
  recovery pass if an earlier unrelated migration fails). Check the core
  database on the home server: `SELECT to_regclass('public.fc27_guest_purchases');`.
  Do not launch guest checkout if this table is absent. A missing table
  fails checkout before a Stripe Session can be opened.
- Keep the existing `FC27_PASS_PRICE_ID`, Stripe key and signing secret.
  Verify the existing Stripe webhook destination has
  `checkout.session.completed`, `checkout.session.async_payment_succeeded`
  and `checkout.session.async_payment_failed` enabled. Keep existing
  subscription/invoice events as well.
- Deploy backend and frontend together. Stripe Checkout redirects to
  `/#/season-pass/claim`. Only the signature-verified, paid webhook marks
  a purchase paid; the return URL never grants access. The guest claim
  and entitlement extension are committed together, with a row lock;
  repeat claims cannot grant access to another account.
- Normal linking uses the existing Discord identify scope; explicit
  receipt recovery additionally requests email and only uses a verified
  email matched to the Stripe receipt email. The durable ledger stores
  keyed email digests, not raw receipt emails, and a hashed random
  browser credential. Keep the app's session signing secret stable
  across deploys (rotating it breaks receipt-digest recovery; the
  persistent browser credential and manual receipt verification remain
  available).
- A buyer can close Stripe or the browser and reopen the purchase URL,
  or use `https://app.eafc.live/#/season-pass/claim`. If their cookie is
  gone and the Discord email differs from the receipt email, support
  must verify control of the receipt independently before linking the
  purchase manually. Never accept a Stripe Session ID alone as proof of
  ownership. Operators can locate the unclaimed ledger row by verified
  Stripe Checkout Session ID; the payment ID, purchase status and
  claimed account are available without exposing emails.
- Test in a Stripe sandbox before live marketing: new signed-out buyer,
  cancellation/resume, paid webhook before/after Stripe redirect,
  Discord linking and successful Elite access, repeated claim, cleared
  browser cookie plus verified matching email recovery, mismatched
  email rejection, and existing signed-in member checkout. Check live
  webhook delivery and role reconciliation after deployment.
