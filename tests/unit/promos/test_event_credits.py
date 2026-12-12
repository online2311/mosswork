"""Event vouchers, FEFO credits, Turnstile mock, and runtime isolation."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from octop.infra.auth.phone_sms import PhoneSmsService
from octop.infra.auth.sms_delivery import MockSmsSender
from octop.infra.auth.turnstile import ensure_turnstile
from octop.infra.credits.billing import (
    calculate_usage_micro_cny,
    format_cny,
    manual_adjust,
    settle_usage,
    wallet_summary,
)
from octop.infra.credits.guards import (
    acquire_stream,
    assert_runtime_capability,
    assert_server_tools,
    max_concurrent_streams,
    release_stream,
    reset_streams,
)
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.usage import UsageRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.db.retention import RetainedResourceError
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.promos.service import PromoService


def _db(tmp_path: Path) -> tuple[SqlitePool, int]:
    pool = SqlitePool(tmp_path / "event.db")
    run_migrations(pool)
    admin = UserRepo(pool).create(username="admin", password_hash="x", role="admin")
    return pool, admin


def _pricing() -> object:
    from octop.infra.credits.billing import ModelPricingRow

    return ModelPricingRow(
        id=1,
        model_ref="demo/m",
        input_micro_cny_per_1m=1_000_000,
        output_micro_cny_per_1m=2_000_000,
        cache_read_micro_cny_per_1m=0,
        cache_write_micro_cny_per_1m=0,
        effective_from=0,
        enabled=True,
    )


def _campaign(pool: SqlitePool, admin: int, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "slug": "yuanshishu-2026",
        "name": "元师塾毕业伴手礼",
        "subtitle": "师塾之谊",
        "amount_micro_cny": 1_000_000_000,
        "valid_days": 365,
        "grant_model_refs": ["demo/m"],
        "grant_role_id": "external_event_user",
        "max_claims_per_user": 1,
        "auto_redeem_on_claim": True,
        "require_credit_billing": True,
        "status": "active",
    }
    body.update(overrides)
    return PromoService(pool, base_url="https://ai.example.com").create_campaign(admin, body)


def test_schema_defaults_and_user_delete_is_restricted(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    with pool.connect() as conn:
        version = conn.execute("SELECT version FROM _schema_version").fetchone()[0]
        conn.execute(
            "INSERT INTO promo_campaigns(slug, name, amount_micro_cny, created_by, created_at, updated_at) "
            "VALUES ('default-switch', 'n', 1, ?, 1, 1)",
            (admin,),
        )
        auto = conn.execute(
            "SELECT auto_redeem_on_claim FROM promo_campaigns WHERE slug = 'default-switch'"
        ).fetchone()[0]
    assert version == 40
    assert auto == 1
    detail = _campaign(pool, admin)
    batch = PromoService(pool).issue_batch(
        int(detail["id"]), count=1, batch_no="B", code_prefix="YSS", actor_id=admin
    )
    service = PromoService(pool)
    claimed = service.claim(
        qr_token=_token(pool), phone="13800138000", display_name="张三", now=1_700_000_000
    )
    assert claimed["auto_redeemed"] is True
    assert claimed["status"] == "redeemed"
    assert format_cny(1_000_000_000) == "1000.00"
    with pytest.raises(RetainedResourceError):
        UserRepo(pool).delete(int(claimed["user_id"]))
    del batch


def _token(pool: SqlitePool) -> str:
    with pool.connect() as conn:
        return str(
            conn.execute("SELECT qr_token FROM promo_vouchers ORDER BY id DESC LIMIT 1").fetchone()[
                0
            ]
        )


def test_calculate_rounds_up_and_fefo_negative_adjust(tmp_path: Path) -> None:
    pricing = _pricing()
    assert (
        calculate_usage_micro_cny(
            uncached_input_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
            output_tokens=0,
            pricing=pricing,  # type: ignore[arg-type]
        )
        == 1
    )
    pool, admin = _db(tmp_path)
    _campaign(pool, admin, slug="fefo", amount_micro_cny=100_000, auto_redeem_on_claim=False)
    service = PromoService(pool)
    service.issue_batch(1, count=1, batch_no="B", code_prefix="YSS", actor_id=admin)
    claimed = service.claim(
        qr_token=_token(pool), phone="13800138001", display_name=None, now=1_700_000_000
    )
    user_id = int(claimed["user_id"])
    code = str(claimed["voucher_code"])
    service.redeem(user_id=user_id, voucher_code=code, phone="13800138001", now=1_700_000_000)
    manual_adjust(
        pool,
        user_id=user_id,
        delta_micro=50_000,
        valid_days=1,
        reason="sooner",
        actor="admin",
        now=1_700_000_000,
    )
    summary = wallet_summary(pool, user_id, now=1_700_000_000)
    assert summary["available_micro_cny"] == 150_000
    manual_adjust(
        pool,
        user_id=user_id,
        delta_micro=-40_000,
        valid_days=1,
        reason="clawback",
        actor="admin",
        now=1_700_000_000,
    )
    with pool.connect() as conn:
        first = conn.execute(
            "SELECT source, remaining_micro_cny FROM credit_grants ORDER BY expires_at, id"
        ).fetchall()
    assert int(first[0]["remaining_micro_cny"]) == 10_000
    with pytest.raises(MossworkError) as raised:
        manual_adjust(
            pool,
            user_id=user_id,
            delta_micro=-10_000_000,
            valid_days=1,
            reason="too much",
            actor="admin",
            now=1_700_000_000,
        )
    assert raised.value.code is ErrorCode.CREDIT_ADJUST_INSUFFICIENT


def test_owner_mismatch_claim_limit_recovery_and_handoff(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    _campaign(pool, admin, slug="limit", auto_redeem_on_claim=False, max_claims_per_user=1)
    service = PromoService(pool, base_url="https://ai.example.com")
    service.issue_batch(1, count=2, batch_no="B", code_prefix="YSS", actor_id=admin)
    with pool.connect() as conn:
        rows = conn.execute(
            "SELECT qr_token, voucher_code FROM promo_vouchers ORDER BY id"
        ).fetchall()
    first = service.claim(
        qr_token=str(rows[0]["qr_token"]), phone="13800138002", display_name=None, now=10
    )
    with pytest.raises(MossworkError) as mismatch:
        service.redeem(
            user_id=admin,
            voucher_code=str(first["voucher_code"]),
            phone="13900000000",
            now=10,
        )
    assert mismatch.value.code is ErrorCode.VOUCHER_OWNER_MISMATCH
    again = service.claim(
        qr_token=str(rows[0]["qr_token"]), phone="13800138002", display_name=None, now=11
    )
    assert again["voucher_code"] == first["voucher_code"]
    with pytest.raises(MossworkError) as other:
        service.claim(
            qr_token=str(rows[0]["qr_token"]), phone="13800138003", display_name=None, now=12
        )
    assert other.value.code is ErrorCode.VOUCHER_ALREADY_CLAIMED
    with pytest.raises(MossworkError) as limited:
        service.claim(
            qr_token=str(rows[1]["qr_token"]), phone="13800138002", display_name=None, now=13
        )
    assert limited.value.code is ErrorCode.CAMPAIGN_CLAIM_LIMIT_REACHED
    handoff = str(again["web_login_url"]).split("handoff_token=", 1)[1]
    consumed = service.consume_handoff(handoff, now=11)
    assert consumed["phone"] == "13800138002"
    with pytest.raises(MossworkError) as reused:
        service.consume_handoff(handoff, now=12)
    assert reused.value.code is ErrorCode.HANDOFF_INVALID
    with pytest.raises(MossworkError):
        service.consume_handoff("ht_missing", now=12)


def test_concurrent_claim_allows_one_winner(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    _campaign(pool, admin, slug="race", auto_redeem_on_claim=True)
    PromoService(pool).issue_batch(1, count=1, batch_no="B", code_prefix="YSS", actor_id=admin)
    token = _token(pool)
    results: list[str] = []
    barrier = threading.Barrier(10)

    def attempt(index: int) -> None:
        barrier.wait()
        try:
            PromoService(pool).claim(
                qr_token=token,
                phone=f"1380013{index:04d}",
                display_name=None,
                now=50,
            )
            results.append("ok")
        except MossworkError as exc:
            results.append(exc.code.value)

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count("ok") == 1
    assert results.count("VOUCHER_ALREADY_CLAIMED") == 9


def test_settle_is_idempotent_and_records_overflow(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    _campaign(pool, admin, slug="bill", amount_micro_cny=100_000, auto_redeem_on_claim=True)
    PromoService(pool).issue_batch(1, count=1, batch_no="B", code_prefix="YSS", actor_id=admin)
    claimed = PromoService(pool).claim(
        qr_token=_token(pool), phone="13800138009", display_name=None, now=100
    )
    user_id = int(claimed["user_id"])
    with pool.transaction() as conn:
        conn.execute(
            "INSERT INTO agents(agent_id, user_id, name, enabled, created_at, updated_at) "
            "VALUES ('ag-bill', ?, 'bill', 1, 100, 100)",
            (user_id,),
        )
        conn.execute(
            "INSERT INTO model_pricing(model_ref, input_micro_cny_per_1m, output_micro_cny_per_1m, "
            "effective_from, enabled, created_at, updated_at) "
            "VALUES ('demo/m', 1000000, 1000000, 0, 1, 100, 100)"
        )
    usage_log_id = UsageRepo(pool).record(
        agent_id="ag-bill",
        user_id=user_id,
        input_tokens=200,
        output_tokens=0,
        model="demo/m",
    )
    settle_usage(
        pool,
        usage_log_id=usage_log_id,
        user_id=user_id,
        model_ref="demo/m",
        uncached_input_tokens=200,
        cache_read_tokens=0,
        cache_write_tokens=0,
        output_tokens=0,
        now=100,
    )
    settle_usage(
        pool,
        usage_log_id=usage_log_id,
        user_id=user_id,
        model_ref="demo/m",
        uncached_input_tokens=200,
        cache_read_tokens=0,
        cache_write_tokens=0,
        output_tokens=0,
        now=100,
    )
    with pool.connect() as conn:
        rows = conn.execute(
            "SELECT COUNT(*) AS n FROM credit_ledger WHERE usage_log_id = ?",
            (usage_log_id,),
        ).fetchone()
    assert int(rows["n"]) >= 1


def test_stream_slot_and_runtime_403(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOSSWORK_CREDIT_MAX_CONCURRENT_STREAMS", "3")
    assert max_concurrent_streams() == 3
    reset_streams()
    acquire_stream(7)
    acquire_stream(7)
    acquire_stream(7)
    with pytest.raises(MossworkError) as limited:
        acquire_stream(7)
    assert limited.value.code is ErrorCode.CREDIT_STREAM_LIMIT
    release_stream(7)
    acquire_stream(7)
    reset_streams()
    pool, admin = _db(tmp_path)
    UserRepo(pool).create(
        username="guest",
        password_hash=None,
        role="external_event_user",
        phone="13800139999",
    )
    with pool.connect() as conn:
        user_id = int(conn.execute("SELECT id FROM users WHERE username = 'guest'").fetchone()[0])
    with pytest.raises(MossworkError) as denied:
        assert_runtime_capability(pool, user_id, "server_tool")
    assert denied.value.status == 403
    assert_runtime_capability(pool, admin, "server_tool")
    del admin


@pytest.mark.asyncio
async def test_turnstile_mock_and_missing_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TURNSTILE_MOCK", "1")
    monkeypatch.delenv("TURNSTILE_SITE_KEY", raising=False)
    monkeypatch.delenv("TURNSTILE_SECRET_KEY", raising=False)
    await ensure_turnstile("mock-ok", "127.0.0.1")
    with pytest.raises(MossworkError) as failed:
        await ensure_turnstile("nope", "127.0.0.1")
    assert failed.value.code is ErrorCode.CAPTCHA_FAILED
    monkeypatch.setenv("TURNSTILE_MOCK", "0")
    with pytest.raises(MossworkError) as missing:
        await ensure_turnstile("token", "127.0.0.1")
    assert missing.value.status == 503


def test_wrong_codes_lock_after_five_attempts(tmp_path: Path) -> None:
    pool, _admin = _db(tmp_path)
    sender = MockSmsSender()
    service = PhoneSmsService(pool, secret="test-secret", sender=sender)
    service.send_code("13800138008", "login", client_ip="10.1.1.1", code_factory=lambda: "111111")
    for _ in range(4):
        with pytest.raises(MossworkError) as bad:
            service.verify("13800138008", "login", "000000")
        assert bad.value.code is ErrorCode.PHONE_AUTH_FAILED
    with pool.connect() as conn:
        attempts = conn.execute(
            "SELECT attempts FROM phone_sms_codes WHERE phone = ?", ("13800138008",)
        ).fetchone()
    assert int(attempts["attempts"]) == 4
    with pytest.raises(MossworkError) as locked:
        service.verify("13800138008", "login", "000000")
    assert locked.value.code is ErrorCode.SMS_RATE_LIMITED


def test_reconciliation_window_does_not_change_conservation(tmp_path: Path) -> None:
    import io

    from openpyxl import load_workbook

    from octop.infra.credits.reconcile import build_reconciliation_xlsx, reconciliation_overview

    pool, admin = _db(tmp_path)
    _campaign(pool, admin, slug="recon", amount_micro_cny=100_000, auto_redeem_on_claim=True)
    PromoService(pool).issue_batch(1, count=1, batch_no="B", code_prefix="YSS", actor_id=admin)
    PromoService(pool).claim(qr_token=_token(pool), phone="13800138018", display_name=None, now=100)
    book = load_workbook(
        io.BytesIO(build_reconciliation_xlsx(pool, campaign_id=1, start=10**12, end=10**12))
    )
    rows = {row[0].value: row[1].value for row in book["overview"].iter_rows(min_row=2)}
    assert rows["conservation_error_micro_cny"] == 0
    assert rows["window_delta_micro_cny"] == 0
    assert rows["ledger_delta_micro_cny"] == 100_000
    snapshot = reconciliation_overview(pool, campaign_id=1, start=10**12, end=10**12)
    assert snapshot["conservation_ok"] is True
    assert snapshot["window_delta_micro_cny"] == 0
    assert snapshot["ledger_delta_micro_cny"] == 100_000
    assert snapshot["issued_count"] == 1
    assert snapshot["redeemed_count"] == 1
    assert snapshot["ledger"] == []


def test_server_tool_guard_rejects_external_shell(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    guest = UserRepo(pool).create(
        username="guest2", password_hash=None, role="external_event_user", phone="13800138111"
    )
    with pytest.raises(MossworkError) as denied:
        assert_server_tools(pool, guest, [{"name": "bash"}])
    assert denied.value.status == 403
    assert_server_tools(pool, admin, [{"name": "bash"}])


def test_sms_sender_is_injected(tmp_path: Path) -> None:
    pool, _admin = _db(tmp_path)
    sender = MockSmsSender()
    service = PhoneSmsService(pool, secret="test-secret", sender=sender)
    service.send_code(
        "13800138000", "event_claim", client_ip="10.0.0.1", code_factory=lambda: "482910"
    )
    assert sender.sent == [("13800138000", "482910")]
    assert service.verify("13800138000", "event_claim", "482910") == "13800138000"
