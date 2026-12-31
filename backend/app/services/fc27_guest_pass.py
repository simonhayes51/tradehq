"""Durable, single-use claims for paid guest Checkout Sessions.

The browser proves ownership using a random HttpOnly cookie; if lost,
a new Discord OAuth grant can prove ownership of the *verified* receipt
email. The raw cookie and email are not stored or added to Stripe
metadata. Stripe session IDs alone are never claim credentials.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets

COOKIE_NAME = "fc27_guest_claim"
GUEST_KIND = "fc27_guest_pass"
CLAIM_ROUTE = "/season-pass/claim"
COOKIE_MAX_AGE = 60 * 60 * 24 * 365


def claim_digest(token: str | None) -> str | None:
    if not token or len(token) != 43 or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for c in token):
        return None
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def new_claim_token() -> str:
    return secrets.token_urlsafe(32)


def receipt_digest(email: str | None, secret_key: str) -> str | None:
    if not isinstance(email, str) or not email.strip() or len(email) > 320:
        return None
    normalized = email.strip().casefold()
    # Keyed so a DB-only disclosure cannot be used to reverse common emails.
    return hmac.new(secret_key.encode("utf-8"), ("fc27-receipt:" + normalized).encode("utf-8"), hashlib.sha256).hexdigest()


def verified_discord_digest(discord_user: dict, secret_key: str) -> str | None:
    # Discord's email field alone is not proof of ownership.
    if discord_user.get("verified") is not True:
        return None
    return receipt_digest(discord_user.get("email"), secret_key)


async def find_claim(conn, token: str | None, verified_email_digest: str | None = None,
                     user_id: str | None = None, *, lock: bool = False):
    suffix = " FOR UPDATE" if lock else ""
    row = None
    digest = claim_digest(token)
    if digest:
        row = await conn.fetchrow(
            "SELECT * FROM fc27_guest_purchases WHERE claim_digest=$1" + suffix,
            digest,
        )
        if row:
            # A paid purchase in this browser takes priority. A previously
            # claimed or unpaid one should not prevent explicit email recovery.
            if not (verified_email_digest and user_id and
                    (row["paid_at"] is None or row["claimed_user_id"] is not None)):
                return row
    if verified_email_digest and user_id:
        recovered = await conn.fetchrow(
            """SELECT * FROM fc27_guest_purchases WHERE receipt_email_digest=$1
               AND paid_at IS NOT NULL AND (claimed_user_id IS NULL OR claimed_user_id=$2)
               ORDER BY (claimed_user_id IS NULL) DESC, paid_at ASC, purchase_id ASC LIMIT 1""" + suffix,
            verified_email_digest, user_id,
        )
        if recovered:
            return recovered
    return row


def claim_state(row, user_id: str | None = None) -> str:
    if not row:
        return "none"
    if row["claimed_user_id"] is not None:
        return "claimed" if user_id and row["claimed_user_id"] == user_id else "linked"
    if row["paid_at"] is not None:
        return "paid"
    if row.get("failed_at") is not None:
        return "failed"
    return "pending"


async def record_paid(conn, session: dict, secret_key: str, amount: int) -> None:
    """Record payment only from the signature-verified webhook.

    A purchase row is created *before* handing a Checkout URL to the buyer;
    its exact Stripe Session ID is stored before redirect. A session from
    another purchase, a wrong amount or an unpaid session cannot activate it.
    """
    metadata = session.get("metadata") or {}
    purchase_id = metadata.get("purchase_id")
    session_id = session.get("id")
    intent_id = session.get("payment_intent")
    if not (
        isinstance(purchase_id, str) and isinstance(session_id, str)
        and isinstance(intent_id, str) and intent_id
        and metadata.get("kind") == GUEST_KIND and metadata.get("pass_version") == str(amount)
        and session.get("client_reference_id") == purchase_id
        and session.get("mode") == "payment" and session.get("payment_status") == "paid"
        and session.get("currency") == "gbp" and session.get("amount_total") == amount
    ):
        raise ValueError("Invalid paid guest FC27 Checkout")
    email = (session.get("customer_details") or {}).get("email") or session.get("customer_email")
    updated = await conn.execute(
        """UPDATE fc27_guest_purchases
           SET paid_at=COALESCE(paid_at, NOW()), failed_at=NULL,
               stripe_payment_intent_id=COALESCE(stripe_payment_intent_id, $3),
               receipt_email_digest=COALESCE(receipt_email_digest, $4)
           WHERE purchase_id=$1 AND stripe_session_id=$2
             AND (stripe_payment_intent_id IS NULL OR stripe_payment_intent_id=$3)""",
        purchase_id, session_id, intent_id, receipt_digest(email, secret_key),
    )
    if updated != "UPDATE 1":
        raise ValueError("Guest FC27 Checkout does not match a stored purchase")


async def record_failed(conn, session: dict, amount: int) -> None:
    """A final asynchronous payment failure can be retried, but not a pending one."""
    metadata = session.get("metadata") or {}
    purchase_id = metadata.get("purchase_id")
    if not (
        isinstance(purchase_id, str) and isinstance(session.get("id"), str)
        and metadata.get("kind") == GUEST_KIND and metadata.get("pass_version") == str(amount)
        and session.get("client_reference_id") == purchase_id
        and session.get("mode") == "payment" and session.get("payment_status") != "paid"
    ):
        raise ValueError("Invalid failed guest FC27 Checkout")
    await conn.execute(
        """UPDATE fc27_guest_purchases SET failed_at=COALESCE(failed_at, NOW())
           WHERE purchase_id=$1 AND stripe_session_id=$2 AND paid_at IS NULL""",
        purchase_id, session["id"],
    )


async def claim_paid_purchase(conn, user_id: str, token: str | None,
                              verified_email_digest: str | None, pass_end) -> str:
    """Grant access and consume the paid purchase atomically; retries are safe."""
    async with conn.transaction():
        row = await find_claim(conn, token, verified_email_digest, user_id, lock=True)
        state = claim_state(row, user_id)
        if state != "paid":
            return state
        # Row lock serializes claims. GREATEST preserves longer manual grants.
        updated = await conn.execute(
            """UPDATE users SET premium_until=GREATEST(COALESCE(premium_until, $2::timestamptz), $2::timestamptz)
               WHERE id=$1""",
            user_id, pass_end,
        )
        if updated != "UPDATE 1":
            raise ValueError("Cannot claim pass without a stored account")
        updated = await conn.execute(
            """UPDATE fc27_guest_purchases SET claimed_user_id=$2, claimed_at=NOW()
               WHERE purchase_id=$1 AND claimed_user_id IS NULL AND paid_at IS NOT NULL""",
            row["purchase_id"], user_id,
        )
        if updated != "UPDATE 1":
            raise ValueError("Guest FC27 pass claim conflict")
    return "claimed"
