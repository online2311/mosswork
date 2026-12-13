"""PR #2 wallet, recharge, holds, and the PR #1 regressions folded into this release."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import threading
from pathlib import Path

import pytest
from pydantic import ValidationError

from octop.api.deps import is_jwt_exempt_path
from octop.api.routers.auth_phone import _login_hits, _prune_hits
from octop.api.routers.event_credits import AdjustBody
from octop.infra.credits.billing import (
    for_update,
    grant_credit,
    lookup_pricing,
    manual_adjust,
    upsert_pricing,
    wallet_summary,
)
from octop.infra.credits.cards import CardService, load_card_pepper, luhn_check_digit
from octop.infra.credits.guards import begin_billed_stream, external_event_http_denied
from octop.infra.credits.holds import (
    begin_plugin_hold,
    mark_settlement_failed,
    place_hold,
    reconcile_reserved,
    release_hold,
    reserved_formula,
    settle_hold,
    settle_turn,
)
from octop.infra.credits.recharge import RechargeService, shanghai_day_start
from octop.infra.credits.reconcile import reconciliation_overview
from octop.infra.credits.schedule import (
    CARD_EXPIRY_JOB_ID,
    CREDIT_EXPIRY_JOB_ID,
    HOLD_EXPIRY_JOB_ID,
    PAYMENT_SWEEP_JOB_ID,
    RECONCILE_JOB_ID,
    SETTLEMENT_RETRY_JOB_ID,
    install_credit_expiry_job,
)
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool, qmark_to_pyformat
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.payments.webhook import apply_webhook, sweep_pending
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
    exported = cards.export_batch(int(created["id"]), actor_id=admin)
    assert exported["pins"]
    pin = exported["pins"][0]["pin"]
    again_export = cards.export_batch(int(created["id"]), actor_id=admin, approver_id=user_id)
    assert again_export["pins"] == []
    cards.stock_out(
        int(created["id"]),
        card_no_from=number,
        card_no_to=number,
        receiver="desk",
        amount_received_micro=900_000,
        actor_id=admin,
        approver_id=user_id,
    )
    with pytest.raises(MossworkError) as bad:
        cards.redeem(user_id=user_id, card_no=number, pin="ZZZZZZZZZZZZZZZZ", client_ip="1.1.1.1")
    assert bad.value.code is ErrorCode.CARD_REDEEM_FAILED
    with pool.connect() as conn:
        fails = conn.execute(
            "SELECT pin_fail_count FROM prepaid_cards WHERE card_no = ?", (number,)
        ).fetchone()
    assert int(fails["pin_fail_count"]) == 1
    ok = cards.redeem(user_id=user_id, card_no=number, pin=pin, client_ip="1.1.1.1")
    again = cards.redeem(user_id=user_id, card_no=number, pin=pin, client_ip="1.1.1.1")
    assert ok["order_no"] == again["order_no"]
    assert again["replayed"] is True
    stranger = _user(pool, "stranger")
    with pytest.raises(MossworkError) as leaked:
        cards.redeem(user_id=stranger, card_no=number, pin=pin, client_ip="9.9.9.9")
    assert leaked.value.code is ErrorCode.CARD_REDEEM_FAILED
    assert ok["order_no"] not in str(leaked.value.details)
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
    with pool.connect() as conn:
        stored = conn.execute(
            "SELECT result FROM payment_webhook_events WHERE event_id = 'evt-2'"
        ).fetchone()
    assert stored is not None and stored["result"] == "mismatch"
    monkeypatch.delenv("MOSSWORK_PAYMENT_MOCK_SECRET", raising=False)
    monkeypatch.delenv("MOSSWORK_PAYMENT_MOCK", raising=False)
    with pytest.raises(MossworkError) as unsigned:
        apply_webhook(pool, "mock", {}, b"{}")
    assert unsigned.value.status in {401, 403}


def test_event_user_can_open_wallet_routes_and_not_admin() -> None:
    role = "external_event_user"
    assert not external_event_http_denied(role, "/api/credits/recharge-orders", "POST")
    assert not external_event_http_denied(role, "/api/credits/cards/redeem", "POST")
    assert not external_event_http_denied(role, "/api/credits/statements", "GET")
    assert not external_event_http_denied(role, "/api/credits/invoices", "POST")
    assert not external_event_http_denied(role, "/api/agents/agt/chat", "POST")
    assert not external_event_http_denied(role, "/api/auth/login", "POST")
    assert not external_event_http_denied(role, "/api/auth/phone/send-code", "POST")
    for path in (
        "/api/auth/me",
        "/api/auth/logout",
        "/api/auth/refresh",
        "/api/auth/change-password",
        "/api/uploads",
        "/api/preferences",
        "/api/slash",
        "/api/executions",
        "/api/company-runtime/tasks",
        "/api/credits/summary",
    ):
        assert not external_event_http_denied(role, path, "GET")
    for path in ("/api/identity/members", "/api/admin/pricing", "/api/cron"):
        assert external_event_http_denied(role, path, "POST")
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


class _Cron:
    def __init__(self) -> None:
        self.jobs: list[str] = []

    def schedule_system_job(self, job_id: str, *, trigger: str, func: object) -> None:
        del trigger, func
        self.jobs.append(job_id)


def test_billing_jobs_are_scheduled() -> None:
    cron = _Cron()
    install_credit_expiry_job(cron, server=object())
    assert {
        CREDIT_EXPIRY_JOB_ID,
        HOLD_EXPIRY_JOB_ID,
        SETTLEMENT_RETRY_JOB_ID,
        CARD_EXPIRY_JOB_ID,
        PAYMENT_SWEEP_JOB_ID,
        RECONCILE_JOB_ID,
    } <= set(cron.jobs)


def test_hold_quote_uses_estimated_tokens(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "quoted")
    _enable(pool, user_id)
    _price(pool, admin)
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
    hold_id = begin_billed_stream(
        pool, user_id, "demo/m", prompt_tokens=200_000, max_output_tokens=200_000
    )
    assert hold_id
    with pool.connect() as conn:
        amount = conn.execute(
            "SELECT amount_micro_cny FROM credit_holds WHERE id = ?", (hold_id,)
        ).fetchone()
    assert int(amount["amount_micro_cny"]) > 50_000


def test_retry_settles_persisted_model_usage(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "retry")
    _enable(pool, user_id)
    _price(pool, admin)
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
    hold_id = place_hold(
        pool,
        user_id=user_id,
        request_id="retry-1",
        kind="model",
        model_ref="demo/m",
        amount=50_000,
        max_slots=5,
    )
    assert hold_id
    mark_settlement_failed(
        pool,
        int(hold_id),
        usage={"uncached_input_tokens": 0, "output_tokens": 1_000_000},
        error="upstream",
    )
    charged = settle_hold(pool, int(hold_id))
    assert charged > 0


def test_keyless_turn_does_not_charge_a_settled_hold_again(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "once")
    _enable(pool, user_id)
    _price(pool, admin)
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
        conn.execute(
            "INSERT INTO agents(agent_id, user_id, name, enabled, created_at, updated_at) "
            "VALUES ('agt', ?, 'a', 1, 1, 1)",
            (user_id,),
        )
        conn.execute(
            "INSERT INTO usage_log(ts, agent_id, user_id) VALUES (1, 'agt', ?)",
            (user_id,),
        )
        usage_id = int(conn.execute("SELECT id FROM usage_log").fetchone()[0])
    hold_id = place_hold(
        pool,
        user_id=user_id,
        request_id="once-1",
        kind="model",
        model_ref="demo/m",
        amount=50_000,
        max_slots=5,
    )
    assert hold_id
    settle_hold(pool, int(hold_id), {"output_tokens": 1000})
    before = wallet_summary(pool, user_id)["available_micro_cny"]
    settle_turn(
        pool,
        usage_log_id=int(usage_id),
        user_id=user_id,
        model_ref="demo/m",
        usage={"output_tokens": 1000, "uncached_input_tokens": 0},
        turn_key=None,
    )
    assert wallet_summary(pool, user_id)["available_micro_cny"] == before


def test_reconciliation_reports_three_scopes(tmp_path: Path) -> None:
    pool, _admin = _db(tmp_path)
    report = reconciliation_overview(pool, campaign_id=None, start=None, end=None)
    assert set(report["buckets"]) == {"paid", "bonus", "promo", "comp"}
    assert "debt_side_delta_micro_cny" in report
    assert "debt_side_error_micro_cny" in report
    assert report["global_conservation_error_micro_cny"] == report["conservation_error_micro_cny"]


def test_refund_waits_for_approval_and_debits_only_that_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MOSSWORK_CREDIT_APPROVAL_THRESHOLD_MICRO", "999999999999")
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "refundee")
    service = RechargeService(pool)
    first = service.create_offline(
        user_id=user_id,
        principal_micro=10_000_000,
        paid_micro=10_000_000,
        method="cash",
        payment_ref="R-1",
        payer_name="甲",
        proof_file_ids=["a"],
        idempotency_key="rf-1",
        actor_id=admin,
    )
    second = service.create_offline(
        user_id=user_id,
        principal_micro=2_000_000,
        paid_micro=2_000_000,
        method="cash",
        payment_ref="R-2",
        payer_name="甲",
        proof_file_ids=["b"],
        idempotency_key="rf-2",
        actor_id=admin,
    )
    service.confirm_paid(int(first["id"]), actor_id=admin, payment_ref="R-1")
    service.confirm_paid(int(second["id"]), actor_id=admin, payment_ref="R-2")
    requested = service.request_refund(
        int(first["id"]),
        amount_micro=5_000_000,
        reason="customer asked",
        actor_id=admin,
        idempotency_key="rf-ask",
        payout_method="offline",
        identity_verified=True,
        payee_name="甲",
    )
    assert requested["status"] == "requested"
    approver = _user(pool, "approver")
    with pytest.raises(MossworkError) as same_actor:
        service.approve_refund(int(requested["id"]), actor_id=admin)
    assert same_actor.value.status == 403
    service.approve_refund(int(requested["id"]), actor_id=approver)
    with pool.connect() as conn:
        other = conn.execute(
            """
            SELECT remaining_micro_cny FROM credit_grants
            WHERE recharge_order_id = ? AND bucket = 'paid'
            """,
            (int(second["id"]),),
        ).fetchone()
        own = conn.execute(
            "SELECT * FROM recharge_orders WHERE id = ?",
            (int(first["id"]),),
        ).fetchone()
        assert service.refundable(conn, own) == 5_000_000
    assert int(other["remaining_micro_cny"]) == 2_000_000
    again = service.request_refund(
        int(first["id"]),
        amount_micro=5_000_000,
        reason="second part",
        actor_id=admin,
        idempotency_key="rf-ask-2",
        payout_method="offline",
        identity_verified=True,
        payee_name="甲",
    )
    service.approve_refund(int(again["id"]), actor_id=approver)
    with pool.connect() as conn:
        left = conn.execute(
            """
            SELECT remaining_micro_cny FROM credit_grants
            WHERE recharge_order_id = ? AND bucket = 'paid'
            """,
            (int(first["id"]),),
        ).fetchone()
    assert int(left["remaining_micro_cny"]) == 0


def test_same_actor_approval_is_persisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOSSWORK_CREDIT_APPROVAL_THRESHOLD_MICRO", "1")
    pool, admin = _db(tmp_path)
    service = RechargeService(pool)
    order = service.create_offline(
        user_id=admin,
        principal_micro=1_000_000,
        paid_micro=1_000_000,
        method="cash",
        payment_ref="APR-1",
        payer_name="甲",
        proof_file_ids=["a"],
        idempotency_key="apr-1",
        actor_id=admin,
    )
    with pytest.raises(MossworkError) as waiting:
        service.confirm_paid(int(order["id"]), actor_id=admin, payment_ref="APR-1")
    assert waiting.value.code is ErrorCode.APPROVAL_REQUIRED
    assert waiting.value.status == 202
    with pool.connect() as conn:
        row = conn.execute(
            "SELECT id FROM audit_log WHERE action = 'credits.approval.pending'"
        ).fetchone()
    assert row is not None


def test_card_pin_failures_freeze_and_loss_keeps_balance(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "freeze-card")
    _enable(pool, user_id)
    cards = CardService(pool, pepper=b"pepper")
    created = cards.create_batch(
        face_value_micro=1_000_000,
        sale_price_micro=1_000_000,
        quantity=2,
        brand_code="1234",
        sales_channel="gift",
        actor_id=admin,
    )
    exported = cards.export_batch(int(created["id"]), actor_id=admin)
    numbers = [item["card_no"] for item in exported["pins"]]
    cards.stock_out(
        int(created["id"]),
        card_no_from=min(numbers),
        card_no_to=max(numbers),
        receiver="desk",
        amount_received_micro=0,
        actor_id=admin,
        approver_id=None,
    )
    for index in range(5):
        with pytest.raises(MossworkError):
            cards.redeem(
                user_id=user_id,
                card_no=numbers[0],
                pin="WRONGWRONGWRONGW",
                client_ip=f"10.0.0.{index}",
            )
    with pool.connect() as conn:
        status = conn.execute(
            "SELECT status FROM prepaid_cards WHERE card_no = ?", (numbers[0],)
        ).fetchone()
    assert status["status"] == "frozen"
    owner = _user(pool, "card-owner")
    _enable(pool, owner)
    cards.redeem(
        user_id=owner,
        card_no=numbers[1],
        pin=exported["pins"][1]["pin"],
        client_ip="10.1.1.1",
    )
    before = wallet_summary(pool, owner)["total_remaining_micro_cny"]
    lost = cards.report_loss(numbers[1], actor_id=admin)
    assert lost["wallet_frozen"] is True
    after = wallet_summary(pool, owner)
    assert after["total_remaining_micro_cny"] == before
    assert after["account_status"] == "frozen"
    returned = cards.register_return(
        card_no=numbers[0],
        actor_id=admin,
        identity_verified=True,
        payee_name="甲",
        payout_method="cash",
    )
    assert returned["invoice_reversal"] is True
    assert returned["status"] == "voided"


def test_card_pepper_is_stable(tmp_path: Path) -> None:
    from octop.infra.db.repos.secrets import SecretRepo

    pool, _admin = _db(tmp_path)
    repo = SecretRepo(pool)
    assert load_card_pepper(repo) == load_card_pepper(repo)


def test_missing_usage_is_not_settled_as_zero(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "missing-usage")
    _enable(pool, user_id)
    _price(pool, admin)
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
    hold_id = place_hold(
        pool,
        user_id=user_id,
        request_id="missing-1",
        kind="model",
        model_ref="demo/m",
        amount=50_000,
        max_slots=5,
    )
    assert hold_id
    mark_settlement_failed(pool, int(hold_id), usage={}, error="no metadata")
    with pytest.raises(MossworkError) as missing:
        settle_hold(pool, int(hold_id))
    assert missing.value.code is ErrorCode.SETTLEMENT_USAGE_MISSING
    with pool.connect() as conn:
        row = conn.execute(
            "SELECT status, settled_micro_cny FROM credit_holds WHERE id = ?",
            (hold_id,),
        ).fetchone()
    assert row["status"] == "settlement_failed"
    assert row["settled_micro_cny"] is None or int(row["settled_micro_cny"] or 0) == 0


def test_settle_turn_uses_each_hold_usage(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "two-holds")
    _enable(pool, user_id)
    _price(pool, admin)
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
        conn.execute(
            "INSERT INTO agents(agent_id, user_id, name, enabled, created_at, updated_at) "
            "VALUES ('agt2', ?, 'a', 1, 1, 1)",
            (user_id,),
        )
        conn.execute(
            "INSERT INTO usage_log(ts, agent_id, user_id) VALUES (1, 'agt2', ?)", (user_id,)
        )
        usage_id = int(conn.execute("SELECT id FROM usage_log").fetchone()[0])
    first = place_hold(
        pool,
        user_id=user_id,
        request_id="turn-a",
        kind="model",
        model_ref="demo/m",
        amount=50_000,
        turn_key="turn-1",
        max_slots=5,
    )
    second = place_hold(
        pool,
        user_id=user_id,
        request_id="turn-b",
        kind="model",
        model_ref="demo/m",
        amount=50_000,
        turn_key="turn-1",
        max_slots=5,
    )
    assert first and second
    mark_settlement_failed(pool, int(first), usage={"output_tokens": 1000}, error="a")
    mark_settlement_failed(pool, int(second), usage={"output_tokens": 2000}, error="b")
    settle_turn(
        pool,
        usage_log_id=usage_id,
        user_id=user_id,
        model_ref="demo/m",
        usage={"output_tokens": 1_000_000, "uncached_input_tokens": 0},
        turn_key="turn-1",
    )
    with pool.connect() as conn:
        consumed = conn.execute(
            """
            SELECT COALESCE(SUM(-delta_micro_cny), 0) AS total
            FROM credit_ledger WHERE user_id = ? AND kind = 'consume'
            """,
            (user_id,),
        ).fetchone()
    assert int(consumed["total"]) == 3000
    with pool.connect() as conn:
        logged = conn.execute(
            "SELECT sell_micro_cny, pricing_id FROM usage_log WHERE id = ?",
            (usage_id,),
        ).fetchone()
    assert int(logged["sell_micro_cny"]) == 3000
    assert logged["pricing_id"] is not None


def test_mismatch_alert_is_deduped_and_query_credits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MOSSWORK_PAYMENT_MOCK_SECRET", "test-secret")
    pool, _admin = _db(tmp_path)
    user_id = _user(pool, "query-pay")
    _enable(pool, user_id)
    service = RechargeService(pool)
    order = service.create_online(
        user_id=user_id, amount_micro=10_000_000, provider="mock", idempotency_key="q-1"
    )

    def _post(event_id: str, amount: int) -> None:
        body = json.dumps(
            {
                "event_id": event_id,
                "order_no": order["order_no"],
                "amount_micro_cny": amount,
                "currency": "CNY",
                "paid": True,
            }
        ).encode()
        signature = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
        apply_webhook(pool, "mock", {"X-Mock-Signature": signature}, body)

    with pytest.raises(MossworkError):
        _post("bad-1", 1)
    with pytest.raises(MossworkError):
        _post("bad-2", 1)
    with pool.connect() as conn:
        alerts = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE action = 'credits.payment.alert'"
        ).fetchone()
    assert int(alerts["n"]) == 1
    from octop.infra.payments import record_mock_channel_paid

    record_mock_channel_paid(pool, str(order["order_no"]))
    with pool.transaction() as conn:
        conn.execute(
            "UPDATE recharge_orders SET expire_at = 1 WHERE id = ?",
            (int(order["id"]),),
        )
    assert sweep_pending(pool, now=10) == 0
    summary = wallet_summary(pool, user_id)
    assert summary["available_micro_cny"] == 10_000_000


def test_postgresql_sql_shape() -> None:
    locked = f"SELECT * FROM prepaid_cards WHERE card_no = ?{for_update('postgresql')}"
    assert qmark_to_pyformat(locked) == (
        "SELECT * FROM prepaid_cards WHERE card_no = %s FOR UPDATE"
    )
    assert for_update("sqlite") == ""
    assert "RETURNING id" in (
        "INSERT INTO prepaid_card_stock_outs(batch_id) VALUES (?) RETURNING id"
    )
    assert qmark_to_pyformat("ROLLBACK TO SAVEPOINT claim_phone_user") == (
        "ROLLBACK TO SAVEPOINT claim_phone_user"
    )


def test_daily_cap_uses_shanghai_day() -> None:
    from datetime import UTC, datetime

    ts = int(datetime(2026, 12, 13, 16, 30, tzinfo=UTC).timestamp())
    start = shanghai_day_start(ts)
    assert start == int(datetime(2026, 12, 13, 16, 0, tzinfo=UTC).timestamp())
    assert start != ts - (ts % 86400)


def test_reverse_does_not_self_approve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOSSWORK_CREDIT_APPROVAL_THRESHOLD_MICRO", "999999999999")
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "reverse-user")
    service = RechargeService(pool)
    order = service.create_offline(
        user_id=user_id,
        principal_micro=1_000_000,
        paid_micro=1_000_000,
        method="cash",
        payment_ref="REV-1",
        payer_name="甲",
        proof_file_ids=["a"],
        idempotency_key="rev-1",
        actor_id=admin,
    )
    service.confirm_paid(int(order["id"]), actor_id=admin, payment_ref="REV-1")
    requested = service.reverse(int(order["id"]), actor_id=admin, reason="book a reversal")
    assert requested["status"] == "requested"
    with pytest.raises(MossworkError) as denied:
        service.approve_refund(int(requested["id"]), actor_id=admin)
    assert denied.value.status == 403


def test_hold_cost_accumulates_across_open_holds(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "cost-holds")
    _enable(pool, user_id)
    upsert_pricing(
        pool,
        model_ref="demo/m",
        input_micro=1_000_000,
        output_micro=1_000_000,
        cache_read_micro=0,
        cache_write_micro=0,
        effective_from=1,
        enabled=True,
        actor_id=admin,
        cost_input_micro=0,
        cost_output_micro=500_000,
        cost_cache_read_micro=0,
        cost_cache_write_micro=0,
    )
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
        conn.execute(
            "INSERT INTO agents(agent_id, user_id, name, enabled, created_at, updated_at) "
            "VALUES ('agt-cost', ?, 'a', 1, 1, 1)",
            (user_id,),
        )
        conn.execute(
            "INSERT INTO usage_log(ts, agent_id, user_id) VALUES (1, 'agt-cost', ?)",
            (user_id,),
        )
        usage_id = int(conn.execute("SELECT id FROM usage_log").fetchone()[0])
    first = place_hold(
        pool,
        user_id=user_id,
        request_id="cost-a",
        kind="model",
        model_ref="demo/m",
        amount=50_000,
        max_slots=5,
    )
    second = place_hold(
        pool,
        user_id=user_id,
        request_id="cost-b",
        kind="model",
        model_ref="demo/m",
        amount=50_000,
        max_slots=5,
    )
    assert first and second
    settle_turn(
        pool,
        usage_log_id=usage_id,
        user_id=user_id,
        model_ref="demo/m",
        usage={"output_tokens": 1_000_000},
        turn_key=None,
    )
    with pool.connect() as conn:
        early = conn.execute(
            "SELECT billing_status, sell_micro_cny FROM usage_log WHERE id = ?",
            (usage_id,),
        ).fetchone()
    assert early["billing_status"] == "pending"
    assert early["sell_micro_cny"] is None
    settle_hold(pool, int(first), {"output_tokens": 1000}, usage_log_id=usage_id)
    settle_hold(pool, int(second), {"output_tokens": 2000}, usage_log_id=usage_id)
    with pool.connect() as conn:
        logged = conn.execute(
            "SELECT billing_status, sell_micro_cny, cost_micro_cny FROM usage_log WHERE id = ?",
            (usage_id,),
        ).fetchone()
        ledger_cost = conn.execute(
            "SELECT COALESCE(SUM(cost_micro_cny), 0) AS total FROM credit_ledger WHERE user_id = ? AND kind = 'consume'",
            (user_id,),
        ).fetchone()
    assert logged["billing_status"] == "settled"
    assert int(logged["sell_micro_cny"]) == 3000
    assert int(logged["cost_micro_cny"]) == int(ledger_cost["total"])
    assert int(logged["cost_micro_cny"]) > 0


def test_approval_is_unique_and_reviewed_by_someone_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MOSSWORK_CREDIT_APPROVAL_THRESHOLD_MICRO", "1")
    pool, admin = _db(tmp_path)
    reviewer = _user(pool, "reviewer")
    service = RechargeService(pool)
    order = service.create_offline(
        user_id=admin,
        principal_micro=2_000_000,
        paid_micro=2_000_000,
        method="cash",
        payment_ref="APR-2",
        payer_name="甲",
        proof_file_ids=["a"],
        idempotency_key="apr-2",
        actor_id=admin,
    )
    with pytest.raises(MossworkError) as first:
        service.confirm_paid(int(order["id"]), actor_id=admin, payment_ref="APR-2")
    with pytest.raises(MossworkError) as second:
        service.confirm_paid(int(order["id"]), actor_id=admin, payment_ref="APR-2")
    assert first.value.details["approval_id"] == second.value.details["approval_id"]
    with pool.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM credit_approval_requests WHERE target_id = ?",
            (int(order["id"]),),
        ).fetchone()
    assert int(count["n"]) == 1
    with pytest.raises(MossworkError) as same:
        service.approve_request(int(first.value.details["approval_id"]), actor_id=admin)
    assert same.value.status == 403
    service.approve_request(int(first.value.details["approval_id"]), actor_id=reviewer)
    assert service._load_order(int(order["id"]))["status"] == "credited"


def test_lost_webhook_is_recovered_by_query(tmp_path: Path) -> None:
    from octop.infra.payments import record_mock_channel_paid

    pool, _admin = _db(tmp_path)
    user_id = _user(pool, "channel")
    _enable(pool, user_id)
    service = RechargeService(pool)
    order = service.create_online(
        user_id=user_id, amount_micro=10_000_000, provider="mock", idempotency_key="ch-1"
    )
    record_mock_channel_paid(pool, str(order["order_no"]))
    found = service.get_user_order(user_id, str(order["order_no"]), query=True)
    again = service.get_user_order(user_id, str(order["order_no"]), query=True)
    assert found["status"] == "credited"
    assert again["status"] == "credited"
    assert wallet_summary(pool, user_id)["available_micro_cny"] == 10_000_000
    scanned = service.create_online(
        user_id=user_id, amount_micro=10_000_000, provider="mock", idempotency_key="ch-2"
    )
    record_mock_channel_paid(pool, str(scanned["order_no"]))
    with pool.transaction() as conn:
        conn.execute(
            "UPDATE recharge_orders SET expire_at = 1 WHERE order_no = ?",
            (scanned["order_no"],),
        )
    assert sweep_pending(pool, now=10) == 0
    assert sweep_pending(pool, now=10) == 0
    assert wallet_summary(pool, user_id)["available_micro_cny"] == 20_000_000


def test_refund_approve_pay_and_reject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOSSWORK_CREDIT_APPROVAL_THRESHOLD_MICRO", "999999999999")
    pool, admin = _db(tmp_path)
    reviewer = _user(pool, "pay-reviewer")
    user_id = _user(pool, "payer-refund")
    service = RechargeService(pool)
    order = service.create_offline(
        user_id=user_id,
        principal_micro=4_000_000,
        paid_micro=4_000_000,
        method="cash",
        payment_ref="RF-PAY",
        payer_name="甲",
        proof_file_ids=["a"],
        idempotency_key="rf-pay",
        actor_id=admin,
    )
    service.confirm_paid(int(order["id"]), actor_id=admin, payment_ref="RF-PAY")
    requested = service.request_refund(
        int(order["id"]),
        amount_micro=1_000_000,
        reason="please refund",
        actor_id=admin,
        idempotency_key="rf-pay-1",
        identity_verified=True,
        payee_name="甲",
    )
    service.approve_refund(int(requested["id"]), actor_id=reviewer)
    paid = service.mark_refund_paid(int(requested["id"]), payout_ref="bank-1", actor_id=reviewer)
    assert paid["status"] == "paid"
    other = service.create_offline(
        user_id=user_id,
        principal_micro=1_000_000,
        paid_micro=1_000_000,
        method="cash",
        payment_ref="RF-NO",
        payer_name="甲",
        proof_file_ids=["b"],
        idempotency_key="rf-no",
        actor_id=admin,
    )
    service.confirm_paid(int(other["id"]), actor_id=admin, payment_ref="RF-NO")
    rejected = service.request_refund(
        int(other["id"]),
        amount_micro=1_000_000,
        reason="do not pay",
        actor_id=admin,
        idempotency_key="rf-no-1",
        identity_verified=True,
        payee_name="甲",
    )
    assert service.reject_refund(int(rejected["id"]), actor_id=reviewer)["status"] == "rejected"


def test_invoice_statement_and_card_void(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "invoice-user")
    service = RechargeService(pool)
    assert (
        service.record_invoice(
            user_id=user_id, username="invoice-user", title="甲公司", amount_cny="10.00"
        )["status"]
        == "requested"
    )
    assert (
        service.record_invoice(
            user_id=user_id,
            username="invoice-user",
            title="甲公司",
            amount_cny="10.00",
            reversal=True,
        )["status"]
        == "reversal"
    )
    cards = CardService(pool, pepper=b"pepper")
    created = cards.create_batch(
        face_value_micro=1_000_000,
        sale_price_micro=1_000_000,
        quantity=1,
        brand_code="1234",
        sales_channel="gift",
        actor_id=admin,
    )
    exported = cards.export_batch(int(created["id"]), actor_id=admin)
    number = exported["pins"][0]["card_no"]
    cards.stock_out(
        int(created["id"]),
        card_no_from=number,
        card_no_to=number,
        receiver="desk",
        amount_received_micro=0,
        actor_id=admin,
        approver_id=None,
    )
    voided = cards.set_status(number, "voided", actor_id=admin)
    assert voided["status"] == "voided"


def test_consume_debits_promo_before_paid(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "order")
    _enable(pool, user_id)
    _price(pool, admin)
    with pool.transaction() as conn:
        grant_credit(
            conn,
            user_id=user_id,
            amount=400_000,
            expires_at=2_000_000_000,
            source="voucher",
            kind="redeem",
            now=10,
            bucket="promo",
            dialect="sqlite",
        )
        grant_credit(
            conn,
            user_id=user_id,
            amount=1_000_000,
            expires_at=2_000_000_000,
            source="topup",
            kind="topup",
            now=11,
            bucket="paid",
            dialect="sqlite",
        )
    hold_id = place_hold(
        pool,
        user_id=user_id,
        request_id="order-1",
        kind="model",
        model_ref="demo/m",
        amount=500_000,
        max_slots=5,
    )
    assert hold_id
    settle_hold(pool, int(hold_id), {"output_tokens": 500_000})
    with pool.connect() as conn:
        rows = conn.execute(
            """
            SELECT bucket FROM credit_ledger
            WHERE user_id = ? AND kind = 'consume'
            ORDER BY id
            """,
            (user_id,),
        ).fetchall()
    assert [str(row["bucket"]) for row in rows] == ["promo", "paid"]


def test_plugin_hold_is_released_when_the_call_fails(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "plugin")
    _enable(pool, user_id)
    upsert_pricing(
        pool,
        model_ref="plugin:asr",
        input_micro=0,
        output_micro=0,
        cache_read_micro=0,
        cache_write_micro=0,
        effective_from=1,
        enabled=True,
        actor_id=admin,
        unit="call",
        unit_price_micro=200_000,
    )
    upsert_pricing(
        pool,
        model_ref="plugin:video",
        input_micro=0,
        output_micro=0,
        cache_read_micro=0,
        cache_write_micro=0,
        effective_from=1,
        enabled=True,
        actor_id=admin,
        unit="second",
        unit_price_micro=100_000,
    )
    with pool.transaction() as conn:
        grant_credit(
            conn,
            user_id=user_id,
            amount=2_000_000,
            expires_at=2_000_000_000,
            source="topup",
            kind="topup",
            now=10,
            bucket="paid",
            dialect="sqlite",
        )
    voice = begin_plugin_hold(pool, user_id, "asr", 1)
    assert voice
    assert release_hold(pool, int(voice))
    assert wallet_summary(pool, user_id)["reserved_micro_cny"] == 0
    video = begin_plugin_hold(pool, user_id, "video", 5)
    assert video
    settle_hold(pool, int(video), {"units": 3})
    with pool.connect() as conn:
        charged = conn.execute(
            "SELECT COALESCE(SUM(-delta_micro_cny), 0) AS total FROM credit_ledger WHERE user_id = ? AND kind = 'consume'",
            (user_id,),
        ).fetchone()
    assert int(charged["total"]) == 300_000
    broke = _user(pool, "broke")
    _enable(pool, broke)
    with pool.transaction() as conn:
        grant_credit(
            conn,
            user_id=broke,
            amount=100_000,
            expires_at=2_000_000_000,
            source="topup",
            kind="topup",
            now=10,
            bucket="paid",
            dialect="sqlite",
        )
    with pytest.raises(MossworkError) as denied:
        begin_plugin_hold(pool, broke, "asr", 1)
    assert denied.value.code is ErrorCode.CREDIT_HOLD_INSUFFICIENT


def test_low_balance_alert_and_reconciliation_gap(tmp_path: Path) -> None:
    from octop.infra.credits.reconcile import reconciliation_csv, reconciliation_overview

    pool, _admin = _db(tmp_path)
    user_id = _user(pool, "alert")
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
        conn.execute(
            "UPDATE credit_accounts SET low_balance_threshold_micro_cny = ? WHERE user_id = ?",
            (2_000_000, user_id),
        )
    assert wallet_summary(pool, user_id)["low_balance_alert"] is True
    with pool.transaction() as conn:
        conn.execute(
            "UPDATE credit_grants SET remaining_micro_cny = remaining_micro_cny + 1000 WHERE user_id = ?",
            (user_id,),
        )
    report = reconciliation_overview(pool, campaign_id=None, start=None, end=None)
    assert report["conservation_ok"] is False
    assert report["buckets"]["paid"]["error_micro_cny"] != 0
    csv_text = reconciliation_csv(pool).decode()
    assert "debt_side" in csv_text
    assert "global" in csv_text
    assert "paid" in csv_text


def test_named_card_loss_replace_and_return(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    owner = _user(pool, "named")
    _enable(pool, owner)
    cards = CardService(pool, pepper=b"pepper")
    created = cards.create_batch(
        face_value_micro=1_000_000,
        sale_price_micro=1_000_000,
        quantity=1,
        brand_code="1234",
        sales_channel="gift",
        actor_id=admin,
    )
    exported = cards.export_batch(int(created["id"]), actor_id=admin)
    number = exported["pins"][0]["card_no"]
    pin = exported["pins"][0]["pin"]
    cards.stock_out(
        int(created["id"]),
        card_no_from=number,
        card_no_to=number,
        receiver="desk",
        amount_received_micro=0,
        actor_id=admin,
        approver_id=None,
    )
    cards.redeem(user_id=owner, card_no=number, pin=pin, client_ip="10.2.2.2")
    before = wallet_summary(pool, owner)["total_remaining_micro_cny"]
    assert cards.report_loss(number, actor_id=admin)["wallet_frozen"] is True
    assert wallet_summary(pool, owner)["total_remaining_micro_cny"] == before
    replaced = cards.replace_card(number, actor_id=admin)
    assert replaced["pin"]
    assert replaced["pin"] != pin
    returned = cards.register_return(
        card_no=replaced["card_no"],
        actor_id=admin,
        identity_verified=True,
        payee_name="甲",
        payout_method="original",
    )
    assert returned["invoice_reversal"] is True


def test_phone_claim_savepoint_keeps_one_user(tmp_path: Path) -> None:
    from octop.infra.promos.service import PromoService

    pool, _admin = _db(tmp_path)
    phone = "13800138000"
    winner = UserRepo(pool).create(username="winner", password_hash="x", role="user")
    with pool.transaction() as conn:
        conn.execute("UPDATE users SET phone = ? WHERE id = ?", (phone, winner))
    service = PromoService(pool)
    with pool.transaction() as conn:
        found, created = service._user_for_phone(
            conn,
            phone=phone,
            display_name=None,
            role="external_event_user",
            now=1,
        )
        assert found == winner
        assert created is False
        conn.execute("SAVEPOINT claim_phone_user")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO users(username, password_hash, role, display_name, locale, "
                "disabled, created_at, permissions, phone) "
                "VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)",
                ("other-phone", "x", "user", "n", "zh", 1, "[]", phone),
            )
        conn.execute("ROLLBACK TO SAVEPOINT claim_phone_user")
        conn.execute("RELEASE SAVEPOINT claim_phone_user")
        row = conn.execute("SELECT id FROM users WHERE phone = ?", (phone,)).fetchone()
        assert int(row["id"]) == winner


def _race(calls: list) -> tuple[list, list[BaseException]]:
    results: list[object] = [None] * len(calls)
    errors: list[BaseException] = []
    barrier = threading.Barrier(len(calls))

    def run(index: int, fn: object) -> None:
        try:
            barrier.wait(timeout=5)
            results[index] = fn()  # type: ignore[operator]
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    return results, errors


def test_a31_redeemed_return_requires_the_account_name(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    owner = _user(pool, "SameName")
    _enable(pool, owner)
    cards = CardService(pool, pepper=b"pepper")
    created = cards.create_batch(
        face_value_micro=1_000_000,
        sale_price_micro=800_000,
        quantity=1,
        brand_code="1234",
        sales_channel="direct",
        actor_id=admin,
    )
    exported = cards.export_batch(int(created["id"]), actor_id=admin)
    number = exported["pins"][0]["card_no"]
    pin = exported["pins"][0]["pin"]
    cards.stock_out(
        int(created["id"]),
        card_no_from=number,
        card_no_to=number,
        receiver="desk",
        amount_received_micro=800_000,
        actor_id=admin,
        approver_id=None,
    )
    cards.redeem(user_id=owner, card_no=number, pin=pin, client_ip="10.9.9.9")
    with pytest.raises(MossworkError) as denied:
        cards.register_return(
            card_no=number,
            actor_id=admin,
            identity_verified=True,
            payee_name="别人",
            payout_method="original",
        )
    assert denied.value.code is ErrorCode.CARD_STATE_INVALID
    returned = cards.register_return(
        card_no=number,
        actor_id=admin,
        identity_verified=True,
        payee_name="samename",
        payout_method="original",
    )
    assert returned["status"] == "refund_requested"
    with pool.connect() as conn:
        audit = conn.execute(
            "SELECT payload FROM audit_log WHERE action = 'credits.cards.return' AND target = ?",
            (number,),
        ).fetchone()
    payload = json.loads(audit["payload"])
    assert payload["same_name"] is True
    assert payload["account_name"] == "SameName"


def test_a31_void_unredeemed_card_writes_prepaid_reversal(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    owner = _user(pool, "holder")
    _enable(pool, owner)
    with pool.transaction() as conn:
        grant_credit(
            conn,
            user_id=owner,
            amount=1_000_000,
            expires_at=2_000_000_000,
            source="topup",
            kind="topup",
            now=10,
            bucket="paid",
            dialect="sqlite",
        )
    before = wallet_summary(pool, owner)["available_micro_cny"]
    cards = CardService(pool, pepper=b"pepper")
    created = cards.create_batch(
        face_value_micro=2_000_000,
        sale_price_micro=1_500_000,
        quantity=1,
        brand_code="1234",
        sales_channel="direct",
        actor_id=admin,
    )
    exported = cards.export_batch(int(created["id"]), actor_id=admin)
    number = exported["pins"][0]["card_no"]
    cards.set_status(number, "voided", actor_id=admin)
    assert wallet_summary(pool, owner)["available_micro_cny"] == before
    with pool.connect() as conn:
        audit = conn.execute(
            "SELECT payload FROM audit_log WHERE action = 'credits.cards.prepaid_reversal'"
        ).fetchone()
    payload = json.loads(audit["payload"])
    assert payload["direction"] == "reversal"
    assert payload["sale_micro_cny"] == 1_500_000
    assert payload["discount_micro_cny"] == 500_000


def test_a24_card_revenue_splits_discount_and_recognition(tmp_path: Path) -> None:
    from octop.infra.credits.cards import card_revenue_summary

    pool, admin = _db(tmp_path)
    owner = _user(pool, "buyer")
    _enable(pool, owner)
    cards = CardService(pool, pepper=b"pepper")
    created = cards.create_batch(
        face_value_micro=1_000_000,
        sale_price_micro=800_000,
        quantity=2,
        brand_code="1234",
        sales_channel="direct",
        actor_id=admin,
    )
    exported = cards.export_batch(int(created["id"]), actor_id=admin)
    numbers = sorted(item["card_no"] for item in exported["pins"])
    first = next(item for item in exported["pins"] if item["card_no"] == numbers[0])
    cards.stock_out(
        int(created["id"]),
        card_no_from=numbers[0],
        card_no_to=numbers[1],
        receiver="desk",
        amount_received_micro=1_600_000,
        actor_id=admin,
        approver_id=None,
    )
    cards.redeem(user_id=owner, card_no=first["card_no"], pin=first["pin"], client_ip="10.1.1.9")
    report = card_revenue_summary(pool)
    assert report["recognized_sale_micro_cny"] == 800_000
    assert report["deferred_sale_micro_cny"] == 800_000
    assert report["unredeemed_face_micro_cny"] == 1_000_000
    assert report["discount_micro_cny"] == 400_000
    assert report["redeemed_count"] == 1
    assert report["unredeemed_count"] == 1
    overview = reconciliation_overview(pool, campaign_id=None, start=None, end=None)
    assert overview["card_revenue"]["recognized_sale_micro_cny"] == 800_000


def test_a14_partial_failed_usage_log(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "partial")
    _enable(pool, user_id)
    _price(pool, admin)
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
        conn.execute(
            "INSERT INTO agents(agent_id, user_id, name, enabled, created_at, updated_at) "
            "VALUES ('agt-partial', ?, 'a', 1, 1, 1)",
            (user_id,),
        )
        conn.execute(
            "INSERT INTO usage_log(ts, agent_id, user_id) VALUES (1, 'agt-partial', ?)",
            (user_id,),
        )
        usage_id = int(conn.execute("SELECT id FROM usage_log").fetchone()[0])
    first = place_hold(
        pool, user_id=user_id, request_id="p-a", kind="model", model_ref="demo/m", amount=50_000
    )
    second = place_hold(
        pool, user_id=user_id, request_id="p-b", kind="model", model_ref="demo/m", amount=50_000
    )
    assert first and second
    settle_hold(pool, int(first), {"output_tokens": 1000}, usage_log_id=usage_id)
    with pool.transaction() as conn:
        conn.execute(
            "UPDATE credit_holds SET usage_log_id = ? WHERE id = ?",
            (usage_id, int(second)),
        )
    mark_settlement_failed(pool, int(second), usage={"output_tokens": 1}, error="upstream")
    with pool.connect() as conn:
        status = conn.execute(
            "SELECT billing_status FROM usage_log WHERE id = ?",
            (usage_id,),
        ).fetchone()
    assert status["billing_status"] == "partial_failed"


def test_a20_concurrent_credit_posts_principal_once(tmp_path: Path) -> None:
    pool, _admin = _db(tmp_path)
    user_id = _user(pool, "once")
    _enable(pool, user_id)
    service = RechargeService(pool)
    order = service.create_online(
        user_id=user_id, amount_micro=10_000_000, provider="mock", idempotency_key="a20"
    )
    with pool.transaction() as conn:
        conn.execute(
            "UPDATE recharge_orders SET status = 'paid' WHERE id = ?",
            (int(order["id"]),),
        )

    def credit() -> object:
        return service.credit(int(order["id"]), actor="race")

    _results, errors = _race([credit, credit])
    assert not any(not isinstance(item, MossworkError) for item in errors)
    assert wallet_summary(pool, user_id)["available_micro_cny"] == 10_000_000


def test_a15_concurrent_settle_charges_once(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "settle-once")
    _enable(pool, user_id)
    _price(pool, admin)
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
    hold_id = place_hold(
        pool, user_id=user_id, request_id="a15", kind="model", model_ref="demo/m", amount=50_000
    )
    assert hold_id

    def settle() -> object:
        return settle_hold(pool, int(hold_id), {"output_tokens": 1000})

    _race([settle, settle])
    with pool.connect() as conn:
        charged = conn.execute(
            "SELECT COALESCE(SUM(-delta_micro_cny), 0) AS total FROM credit_ledger "
            "WHERE user_id = ? AND kind = 'consume'",
            (user_id,),
        ).fetchone()
        rows = conn.execute(
            "SELECT COUNT(*) AS n FROM credit_holds WHERE id = ? AND status = 'settled'",
            (hold_id,),
        ).fetchone()
    assert int(rows["n"]) == 1
    assert int(charged["total"]) == 1000
    summary = wallet_summary(pool, user_id)
    assert summary["available_micro_cny"] + summary["reserved_micro_cny"] + 1000 == 5_000_000


def test_a28_concurrent_refund_approval_debits_once(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "refund-race")
    reviewer = _user(pool, "refund-reviewer")
    _enable(pool, user_id)
    service = RechargeService(pool)
    order = service.create_offline(
        user_id=user_id,
        principal_micro=10_000_000,
        paid_micro=10_000_000,
        method="bank_transfer",
        payment_ref="rf-race",
        payer_name="甲",
        proof_file_ids=["proof"],
        idempotency_key="a28-order",
        actor_id=admin,
    )
    service.confirm_paid(int(order["id"]), actor_id=reviewer)
    requested = service.request_refund(
        int(order["id"]),
        amount_micro=1_000_000,
        reason="customer return",
        actor_id=admin,
        idempotency_key="a28-refund",
        payout_method="offline",
        identity_verified=True,
        payee_name="甲",
    )

    def approve() -> object:
        return service.approve_refund(int(requested["id"]), actor_id=reviewer)

    _race([approve, approve])
    summary = wallet_summary(pool, user_id)
    assert summary["available_micro_cny"] == 9_000_000


def test_a29_freeze_and_hold_keep_balance(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    del admin
    user_id = _user(pool, "freeze-race")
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

    def freeze() -> None:
        with pool.transaction() as conn:
            conn.execute(
                "UPDATE credit_accounts SET status = 'frozen' WHERE user_id = ?",
                (user_id,),
            )

    def hold() -> object:
        return place_hold(
            pool,
            user_id=user_id,
            request_id="a29",
            kind="model",
            model_ref="demo/m",
            amount=50_000,
        )

    _race([freeze, hold])
    summary = wallet_summary(pool, user_id)
    with pool.connect() as conn:
        remaining = conn.execute(
            "SELECT COALESCE(SUM(remaining_micro_cny), 0) AS total FROM credit_grants WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    assert int(remaining["total"]) == 1_000_000
    assert summary["reserved_micro_cny"] in {0, 50_000}


def test_a36_concurrent_redeem_credits_once(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    owner = _user(pool, "redeemer")
    _enable(pool, owner)
    cards = CardService(pool, pepper=b"pepper")
    created = cards.create_batch(
        face_value_micro=1_000_000,
        sale_price_micro=1_000_000,
        quantity=1,
        brand_code="1234",
        sales_channel="gift",
        actor_id=admin,
    )
    exported = cards.export_batch(int(created["id"]), actor_id=admin)
    number = exported["pins"][0]["card_no"]
    pin = exported["pins"][0]["pin"]
    cards.stock_out(
        int(created["id"]),
        card_no_from=number,
        card_no_to=number,
        receiver="desk",
        amount_received_micro=0,
        actor_id=admin,
        approver_id=None,
    )

    def redeem() -> object:
        return cards.redeem(user_id=owner, card_no=number, pin=pin, client_ip="10.8.8.8")

    _race([redeem, redeem])
    assert wallet_summary(pool, owner)["available_micro_cny"] == 1_000_000


def test_a37_paid_after_close_survives_amount_mismatch(tmp_path: Path) -> None:
    pool, _admin = _db(tmp_path)
    user_id = _user(pool, "closed")
    _enable(pool, user_id)
    service = RechargeService(pool)
    order = service.create_online(
        user_id=user_id, amount_micro=10_000_000, provider="mock", idempotency_key="a37"
    )
    with pool.transaction() as conn:
        conn.execute(
            "UPDATE recharge_orders SET status = 'closed' WHERE id = ?",
            (int(order["id"]),),
        )
    body = json.dumps(
        {
            "event_id": "late-1",
            "order_no": order["order_no"],
            "amount_micro_cny": 1,
            "currency": "CNY",
            "paid": True,
        }
    ).encode()
    signature = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
    result = apply_webhook(
        pool, "mock", {"X-Mock-Signature": signature}, body, secret=b"test-secret"
    )
    assert result["result"] == "paid_after_close"
    assert wallet_summary(pool, user_id)["available_micro_cny"] == 0
    with pool.connect() as conn:
        stored = conn.execute(
            "SELECT result FROM payment_webhook_events WHERE event_id = 'late-1'"
        ).fetchone()
    assert stored["result"] == "paid_after_close"


def test_a38_refund_cannot_exceed_remaining_principal(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "cap")
    reviewer = _user(pool, "cap-reviewer")
    _enable(pool, user_id)
    service = RechargeService(pool)
    order = service.create_offline(
        user_id=user_id,
        principal_micro=2_000_000,
        paid_micro=2_000_000,
        method="cash",
        payment_ref="a38",
        payer_name="甲",
        proof_file_ids=["proof"],
        idempotency_key="a38-order",
        actor_id=admin,
    )
    service.confirm_paid(int(order["id"]), actor_id=reviewer)
    with pytest.raises(MossworkError) as denied:
        service.request_refund(
            int(order["id"]),
            amount_micro=3_000_000,
            reason="too much money",
            actor_id=admin,
            idempotency_key="a38-refund",
            payout_method="offline",
            identity_verified=True,
            payee_name="甲",
        )
    assert denied.value.code is ErrorCode.REFUND_EXCEEDS_REFUNDABLE
    assert wallet_summary(pool, user_id)["available_micro_cny"] == 2_000_000


def test_a45_release_and_settle_do_not_double_charge(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    user_id = _user(pool, "plugin-race")
    _enable(pool, user_id)
    upsert_pricing(
        pool,
        model_ref="plugin:video",
        input_micro=0,
        output_micro=0,
        cache_read_micro=0,
        cache_write_micro=0,
        effective_from=1,
        enabled=True,
        actor_id=admin,
        unit="second",
        unit_price_micro=100_000,
    )
    with pool.transaction() as conn:
        grant_credit(
            conn,
            user_id=user_id,
            amount=2_000_000,
            expires_at=2_000_000_000,
            source="topup",
            kind="topup",
            now=10,
            bucket="paid",
            dialect="sqlite",
        )
    hold_id = begin_plugin_hold(pool, user_id, "video", 5)
    assert hold_id

    def release() -> object:
        return release_hold(pool, int(hold_id))

    def settle() -> object:
        return settle_hold(pool, int(hold_id), {"units": 3})

    _race([release, settle])
    summary = wallet_summary(pool, user_id)
    with pool.connect() as conn:
        charged = conn.execute(
            "SELECT COALESCE(SUM(-delta_micro_cny), 0) AS total FROM credit_ledger "
            "WHERE user_id = ? AND kind = 'consume'",
            (user_id,),
        ).fetchone()
    consumed = int(charged["total"])
    assert consumed in {0, 300_000}
    assert summary["reserved_micro_cny"] == 0
    assert summary["available_micro_cny"] + consumed == 2_000_000


def test_a47_concurrent_confirm_credits_once(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    reviewer = _user(pool, "confirmer")
    user_id = _user(pool, "offline-race")
    _enable(pool, user_id)
    service = RechargeService(pool)
    order = service.create_offline(
        user_id=user_id,
        principal_micro=5_000_000,
        paid_micro=5_000_000,
        method="bank_transfer",
        payment_ref="a47",
        payer_name="甲",
        proof_file_ids=["proof"],
        idempotency_key="a47-order",
        actor_id=admin,
    )

    def confirm() -> object:
        return service.confirm_paid(int(order["id"]), actor_id=reviewer)

    _race([confirm, confirm])
    assert wallet_summary(pool, user_id)["available_micro_cny"] == 5_000_000


def test_a48_concurrent_refund_request_is_idempotent(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    reviewer = _user(pool, "req-reviewer")
    user_id = _user(pool, "req-user")
    _enable(pool, user_id)
    service = RechargeService(pool)
    order = service.create_offline(
        user_id=user_id,
        principal_micro=4_000_000,
        paid_micro=4_000_000,
        method="cash",
        payment_ref="a48",
        payer_name="甲",
        proof_file_ids=["proof"],
        idempotency_key="a48-order",
        actor_id=admin,
    )
    service.confirm_paid(int(order["id"]), actor_id=reviewer)

    def request() -> object:
        return service.request_refund(
            int(order["id"]),
            amount_micro=1_000_000,
            reason="duplicate click",
            actor_id=admin,
            idempotency_key="a48-refund",
            payout_method="offline",
            identity_verified=True,
            payee_name="甲",
        )

    _race([request, request])
    with pool.connect() as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM credit_refunds").fetchone()
    assert int(count["n"]) == 1
    assert wallet_summary(pool, user_id)["available_micro_cny"] == 4_000_000


def test_a51_concurrent_phone_claim_keeps_one_user(tmp_path: Path) -> None:
    from octop.infra.promos.service import PromoService

    pool, _admin = _db(tmp_path)
    service = PromoService(pool)
    phone = "13900139000"

    def claim() -> object:
        with pool.transaction() as conn:
            return service._user_for_phone(
                conn,
                phone=phone,
                display_name=None,
                role="external_event_user",
                now=1,
            )

    results, errors = _race([claim, claim])
    assert errors == []
    ids = {int(item[0]) for item in results if isinstance(item, tuple)}
    assert len(ids) == 1
    with pool.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE phone = ?",
            (phone,),
        ).fetchone()
    assert int(count["n"]) == 1


def test_token_estimate_includes_system_prompt_and_tools() -> None:
    from octop.infra.agents.middleware.token_quota import _estimate_request_tokens

    class _Message:
        def __init__(self, content: str) -> None:
            self.content = content

    class _Request:
        def __init__(self, *, system: str | None, tools: list[object] | None) -> None:
            self.messages = [_Message("hi")]
            self.system_message = system
            self.tools = tools
            self.model_settings = {"max_tokens": 128}

    with_context, output = _estimate_request_tokens(
        _Request(
            system="system prompt " + ("规则" * 80), tools=[{"name": "search", "q": "x" * 200}]
        )
    )
    bare, _same = _estimate_request_tokens(_Request(system=None, tools=None))
    assert output == 128
    assert with_context > bare
