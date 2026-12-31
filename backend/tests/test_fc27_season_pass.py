"""The personal season-pass price and paid entitlement must agree."""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://placeholder/placeholder")
os.environ.setdefault("SECRET_KEY", "test-only-placeholder-not-a-real-key")
os.environ.setdefault("ENV", "test")


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def billing(monkeypatch):
    import main
    monkeypatch.setenv("FC27_PASS_PRICE_ID", "price_test_pass")
    monkeypatch.setattr(main, "FC27_PASS_END", datetime.now(timezone.utc) + timedelta(days=30))
    monkeypatch.setattr(main, "_fc27_price_cache", {"id": None, "at": 0.0, "available": False})
    return main


def test_public_catalogue_contains_only_one_off_pass(billing, monkeypatch):
    monkeypatch.setattr(billing, "_verify_fc27_price", AsyncMock(return_value=True))
    result = run(billing.get_billing_plans())
    assert list(result["plans"]) == ["fc27_pass"]
    assert result["plans"]["fc27_pass"]["price_display"] == "£3"
    assert result["plans"]["fc27_pass"]["interval"] is None
    assert result["trial_days"] == 0


@pytest.mark.parametrize("change", [
    {"unit_amount": 500}, {"currency": "usd"}, {"type": "recurring"},
    {"recurring": {"interval": "month"}}, {"active": False}, {"id": "wrong"},
])
def test_wrong_stripe_price_fails_closed(billing, monkeypatch, change):
    price = {
        "id": "price_test_pass", "unit_amount": 300, "currency": "gbp",
        "type": "one_time", "active": True, "recurring": None,
    }
    price.update(change)
    client = SimpleNamespace(prices=SimpleNamespace(
        retrieve=Mock(return_value=SimpleNamespace(to_dict=lambda: price)),
    ))
    monkeypatch.setattr(billing, "_fc27_stripe_client", lambda: client)
    assert run(billing._verify_fc27_price("price_test_pass")) is False


def test_checkout_uses_one_payment_and_verified_price(billing, monkeypatch):
    monkeypatch.setattr(billing, "resolve_user_tier", AsyncMock(return_value="free"))
    monkeypatch.setattr(billing, "_verify_fc27_price", AsyncMock(return_value=True))
    create = Mock(return_value=SimpleNamespace(url="https://checkout.stripe.com/example", id="cs_test"))
    monkeypatch.setattr(billing, "_fc27_stripe_client", lambda: SimpleNamespace(
        checkout=SimpleNamespace(sessions=SimpleNamespace(create=create)),
    ))
    conn = SimpleNamespace(fetchrow=AsyncMock(return_value=None))
    result = run(billing.fc27_pass_checkout("user-1", conn))
    assert result["sessionId"] == "cs_test"
    params = create.call_args.args[0]
    assert params["mode"] == "payment"
    assert params["line_items"] == [{"price": "price_test_pass", "quantity": 1}]
    assert params["metadata"]["pass_version"] == "300"
    assert params["client_reference_id"] == "user-1"
    assert "subscription_data" not in params


def test_missing_price_never_opens_checkout(billing, monkeypatch):
    monkeypatch.delenv("FC27_PASS_PRICE_ID")
    with pytest.raises(billing.HTTPException) as exc:
        run(billing.fc27_pass_checkout("user-1", None))
    assert exc.value.status_code == 503
    assert not run(billing.fc27_pass_offer())["available"]


def test_existing_elite_is_not_charged_again(billing, monkeypatch):
    monkeypatch.setattr(billing, "resolve_user_tier", AsyncMock(return_value="elite"))
    with pytest.raises(billing.HTTPException) as exc:
        run(billing.fc27_pass_checkout("user-1", None))
    assert exc.value.status_code == 409


def test_existing_subscription_cannot_buy_another_plan(billing, monkeypatch):
    monkeypatch.setattr(billing, "resolve_user_tier", AsyncMock(return_value="free"))
    with pytest.raises(billing.HTTPException) as exc:
        run(billing.fc27_pass_checkout("user-1", SimpleNamespace(fetchrow=AsyncMock(return_value={"id": 1}))))
    assert exc.value.status_code == 409


def test_sale_ends_with_season(billing, monkeypatch):
    monkeypatch.setattr(billing, "FC27_PASS_END", datetime.now(timezone.utc) - timedelta(seconds=1))
    assert run(billing.fc27_pass_offer())["available"] is False
    with pytest.raises(billing.HTTPException) as exc:
        run(billing.fc27_pass_checkout("user-1", None))
    assert exc.value.status_code == 410


def session(amount=300, version="300"):
    metadata = {"user_id": "user-1", "kind": "fc27_season_pass"}
    if version is not None:
        metadata["pass_version"] = version
    return {
        "metadata": metadata, "client_reference_id": "user-1", "mode": "payment",
        "payment_status": "paid", "currency": "gbp", "amount_total": amount,
    }


@pytest.mark.parametrize("amount,version", [(300, "300"), (500, None)])
def test_paid_new_and_legacy_checkouts_grant_access(billing, monkeypatch, amount, version):
    sync = AsyncMock()
    invalidate = Mock()
    monkeypatch.setattr(billing, "enqueue_role_sync", sync)
    monkeypatch.setattr(billing, "invalidate_entitlements_cache", invalidate)
    conn = SimpleNamespace(execute=AsyncMock(return_value="UPDATE 1"))
    run(billing.handle_fc27_pass_checkout_completed(session(amount, version), conn))
    sql, user_id, end = conn.execute.call_args.args
    assert "GREATEST" in sql
    assert (user_id, end) == ("user-1", billing.FC27_PASS_END)
    sync.assert_awaited_once_with(conn, "user-1")
    invalidate.assert_called_once_with("user-1")


@pytest.mark.parametrize("change", [
    {"amount_total": 500}, {"currency": "usd"}, {"payment_status": "unpaid"},
    {"client_reference_id": "different-user"}, {"mode": "subscription"},
])
def test_wrong_or_unpaid_session_does_not_grant_access(billing, change):
    payload = session()
    payload.update(change)
    conn = SimpleNamespace(execute=AsyncMock())
    with pytest.raises(ValueError):
        run(billing.handle_fc27_pass_checkout_completed(payload, conn))
    conn.execute.assert_not_awaited()
