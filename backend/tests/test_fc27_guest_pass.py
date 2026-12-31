"""Guest-payment claims: dependency-free unit coverage of the safety boundary."""
import unittest
from datetime import datetime, timezone

from app.services import fc27_guest_pass as guest

SECRET = "test-key-not-for-production"
END = datetime(2027, 9, 1, tzinfo=timezone.utc)


class FakeTransaction:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        self.db.in_transaction = True
        self.before = dict(self.db.row) if self.db.row else None
        self.before_users = dict(self.db.users)

    async def __aexit__(self, exc_type, exc, tb):
        if exc:
            self.db.row = self.before
            self.db.users = self.before_users
        self.db.in_transaction = False
        return False


class FakeDB:
    """Simulates one stored purchase, with exact query matching and rollback."""
    def __init__(self, token, *, paid=False, claimed=None, email=None):
        self.row = {
            "purchase_id": "purchase-1",
            "claim_digest": guest.claim_digest(token),
            "price_id": "price_test",
            "stripe_session_id": "cs_test",
            "stripe_payment_intent_id": None,
            "receipt_email_digest": guest.receipt_digest(email, SECRET),
            "paid_at": END if paid else None,
            "failed_at": None,
            "claimed_at": END if claimed else None,
            "claimed_user_id": claimed,
        }
        self.users = {"owner": None, "other": None}
        self.queries = []
        self.in_transaction = False
        self.fail_claim_update = False

    def transaction(self):
        return FakeTransaction(self)

    async def fetchrow(self, sql, *args):
        self.queries.append((sql, args))
        if "FOR UPDATE" in sql:
            assert self.in_transaction
        if "WHERE claim_digest=$1" in sql and args[0] == self.row["claim_digest"]:
            return dict(self.row)
        if "WHERE receipt_email_digest=$1" in sql:
            if (self.row["paid_at"] and self.row["receipt_email_digest"] == args[0]
                    and self.row["claimed_user_id"] in (None, args[1])):
                return dict(self.row)
        return None

    async def execute(self, sql, *args):
        self.queries.append((sql, args))
        if "SET paid_at=COALESCE" in sql:
            purchase_id, session_id, intent_id, email_hash = args
            if (purchase_id, session_id) != (self.row["purchase_id"], self.row["stripe_session_id"]):
                return "UPDATE 0"
            if self.row["stripe_payment_intent_id"] not in (None, intent_id):
                return "UPDATE 0"
            self.row["paid_at"] = self.row["paid_at"] or END
            self.row["failed_at"] = None
            self.row["receipt_email_digest"] = self.row["receipt_email_digest"] or email_hash
            self.row["stripe_payment_intent_id"] = intent_id
            return "UPDATE 1"
        if "SET failed_at=COALESCE" in sql:
            if not self.row["paid_at"] and args == (self.row["purchase_id"], self.row["stripe_session_id"]):
                self.row["failed_at"] = END
            return "UPDATE 1"
        if "UPDATE users SET premium_until" in sql:
            assert self.in_transaction
            if args[0] not in self.users:
                return "UPDATE 0"
            old = self.users[args[0]]
            self.users[args[0]] = max(old, args[1]) if old else args[1]
            return "UPDATE 1"
        if "SET claimed_user_id" in sql:
            assert self.in_transaction
            if self.fail_claim_update or self.row["claimed_user_id"] or not self.row["paid_at"]:
                return "UPDATE 0"
            self.row["claimed_user_id"] = args[1]
            self.row["claimed_at"] = END
            return "UPDATE 1"
        raise AssertionError(sql)


def session(**changes):
    value = {
        "id": "cs_test",
        "payment_intent": "pi_test",
        "metadata": {"kind": guest.GUEST_KIND, "purchase_id": "purchase-1", "pass_version": "300"},
        "client_reference_id": "purchase-1",
        "mode": "payment",
        "payment_status": "paid",
        "currency": "gbp",
        "amount_total": 300,
        "customer_details": {"email": "Buyer@example.test"},
    }
    value.update(changes)
    return value


class TestGuestPass(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.token = guest.new_claim_token()
        self.db = FakeDB(self.token)

    async def test_browser_receives_no_access_before_paid_webhook(self):
        self.assertEqual(await guest.claim_paid_purchase(self.db, "owner", self.token, None, END), "pending")
        self.assertIsNone(self.db.users["owner"])
        self.assertIsNone(self.db.row["claimed_user_id"])

    async def test_correct_paid_webhook_then_single_claim(self):
        await guest.record_paid(self.db, session(), SECRET, 300)
        self.assertEqual(self.db.row["receipt_email_digest"], guest.receipt_digest("buyer@example.test", SECRET))
        self.assertEqual(await guest.claim_paid_purchase(self.db, "owner", self.token, None, END), "claimed")
        self.assertEqual(self.db.users["owner"], END)
        self.assertEqual(self.db.row["claimed_user_id"], "owner")
        self.assertTrue(any("FOR UPDATE" in sql for sql, _ in self.db.queries))
        # Webhook resend and browser retry do not consume it twice.
        await guest.record_paid(self.db, session(), SECRET, 300)
        self.assertEqual(await guest.claim_paid_purchase(self.db, "owner", self.token, None, END), "claimed")
        self.assertEqual(await guest.claim_paid_purchase(self.db, "other", self.token, None, END), "linked")
        self.assertIsNone(self.db.users["other"])

    async def test_invalid_payment_payload_is_rejected(self):
        for change in [
            {"amount_total": 500}, {"currency": "usd"}, {"payment_status": "unpaid"},
            {"client_reference_id": "different"}, {"mode": "subscription"},
            {"id": "cs_other"}, {"payment_intent": None},
            {"metadata": {"kind": "fc27_season_pass"}},
        ]:
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    await guest.record_paid(self.db, session(**change), SECRET, 300)
                self.assertIsNone(self.db.row["paid_at"])

    async def test_lost_cookie_recovery_requires_a_verified_matching_email(self):
        await guest.record_paid(self.db, session(), SECRET, 300)
        wrong = guest.verified_discord_digest({"email": "other@example.test", "verified": True}, SECRET)
        unverified = guest.verified_discord_digest({"email": "buyer@example.test", "verified": False}, SECRET)
        self.assertIsNone(unverified)
        for digest in (wrong, unverified):
            self.assertEqual(await guest.claim_paid_purchase(self.db, "other", None, digest, END), "none")
        self.assertEqual(await guest.claim_paid_purchase(self.db, "other", "cs_test", None, END), "none")
        matching = guest.verified_discord_digest({"email": "Buyer@example.test", "verified": True}, SECRET)
        self.assertEqual(await guest.claim_paid_purchase(self.db, "owner", None, matching, END), "claimed")
        self.assertEqual(self.db.users["owner"], END)
        self.assertEqual(await guest.claim_paid_purchase(self.db, "other", None, matching, END), "none")

    async def test_failed_claim_rolls_back_grant_and_can_retry(self):
        await guest.record_paid(self.db, session(), SECRET, 300)
        self.db.fail_claim_update = True
        with self.assertRaises(ValueError):
            await guest.claim_paid_purchase(self.db, "owner", self.token, None, END)
        self.assertIsNone(self.db.users["owner"])
        self.assertIsNone(self.db.row["claimed_user_id"])
        self.db.fail_claim_update = False
        self.assertEqual(await guest.claim_paid_purchase(self.db, "owner", self.token, None, END), "claimed")

    async def test_missing_account_does_not_consume_the_purchase(self):
        await guest.record_paid(self.db, session(), SECRET, 300)
        with self.assertRaises(ValueError):
            await guest.claim_paid_purchase(self.db, "missing-user", self.token, None, END)
        self.assertIsNone(self.db.row["claimed_user_id"])

    async def test_final_async_failure_does_not_grant_access_or_overwrite_paid(self):
        await guest.record_failed(self.db, session(payment_status="unpaid"), 300)
        self.assertEqual(guest.claim_state(self.db.row), "failed")
        await guest.record_paid(self.db, session(), SECRET, 300)
        await guest.record_failed(self.db, session(payment_status="unpaid"), 300)
        self.assertEqual(guest.claim_state(self.db.row), "paid")

    def test_claim_secrets_are_not_receipt_ids(self):
        self.assertEqual(len(self.token), 43)
        self.assertEqual(len(guest.claim_digest(self.token)), 64)
        self.assertNotEqual(self.token, guest.claim_digest(self.token))
        self.assertIsNone(guest.claim_digest("cs_test"))
        self.assertNotEqual(guest.receipt_digest("buyer@example.test", SECRET), guest.receipt_digest("buyer@example.test", "other-key"))


if __name__ == "__main__":
    unittest.main()
