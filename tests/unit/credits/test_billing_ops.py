"""PR #2 wallet, recharge, holds, and the PR #1 regressions folded into this release."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from octop.api.deps import is_jwt_exempt_path
from octop.api.routers.auth_phone import _login_hits, _prune_hits
from octop.api.routers.event_credits import AdjustBody
from octop.infra.credits.billing import (
    grant_credit,
    lookup_pricing,
    manual_adjust,
    upsert_pricing,
    wallet_summary,
)
from octop.infra.credits.cards import CardService, hash_pin, luhn_check_digit
from octop.infra.credits.guards import external_event_http_denied
from octop.infra.credits.holds import (
    place_hold,
    reconcile_reserved,
    release_hold,
    reserved_formula,
    settle_hold,
)
from octop.infra.credits.recharge import RechargeService
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.payments.webhook import apply_webhook
from octop.infra.users.permissions import PERMISSIONS


def _db(tmp_path: Path) -> tuple[SqlitePool, int]:
    pool = SqlitePool(tmp_path / "billing.db")
    run_migrations(pool)
    admin = UserRepo(pool).create(username="admin", password_hash="x", role="admin")
    return pool, admin


def _user(pool: SqlitePool, name: str) -> int:
    return UserRepo(pool).create(username=name, password_hash="x", role="user")


def _enable(pool: SqlitePool, user_id: int) -> None:
    with pool.transaction() as conn:
        conn.execute(
            """
            INSERT INTO user_policies(policy_id, user_id, name, enabled, value, created_at, updated_at)
            VALUES (?, ?, 'credit_billing', 1, '1', 1, 1)
            """,
            (f"pol-{user_id}", user_id),
        )


def _price(pool: SqlitePool, admin: int, ref: str = "demo/m", **kwargs: int) -> None:
    upsert_pricing(
        pool,
        model_ref=ref,
        input_micro=kwargs.get("input_micro", 1_000_000),
        output_micro=kwargs.get("output_micro", 1_000_000),
        cache_read_micro=kwargs.get("cache_read_micro", 5_000),
        cache_write_micro=kwargs.get("cache_write_micro", 5_000),
        effective_from=kwargs.get("effective_from", 1),
        enabled=True,
        actor_id=admin,
    )


def test_schema_reaches_045_and_keeps_grant_rows(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    with pool.transaction() as conn:
        grant_credit(
            conn,
            user_id=admin,
            amount=1000,
            expires_at=2_000_000_000,
            source="voucher",
            kind="redeem",
            now=10,
            dialect="sqlite",
        )
    run_migrations(pool)
    with pool.connect() as conn:
        version = conn.execute("SELECT version FROM _schema_version").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
        bucket = conn.execute("SELECT bucket FROM credit_grants").fetchone()[0]
    assert version == 45
    assert fk == []
    assert bucket == "promo"


def test_hold_stops_when_balance_cannot_cover_another_reservation(tmp_path: Path) -> None:
    pool, _admin = _db(tmp_path)
    user_id = _user(pool, "holder")
    _enable(pool, user_id)
    with pool.transaction() as conn:
        grant_credit(
            conn,
            user_id=user_id,
            amount=1_000_000,
            expires_at=2_000_000_000,
            source="topup",
            kind="topup",
            now=10,
            bucket="paid",
            dialect="sqlite",
        )
    first = place_hold(
        pool,
        user_id=user_id,
        request_id="h1",
        kind="model",
        model_ref="demo/m",
        amount=400_000,
        max_slots=5,
    )
    second = place_hold(
        pool,
        user_id=user_id,
        request_id="h2",
        kind="model",
        model_ref="demo/m",
        amount=400_000,
        max_slots=5,
    )
    assert first and second
    with pytest.raises(MossworkError) as denied:
        place_hold(
            pool,
            user_id=user_id,
            request_id="h3",
            kind="model",
            model_ref="demo/m",
            amount=400_000,
            max_slots=5,
        )
    assert denied.value.code is ErrorCode.CREDIT_HOLD_INSUFFICIENT
    summary = wallet_summary(pool, user_id)
    assert summary["reserved_micro_cny"] == 800_000


def test_recharge_repays_debt_once(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "debtor")
    _enable(pool, user_id)
    with pool.transaction() as conn:
        conn.execute(
            """
            INSERT INTO credit_accounts(user_id, debt_micro_cny, created_at, updated_at)
            VALUES (?, 300000, 1, 1)
            ON CONFLICT(user_id) DO UPDATE SET debt_micro_cny = 300000
            """,
            (user_id,),
        )
        conn.execute(
            """
            INSERT INTO credit_ledger(
              user_id, kind, delta_micro_cny, balance_after_micro_cny, meta_json, created_at
            ) VALUES (?, 'debt', -300000, 0, '{}', 1)
            """,
            (user_id,),
        )
    service = RechargeService(pool)
    created = service.create_offline(
        user_id=user_id,
        principal_micro=100_000_000,
        paid_micro=100_000_000,
        method="bank_transfer",
        payment_ref="BANK-1",
        payer_name="客户",
        proof_file_ids=["file"],
        idempotency_key="off-1",
        actor_id=admin,
    )
    service.confirm_paid(int(created["id"]), actor_id=admin)
    summary = wallet_summary(pool, user_id)
    assert summary["debt_micro_cny"] == 0
    assert summary["available_micro_cny"] == 99_700_000


def test_freeze_blocks_new_holds(tmp_path: Path) -> None:
    pool, _admin = _db(tmp_path)
    user_id = _user(pool, "frozen")
    _enable(pool, user_id)
    with pool.transaction() as conn:
        grant_credit(
            conn,
            user_id=user_id,
            amount=1_000_000,
            expires_at=2_000_000_000,
            source="topup",
            kind="topup",
            now=10,
            bucket="paid",
            dialect="sqlite",
        )
        conn.execute("UPDATE credit_accounts SET status = 'frozen' WHERE user_id = ?", (user_id,))
    summary = wallet_summary(pool, user_id)
    assert summary["account_status"] == "frozen"
    assert summary["available_micro_cny"] == 0
    with pytest.raises(MossworkError) as denied:
        place_hold(
            pool, user_id=user_id, request_id="fz", kind="model", model_ref="m", amount=50_000
        )
    assert denied.value.code is ErrorCode.CREDIT_ACCOUNT_FROZEN


def test_idempotent_recharge_and_duplicate_payment_ref(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "payer")
    service = RechargeService(pool)
    first = service.create_online(
        user_id=user_id, amount_micro=10_000_000, provider="mock", idempotency_key="same"
    )
    second = service.create_online(
        user_id=user_id, amount_micro=10_000_000, provider="mock", idempotency_key="same"
    )
    assert first["order_no"] == second["order_no"]
    with pytest.raises(MossworkError) as conflict:
        service.create_online(
            user_id=user_id, amount_micro=20_000_000, provider="mock", idempotency_key="same"
        )
    assert conflict.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
    service.create_offline(
        user_id=user_id,
        principal_micro=10_000_000,
        paid_micro=10_000_000,
        method="cash",
        payment_ref="REF-1",
        payer_name="甲",
        proof_file_ids=["a"],
        idempotency_key="off-a",
        actor_id=admin,
    )
    with pytest.raises(MossworkError) as duplicate:
        service.create_offline(
            user_id=user_id,
            principal_micro=10_000_000,
            paid_micro=10_000_000,
            method="cash",
            payment_ref="REF-1",
            payer_name="乙",
            proof_file_ids=["b"],
            idempotency_key="off-b",
            actor_id=admin,
        )
    assert duplicate.value.code is ErrorCode.PAYMENT_REF_DUPLICATE


def test_promo_is_spent_before_paid_principal(tmp_path: Path) -> None:
    pool, _admin = _db(tmp_path)
    user_id = _user(pool, "mix")
    _enable(pool, user_id)
    _price(pool, user_id)
    with pool.transaction() as conn:
        grant_credit(
            conn,
            user_id=user_id,
            amount=1_000_000_000,
            expires_at=1_800_000_000,
            source="voucher",
            kind="redeem",
            now=10,
            dialect="sqlite",
        )
        grant_credit(
            conn,
            user_id=user_id,
            amount=500_000_000,
            expires_at=2_000_000_000,
            source="topup",
            kind="topup",
            now=10,
            bucket="paid",
            dialect="sqlite",
        )
    hold = place_hold(
        pool, user_id=user_id, request_id="mix", kind="model", model_ref="demo/m", amount=50_000
    )
    settle_hold(pool, int(hold), {"uncached_input_tokens": 300_000_000, "output_tokens": 0})
    with pool.connect() as conn:
        paid = conn.execute(
            "SELECT remaining_micro_cny FROM credit_grants WHERE user_id = ? AND bucket = 'paid'",
            (user_id,),
        ).fetchone()
    assert int(paid["remaining_micro_cny"]) == 500_000_000


def test_paid_adjust_is_forbidden_and_bad_decimal_is_rejected(tmp_path: Path) -> None:
    pool, _admin = _db(tmp_path)
    user_id = _user(pool, "adj")
    with pytest.raises(MossworkError) as denied:
        manual_adjust(
            pool,
            user_id=user_id,
            delta_micro=100,
            valid_days=10,
            reason="nope",
            actor="a",
            bucket="paid",
        )
    assert denied.value.code is ErrorCode.ADJUST_BUCKET_FORBIDDEN
    with pytest.raises(ValidationError):
        AdjustBody(user_id=user_id, delta_cny="abc", reason="bad amount")


def test_pricing_keeps_micro_cache_price_and_locks_used_versions(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    upsert_pricing(
        pool,
        model_ref="demo/old",
        input_micro=1,
        output_micro=1,
        cache_read_micro=1,
        cache_write_micro=1,
        effective_from=1,
        enabled=True,
        actor_id=admin,
    )
    upsert_pricing(
        pool,
        model_ref="demo/old",
        input_micro=2_000_000,
        output_micro=2_000_000,
        cache_read_micro=5_000,
        cache_write_micro=5_000,
        effective_from=50,
        enabled=True,
        actor_id=admin,
    )
    with pool.connect() as conn:
        current = lookup_pricing(conn, "demo/old", 100)
    assert current is not None
    assert current.cache_read_micro_cny_per_1m == 5_000
    user_id = _user(pool, "priced")
    _enable(pool, user_id)
    with pool.transaction() as conn:
        grant_credit(
            conn,
            user_id=user_id,
            amount=10_000_000,
            expires_at=2_000_000_000,
            source="topup",
            kind="topup",
            now=10,
            bucket="paid",
            dialect="sqlite",
        )
    hold = place_hold(
        pool,
        user_id=user_id,
        request_id="px",
        kind="model",
        model_ref="demo/old",
        amount=50_000,
        pricing_id=current.id,
    )
    settle_hold(pool, int(hold), {"uncached_input_tokens": 1, "output_tokens": 0})
    with pytest.raises(MossworkError) as locked:
        upsert_pricing(
            pool,
            model_ref="demo/old",
            input_micro=9,
            output_micro=9,
            cache_read_micro=9,
            cache_write_micro=9,
            effective_from=50,
            enabled=True,
            actor_id=admin,
        )
    assert locked.value.code is ErrorCode.PRICING_VERSION_LOCKED
    with pytest.raises(MossworkError) as cheap:
        upsert_pricing(
            pool,
            model_ref="demo/old",
            input_micro=1,
            output_micro=1,
            cache_read_micro=0,
            cache_write_micro=0,
            effective_from=80,
            enabled=True,
            actor_id=admin,
            cost_input_micro=100,
            cost_output_micro=100,
            cost_cache_read_micro=0,
            cost_cache_write_micro=0,
        )
    assert cheap.value.code is ErrorCode.PRICING_BELOW_COST


def test_legacy_failure_hold_does_not_reserve_balance(tmp_path: Path) -> None:
    pool, _admin = _db(tmp_path)
    user_id = _user(pool, "legacy")
    from octop.infra.credits.holds import record_legacy_failure

    with pool.transaction() as conn:
        conn.execute(
            "INSERT INTO agents(agent_id, user_id, name, enabled, created_at, updated_at) "
            "VALUES ('ag-legacy', ?, 'n', 1, 1, 1)",
            (user_id,),
        )
        conn.execute(
            "INSERT INTO usage_log(ts, agent_id, user_id) VALUES (1, 'ag-legacy', ?)",
            (user_id,),
        )
        usage_id = int(conn.execute("SELECT id FROM usage_log").fetchone()[0])
    hold_id = record_legacy_failure(
        pool,
        usage_log_id=usage_id,
        user_id=user_id,
        model_ref="missing",
        usage={"output_tokens": 1},
        error="missing",
    )
    with pool.connect() as conn:
        row = conn.execute(
            "SELECT amount_micro_cny, kind, status FROM credit_holds WHERE id = ?", (hold_id,)
        ).fetchone()
        assert reserved_formula(conn, user_id) == 0
    assert int(row["amount_micro_cny"]) == 0
    assert row["kind"] == "legacy_usage"
    assert row["status"] == "settlement_failed"


def test_reserved_cache_counts_failed_holds_but_slots_do_not(tmp_path: Path) -> None:
    pool, _admin = _db(tmp_path)
    user_id = _user(pool, "slots")
    _enable(pool, user_id)
    with pool.transaction() as conn:
        grant_credit(
            conn,
            user_id=user_id,
            amount=5_000_000,
            expires_at=2_000_000_000,
            source="topup",
            kind="topup",
            now=10,
            bucket="paid",
            dialect="sqlite",
        )
    held = place_hold(
        pool,
        user_id=user_id,
        request_id="a",
        kind="model",
        model_ref="m",
        amount=100_000,
        max_slots=5,
    )
    failed = place_hold(
        pool,
        user_id=user_id,
        request_id="b",
        kind="model",
        model_ref="m",
        amount=200_000,
        max_slots=5,
    )
    from octop.infra.credits.holds import mark_settlement_failed

    mark_settlement_failed(pool, int(failed), usage={"output_tokens": 1}, error="boom")
    report = reconcile_reserved(pool, user_id)
    assert report["expected"] == 300_000
    assert report["slots"] == 1
    release_hold(pool, int(held))


def test_card_window_pin_and_single_redeem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOSSWORK_CREDIT_APPROVAL_THRESHOLD_MICRO", "999999999999")
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "cardholder")
    _enable(pool, user_id)
    pepper = b"pepper"
    cards = CardService(pool, pepper=pepper)
    with pytest.raises(MossworkError):
        cards.create_batch(
            face_value_micro=1_000_000,
            sale_price_micro=1_000_000,
            quantity=1,
            brand_code="1234",
            sales_channel="direct",
            actor_id=admin,
            redeem_window_days=700,
        )
    created = cards.create_batch(
        face_value_micro=1_000_000,
        sale_price_micro=900_000,
        quantity=1,
        brand_code="1234",
        sales_channel="direct",
        actor_id=admin,
        redeem_window_days=1095,
    )
    with pool.connect() as conn:
        card = conn.execute(
            "SELECT card_no FROM prepaid_cards WHERE batch_id = ?", (created["id"],)
        ).fetchone()
    number = str(card["card_no"])
    assert luhn_check_digit(number[:-1]) == number[-1]
    pin = "ABCDEFGHJKLMNPQR"
    with pool.transaction() as conn:
        conn.execute(
            "UPDATE prepaid_cards SET status = 'active', pin_hash = ? WHERE card_no = ?",
            (hash_pin(number, pin, pepper), number),
        )
        conn.execute(
            "UPDATE prepaid_card_batches SET payment_status = 'paid' WHERE id = ?",
            (created["id"],),
        )
    with pytest.raises(MossworkError) as bad:
        cards.redeem(user_id=user_id, card_no=number, pin="ZZZZZZZZZZZZZZZZ", client_ip="1.1.1.1")
    assert bad.value.code is ErrorCode.CARD_REDEEM_FAILED
    ok = cards.redeem(user_id=user_id, card_no=number, pin=pin, client_ip="1.1.1.1")
    again = cards.redeem(user_id=user_id, card_no=number, pin=pin, client_ip="1.1.1.1")
    assert ok["order_no"] == again["order_no"]
    assert again["replayed"] is True
    with pool.connect() as conn:
        stored = conn.execute(
            "SELECT pin_hash FROM prepaid_cards WHERE card_no = ?", (number,)
        ).fetchone()[0]
    assert stored.startswith("v1:")
    assert pin not in stored


def test_webhook_credits_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOSSWORK_PAYMENT_MOCK_SECRET", "test-secret")
    pool, _admin = _db(tmp_path)
    user_id = _user(pool, "online")
    _enable(pool, user_id)
    service = RechargeService(pool)
    order = service.create_online(
        user_id=user_id, amount_micro=10_000_000, provider="mock", idempotency_key="on-1"
    )
    body = json.dumps(
        {
            "event_id": "evt-1",
            "order_no": order["order_no"],
            "amount_micro_cny": 10_000_000,
            "currency": "CNY",
            "paid": True,
        }
    ).encode()
    signature = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
    headers = {"X-Mock-Signature": signature}
    first = apply_webhook(pool, "mock", headers, body)
    second = apply_webhook(pool, "mock", headers, body)
    assert first["result"] == "processed"
    assert second["result"] == "duplicate"
    summary = wallet_summary(pool, user_id)
    assert summary["available_micro_cny"] == 10_000_000
    with pytest.raises(MossworkError) as mismatch:
        bad = json.dumps(
            {
                "event_id": "evt-2",
                "order_no": order["order_no"],
                "amount_micro_cny": 1,
                "currency": "CNY",
                "paid": True,
            }
        ).encode()
        sig = hmac.new(b"test-secret", bad, hashlib.sha256).hexdigest()
        apply_webhook(pool, "mock", {"X-Mock-Signature": sig}, bad)
    assert mismatch.value.code is ErrorCode.PAYMENT_AMOUNT_MISMATCH


def test_event_user_can_open_wallet_routes_and_not_admin() -> None:
    role = "external_event_user"
    assert not external_event_http_denied(role, "/api/credits/recharge-orders", "POST")
    assert not external_event_http_denied(role, "/api/credits/cards/redeem", "POST")
    assert not external_event_http_denied(role, "/api/credits/statements", "GET")
    assert not external_event_http_denied(role, "/api/credits/invoices", "POST")
    assert not external_event_http_denied(role, "/api/agents/agt/chat", "POST")
    assert external_event_http_denied(role, "/api/admin/recharge-orders", "POST")
    assert external_event_http_denied(role, "/api/admin/cards", "GET")
    assert external_event_http_denied(role, "/api/admin/refunds/1/approve", "POST")
    assert is_jwt_exempt_path("/api/payments/webhooks/mock")
    for key in (
        "billing.view",
        "billing.operate",
        "billing.finance",
        "billing.approve",
        "billing.pricing",
        "billing.cards",
    ):
        assert key in PERMISSIONS


def test_login_hit_map_drops_expired_keys() -> None:
    _login_hits.clear()
    _login_hits["old"] = [1.0]
    _login_hits["new"] = [1000.0]
    _prune_hits(_login_hits, 1000.0, 10)
    assert "old" not in _login_hits
    assert "new" in _login_hits
    _login_hits.clear()
