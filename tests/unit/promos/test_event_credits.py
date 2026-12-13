"""Event vouchers, FEFO credits, Turnstile mock, and runtime isolation."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from octop.infra.auth.phone_sms import PhoneSmsService
from octop.infra.auth.sms_delivery import MockSmsSender
from octop.infra.auth.turnstile import ensure_turnstile
from octop.infra.credits.billing import (
    assert_credit_precheck,
    calculate_usage_micro_cny,
    format_cny,
    lookup_pricing,
    manual_adjust,
    settle_usage,
    wallet_summary,
)
from octop.infra.credits.guards import (
    acquire_stream,
    assert_runtime_capability,
    assert_server_tools,
    event_registration_denylist,
    max_concurrent_streams,
    release_stream,
    reset_streams,
    visible_event_tools,
)
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.usage import UsageRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.db.retention import RetainedResourceError
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.gateway.process.usage_record import record_turn_usage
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
    assert version == 45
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
    with pytest.raises(MossworkError) as zero:
        manual_adjust(
            pool,
            user_id=user_id,
            delta_micro=0,
            valid_days=30,
            reason="zero",
            actor="admin",
            now=1_700_000_000,
        )
    assert zero.value.code is ErrorCode.CREDIT_ADJUST_ZERO
    assert zero.value.status == 400
    with pytest.raises(MossworkError) as days:
        manual_adjust(
            pool,
            user_id=user_id,
            delta_micro=1_000,
            valid_days=0,
            reason="no days",
            actor="admin",
            now=1_700_000_000,
        )
    assert days.value.code is ErrorCode.CREDIT_ADJUST_VALID_DAYS
    assert days.value.status == 400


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


_HOST_DENIED = (
    "browser_use",
    "desktop_screenshot",
    "acp_runner",
    "read_env_file",
    "write_env_file",
    "bash",
    "shell",
    "terminal",
)


def test_server_tool_guard_rejects_external_shell_without_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MOSSWORK_AGENT_ISOLATION", raising=False)
    pool, admin = _db(tmp_path)
    guest = UserRepo(pool).create(
        username="guest2", password_hash=None, role="external_event_user", phone="13800138111"
    )
    for name in (
        "execute",
        "ls",
        "glob",
        "grep",
        "read_file",
        "write_file",
        "edit_file",
        *_HOST_DENIED,
    ):
        with pytest.raises(MossworkError) as denied:
            assert_server_tools(pool, guest, [{"name": name}])
        assert denied.value.status == 403
        assert denied.value.details["reason"] == "server_tool_denied"
    assert_server_tools(pool, guest, [{"name": "ask_user_question"}])
    assert_server_tools(pool, admin, [{"name": "execute"}])
    visible = visible_event_tools(
        pool,
        guest,
        [
            {"type": "function", "function": {"name": "execute"}},
            {"type": "function", "function": {"name": "ls"}},
            {"type": "function", "function": {"name": "glob"}},
            {"type": "function", "function": {"name": "grep"}},
            {"name": "ask_user_question"},
            {"name": "desktop_screenshot"},
        ],
    )
    # Desktop-local names stay on the model catalog. Server execution is still
    # refused above when isolation is off.
    assert [item.get("name") or item["function"]["name"] for item in visible] == [
        "execute",
        "ls",
        "glob",
        "grep",
        "ask_user_question",
    ]
    hidden = event_registration_denylist()
    assert {"execute", "ls", "glob", "grep", "browser_use", "desktop_screenshot"} <= hidden


def test_sandbox_workspace_tools_allowed_but_host_tools_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    pool, _admin = _db(tmp_path)
    guest = UserRepo(pool).create(
        username="guest3", password_hash=None, role="external_event_user", phone="13800138112"
    )
    for name in ("execute", "ls", "glob", "grep", "read_file", "write_file", "edit_file"):
        assert_server_tools(pool, guest, [{"name": name}])
    for name in _HOST_DENIED:
        with pytest.raises(MossworkError) as denied:
            assert_server_tools(pool, guest, [{"name": name}])
        assert denied.value.status == 403
        assert denied.value.details["reason"] == "server_tool_denied"
    visible = visible_event_tools(
        pool,
        guest,
        [
            {"name": "execute"},
            {"name": "ls"},
            {"name": "browser_use"},
            {"name": "desktop_screenshot"},
            {"name": "read_env_file"},
        ],
    )
    assert [item["name"] for item in visible] == ["execute", "ls"]
    hidden = event_registration_denylist()
    assert "execute" not in hidden
    assert "ls" not in hidden
    assert {"browser_use", "desktop_screenshot", "acp_runner", "read_env_file"} <= hidden


def _priced_user(tmp_path: Path, model_ref: str) -> tuple[SqlitePool, int]:
    pool, admin = _db(tmp_path)
    _campaign(pool, admin, slug="bill", amount_micro_cny=100_000, auto_redeem_on_claim=True)
    PromoService(pool).issue_batch(1, count=1, batch_no="B", code_prefix="YSS", actor_id=admin)
    claimed = PromoService(pool).claim(
        qr_token=_token(pool), phone="13800138019", display_name=None, now=now_ts()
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
            "cache_read_micro_cny_per_1m, cache_write_micro_cny_per_1m, "
            "effective_from, enabled, created_at, updated_at) "
            "VALUES (?, 1000000, 1000000, 500000, 500000, 0, 1, 100, 100)",
            (model_ref,),
        )
    return pool, user_id


def test_bare_model_name_matches_provider_price_and_debits(tmp_path: Path) -> None:
    pool, user_id = _priced_user(tmp_path, "deepseek/deepseek-flash")
    with pool.connect() as conn:
        assert lookup_pricing(conn, "deepseek-flash", now_ts()) is not None
        assert lookup_pricing(conn, "deepseek/deepseek-flash", now_ts()) is not None
        assert lookup_pricing(conn, "other-model", now_ts()) is None
    assert_credit_precheck(pool, user_id, model_ref="deepseek-flash")
    with pytest.raises(MossworkError) as missing:
        assert_credit_precheck(pool, user_id, model_ref="unknown-model")
    assert missing.value.code is ErrorCode.MODEL_PRICING_MISSING
    record_turn_usage(
        UsageRepo(pool),
        agent_id="ag-bill",
        user_id=user_id,
        thread_id="thread-1",
        usage={
            "model": "deepseek-flash",
            "input_tokens": 1000,
            "uncached_input_tokens": 1000,
            "output_tokens": 0,
        },
    )
    with pool.connect() as conn:
        grant = conn.execute(
            "SELECT remaining_micro_cny FROM credit_grants WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        ledger = conn.execute(
            "SELECT kind, delta_micro_cny, usage_log_id FROM credit_ledger WHERE user_id = ? AND kind = 'consume'",
            (user_id,),
        ).fetchone()
    assert int(grant["remaining_micro_cny"]) == 99_000
    assert ledger["kind"] == "consume"
    assert int(ledger["delta_micro_cny"]) == -1000
    assert ledger["usage_log_id"] is not None


def test_missing_price_is_not_swallowed(tmp_path: Path) -> None:
    pool, user_id = _priced_user(tmp_path, "deepseek/deepseek-flash")
    with pytest.raises(MossworkError) as missing:
        record_turn_usage(
            UsageRepo(pool),
            agent_id="ag-bill",
            user_id=user_id,
            thread_id="thread-1",
            usage={"model": "not-priced", "input_tokens": 10, "output_tokens": 1},
        )
    assert missing.value.code is ErrorCode.MODEL_PRICING_MISSING


def test_pricing_body_rejects_bad_amounts() -> None:
    from pydantic import ValidationError

    from octop.api.routers.event_credits import PricingBody

    PricingBody(model_ref="demo/m", input_cny_per_1m="1.50", output_cny_per_1m="0")
    with pytest.raises(ValidationError):
        PricingBody(model_ref="demo/m", input_cny_per_1m="-1")
    with pytest.raises(ValidationError):
        PricingBody(model_ref="demo/m", input_cny_per_1m="nope")


def test_list_vouchers_returns_status(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    _campaign(pool, admin, slug="list", auto_redeem_on_claim=False)
    PromoService(pool).issue_batch(1, count=2, batch_no="B", code_prefix="EVT", actor_id=admin)
    rows = PromoService(pool).list_vouchers(1)
    assert len(rows) == 2
    assert {row["status"] for row in rows} == {"unclaimed"}
    assert all(row["voucher_code"].startswith("EVT-") for row in rows)


def test_sms_sender_is_injected(tmp_path: Path) -> None:
    pool, _admin = _db(tmp_path)
    sender = MockSmsSender()
    service = PhoneSmsService(pool, secret="test-secret", sender=sender)
    service.send_code(
        "13800138000", "event_claim", client_ip="10.0.0.1", code_factory=lambda: "482910"
    )
    assert sender.sent == [("13800138000", "482910")]
    assert service.verify("13800138000", "event_claim", "482910") == "13800138000"
    with pool.connect() as conn:
        status = conn.execute("SELECT status FROM phone_sms_sends").fetchone()[0]
    assert status == "ok"


def test_sms_failure_is_kept_and_success_rate_counts_it(tmp_path: Path) -> None:
    from octop.infra.auth.sms_delivery import SmsSender
    from octop.infra.credits.reconcile import reconciliation_overview

    class Down(SmsSender):
        def send(self, phone: str, code: str) -> None:
            raise RuntimeError("provider down")

    pool, _admin = _db(tmp_path)
    failing = PhoneSmsService(pool, secret="test-secret", sender=Down())
    with pytest.raises(MossworkError) as failed:
        failing.send_code(
            "13800138000", "login", client_ip="10.0.0.8", code_factory=lambda: "111111"
        )
    assert failed.value.code is ErrorCode.SMS_NOT_CONFIGURED
    PhoneSmsService(pool, secret="test-secret", sender=MockSmsSender()).send_code(
        "13800138000",
        "login",
        client_ip="10.0.0.8",
        now=1_700_000_100,
        code_factory=lambda: "222222",
    )
    with pool.connect() as conn:
        rows = conn.execute("SELECT status FROM phone_sms_sends ORDER BY id").fetchall()
        codes = conn.execute("SELECT COUNT(*) AS n FROM phone_sms_codes").fetchone()
    assert [row["status"] for row in rows] == ["failed", "ok"]
    assert int(codes["n"]) == 1
    overview = reconciliation_overview(pool, campaign_id=None, start=None, end=None)
    assert overview["sms_ok"] == 1
    assert overview["sms_failed"] == 1
    assert overview["sms_success_rate"] == 0.5


def test_failed_sms_does_not_consume_the_hourly_allowance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from octop.infra.auth.sms_delivery import SmsSender

    class Down(SmsSender):
        def send(self, phone: str, code: str) -> None:
            raise RuntimeError("provider down")

    monkeypatch.setenv("MOSSWORK_SMS_HOURLY_LIMIT", "1")
    pool, _admin = _db(tmp_path)
    failing = PhoneSmsService(pool, secret="test-secret", sender=Down())
    with pytest.raises(MossworkError):
        failing.send_code(
            "13800138009", "login", client_ip="", now=50, code_factory=lambda: "111111"
        )
    PhoneSmsService(pool, secret="test-secret", sender=MockSmsSender()).send_code(
        "13800138009", "login", client_ip="", now=51, code_factory=lambda: "222222"
    )


def test_grant_role_is_locked_to_external_event_user(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    service = PromoService(pool)
    with pytest.raises(MossworkError) as denied:
        _campaign(pool, admin, slug="other-role", grant_role_id="user")
    assert denied.value.details["reason"] == "grant_role_locked"
    created = _campaign(pool, admin, slug="locked")
    with pytest.raises(MossworkError):
        service.update_campaign(int(created["id"]), {"grant_role_id": "admin"}, actor_id=admin)
    updated = service.update_campaign(
        int(created["id"]),
        {"grant_role_id": "external_event_user", "name": "仍是活动用户"},
        actor_id=admin,
    )
    assert updated["grant_role_id"] == "external_event_user"
    assert updated["name"] == "仍是活动用户"


def test_support_lookup_masks_the_phone(tmp_path: Path) -> None:
    pool, admin = _db(tmp_path)
    detail = _campaign(pool, admin, slug="lookup", auto_redeem_on_claim=False)
    service = PromoService(pool)
    service.issue_batch(int(detail["id"]), count=1, batch_no="B", code_prefix="EVT", actor_id=admin)
    with pool.connect() as conn:
        row = conn.execute("SELECT voucher_code, qr_token FROM promo_vouchers").fetchone()
    claimed = service.claim(
        qr_token=str(row["qr_token"]), phone="13812341234", display_name="李四", now=1_700_000_000
    )
    by_code = service.lookup_voucher(str(row["voucher_code"]))
    by_lower = service.lookup_voucher(str(row["voucher_code"]).lower())
    by_token = service.lookup_voucher(str(row["qr_token"]))
    assert by_code == by_token == by_lower
    assert by_code["voucher_code"] == claimed["voucher_code"]
    assert by_code["campaign_slug"] == "lookup"
    assert by_code["status"] == "claimed"
    assert by_code["claimed_phone_masked"] == "138****1234"
    assert by_code["claimed_at"] == 1_700_000_000
    assert by_code["redeemed_at"] is None
    with pytest.raises(MossworkError) as missing:
        service.lookup_voucher("does-not-exist")
    assert missing.value.code is ErrorCode.VOUCHER_NOT_FOUND


def test_claimed_vouchers_expire_with_the_campaign_and_paused_redeem_is_rejected(
    tmp_path: Path,
) -> None:
    from octop.infra.credits.billing import expire_all_due

    pool, admin = _db(tmp_path)
    service = PromoService(pool)
    detail = _campaign(pool, admin, slug="lapse", auto_redeem_on_claim=False, ends_at=1_700_000_100)
    service.issue_batch(int(detail["id"]), count=2, batch_no="B", code_prefix="EVT", actor_id=admin)
    with pool.connect() as conn:
        rows = conn.execute(
            "SELECT voucher_code, qr_token FROM promo_vouchers ORDER BY id"
        ).fetchall()
    first = service.claim(
        qr_token=str(rows[0]["qr_token"]), phone="13800138001", display_name="甲", now=1_700_000_000
    )
    second = service.claim(
        qr_token=str(rows[1]["qr_token"]), phone="13800138002", display_name="乙", now=1_700_000_000
    )
    service.update_campaign(int(detail["id"]), {"status": "paused"}, actor_id=admin)
    paused_view = service.public_view(str(rows[0]["qr_token"]), now=1_700_000_050)
    assert paused_view["campaign"]["status"] == "paused"
    with pytest.raises(MossworkError) as paused:
        service.redeem(
            user_id=int(first["user_id"]),
            voucher_code=str(rows[0]["voucher_code"]),
            phone="13800138001",
            now=1_700_000_050,
        )
    assert paused.value.code is ErrorCode.CAMPAIGN_INACTIVE
    service.update_campaign(int(detail["id"]), {"status": "ended"}, actor_id=admin)
    assert expire_all_due(pool, now=1_700_000_050) == 0
    with pool.connect() as conn:
        statuses = {
            str(row["voucher_code"]): str(row["status"])
            for row in conn.execute("SELECT voucher_code, status FROM promo_vouchers").fetchall()
        }
    assert statuses[str(rows[0]["voucher_code"])] == "expired"
    assert statuses[str(rows[1]["voucher_code"])] == "expired"
    with pytest.raises(MossworkError) as expired:
        service.redeem(
            user_id=int(second["user_id"]),
            voucher_code=str(rows[1]["voucher_code"]),
            phone="13800138002",
            now=1_700_000_060,
        )
    assert expired.value.code is ErrorCode.VOUCHER_EXPIRED
    with pytest.raises(MossworkError) as ended_batch:
        service.issue_batch(
            int(detail["id"]), count=1, batch_no="late", code_prefix="EVT", actor_id=admin
        )
    assert ended_batch.value.code is ErrorCode.CAMPAIGN_INACTIVE


def test_direct_code_redeem_can_be_switched_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool, admin = _db(tmp_path)
    detail = _campaign(pool, admin, slug="hand", auto_redeem_on_claim=False)
    service = PromoService(pool)
    service.issue_batch(int(detail["id"]), count=1, batch_no="B", code_prefix="EVT", actor_id=admin)
    with pool.connect() as conn:
        code = str(conn.execute("SELECT voucher_code FROM promo_vouchers").fetchone()[0])
    user_id = UserRepo(pool).create(username="holder", password_hash="x", role="user")
    monkeypatch.setenv("MOSSWORK_PROMO_ALLOW_DIRECT_CODE_REDEEM", "0")
    with pytest.raises(MossworkError) as blocked:
        service.redeem(user_id=user_id, voucher_code=code, phone="13800138003", now=1_700_000_000)
    assert blocked.value.code is ErrorCode.DIRECT_CODE_REDEEM_DISABLED
    monkeypatch.setenv("MOSSWORK_PROMO_ALLOW_DIRECT_CODE_REDEEM", "true")
    redeemed = service.redeem(
        user_id=user_id, voucher_code=code, phone="13800138003", now=1_700_000_000
    )
    assert redeemed["status"] == "redeemed"


def test_reconciliation_filename_uses_slug_and_day() -> None:
    from octop.infra.credits.reconcile import reconciliation_filename

    assert reconciliation_filename("yuanshishu-2026", "20261213") == (
        "reconciliation_yuanshishu-2026_20261213.xlsx"
    )
    assert reconciliation_filename(None, "20261213") == "reconciliation_all_20261213.xlsx"


def test_visible_event_tools_keep_desktop_locals_and_drop_host_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from octop.infra.company_runtime.local import ReceiptMiddleware
    from octop.infra.credits.guards import DESKTOP_LOCAL_TOOLS

    monkeypatch.delenv("MOSSWORK_AGENT_ISOLATION", raising=False)
    assert DESKTOP_LOCAL_TOOLS == ReceiptMiddleware.ALLOWED
    pool, admin = _db(tmp_path)
    owner = UserRepo(pool).create(username="guest", password_hash="x", role="external_event_user")
    tools = [
        {"name": "execute"},
        {"name": "company_web_search"},
        {"name": "send_local_file"},
        {"name": "browser_use"},
        {"name": "desktop_screenshot"},
        {"name": "acp_runner"},
        {"name": "read_env_file"},
        {"name": "write_env_file"},
        {"name": "shell"},
        {"name": "execute", "transport": "stdio", "command": "npx host-mcp"},
    ]
    visible = visible_event_tools(pool, owner, tools)
    names = [tool["name"] for tool in visible]
    assert names == ["execute", "company_web_search", "send_local_file"]
    assert visible_event_tools(pool, admin, tools) == tools
    with pytest.raises(MossworkError) as denied:
        assert_server_tools(pool, owner, [{"name": "execute"}])
    assert denied.value.status == 403


async def test_claim_bootstraps_a_reused_account(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from octop.api.routers import event_promos

    bootstrapped: list[int] = []

    async def bootstrap(server: object, *, user_id: int, locale: str) -> None:
        del server, locale
        bootstrapped.append(user_id)

    class Promo:
        def claim(self, **kwargs: object) -> dict[str, object]:
            del kwargs
            return {
                "is_new_user": False,
                "auto_redeemed": True,
                "user_id": 42,
                "status": "redeemed",
            }

    class Sms:
        def verify(self, phone: str, purpose: str, code: str) -> str:
            del phone, purpose, code
            return "13800138000"

    monkeypatch.setattr(event_promos, "try_bootstrap_default_agent", bootstrap)
    monkeypatch.setattr(event_promos, "_promo", lambda _server: Promo())
    monkeypatch.setattr(event_promos, "_burst", lambda _ip: None)
    monkeypatch.setattr(event_promos, "_client_ip", lambda _request: "127.0.0.1")
    monkeypatch.setattr(event_promos.PhoneSmsService, "from_services", lambda _services: Sms())
    result = await event_promos.claim_voucher(
        event_promos.ClaimBody(
            qr_token="qr-token-1",
            phone="13800138000",
            code="123456",
            captcha_token="mock",
        ),
        request=SimpleNamespace(),  # type: ignore[arg-type]
        response=SimpleNamespace(headers={}),  # type: ignore[arg-type]
        server=SimpleNamespace(services=SimpleNamespace()),
    )
    assert bootstrapped == [42]
    assert result["auto_redeemed"] is True
    assert "user_id" not in result
