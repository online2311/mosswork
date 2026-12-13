"""FEFO credit grants, usage pricing, and ledger writes.

Amounts are integer micro-CNY (1 CNY = 1_000_000 micro-CNY). Token prices are
micro-CNY per 1,000,000 tokens and round up to 1 micro-CNY. Refs that start
with ``plugin:`` store a per-call price in ``input_micro_cny_per_1m`` and are
not divided by 1_000_000.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from octop.infra.credits.policy import PAID_EXPIRES_AT, deduction_policy
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError

logger = logging.getLogger(__name__)

POLICY_CREDIT_BILLING = "credit_billing"
MIN_BALANCE_MICRO = 50_000
PLUGIN_PREFIX = "plugin:"

LedgerKind = Literal[
    "redeem",
    "consume",
    "expire",
    "adjust",
    "topup",
    "bonus",
    "refund",
    "debt",
    "debt_repay",
    "writeoff",
]
GrantSource = Literal[
    "voucher",
    "manual_adjust",
    "topup",
    "topup_bonus",
    "prepaid_card",
    "card_bonus",
    "compensation",
    "credit_line",
]
SOURCE_BUCKET = {
    "voucher": "promo",
    "manual_adjust": "comp",
    "compensation": "comp",
    "topup": "paid",
    "prepaid_card": "paid",
    "topup_bonus": "bonus",
    "card_bonus": "bonus",
    "credit_line": "credit",
}


def _cell(row: Any, name: str, default: Any = None) -> Any:
    keys = row.keys() if hasattr(row, "keys") else ()
    if name not in keys or row[name] is None:
        return default
    return row[name]


@dataclass(frozen=True)
class ModelPricingRow:
    id: int
    model_ref: str
    input_micro_cny_per_1m: int
    output_micro_cny_per_1m: int
    cache_read_micro_cny_per_1m: int
    cache_write_micro_cny_per_1m: int
    effective_from: int
    enabled: bool
    effective_to: int | None = None
    unit: str = "token_1m"
    unit_price_micro_cny: int | None = None
    hold_cap_micro_cny: int | None = None
    cost_input_micro_cny_per_1m: int | None = None
    cost_output_micro_cny_per_1m: int | None = None
    cost_cache_read_micro_cny_per_1m: int | None = None
    cost_cache_write_micro_cny_per_1m: int | None = None
    cost_unit_price_micro_cny: int | None = None
    legacy_voice: bool = False

    @classmethod
    def from_row(cls, row: Any, *, legacy_voice: bool = False) -> ModelPricingRow:
        return cls(
            id=int(row["id"]),
            model_ref=str(row["model_ref"]),
            input_micro_cny_per_1m=int(row["input_micro_cny_per_1m"]),
            output_micro_cny_per_1m=int(row["output_micro_cny_per_1m"]),
            cache_read_micro_cny_per_1m=int(row["cache_read_micro_cny_per_1m"]),
            cache_write_micro_cny_per_1m=int(row["cache_write_micro_cny_per_1m"]),
            effective_from=int(row["effective_from"]),
            enabled=bool(row["enabled"]),
            effective_to=_cell(row, "effective_to"),
            unit=str(_cell(row, "unit", "token_1m")),
            unit_price_micro_cny=_cell(row, "unit_price_micro_cny"),
            hold_cap_micro_cny=_cell(row, "hold_cap_micro_cny"),
            cost_input_micro_cny_per_1m=_cell(row, "cost_input_micro_cny_per_1m"),
            cost_output_micro_cny_per_1m=_cell(row, "cost_output_micro_cny_per_1m"),
            cost_cache_read_micro_cny_per_1m=_cell(row, "cost_cache_read_micro_cny_per_1m"),
            cost_cache_write_micro_cny_per_1m=_cell(row, "cost_cache_write_micro_cny_per_1m"),
            cost_unit_price_micro_cny=_cell(row, "cost_unit_price_micro_cny"),
            legacy_voice=legacy_voice,
        )


def for_update(dialect: str) -> str:
    return " FOR UPDATE" if dialect == "postgresql" else ""


def min_balance_micro() -> int:
    raw = os.environ.get("MOSSWORK_CREDIT_MIN_BALANCE_MICRO", str(MIN_BALANCE_MICRO))
    try:
        value = int(raw)
    except ValueError:
        return MIN_BALANCE_MICRO
    return value if value > 0 else MIN_BALANCE_MICRO


def adjust_allows_partial() -> bool:
    return os.environ.get("MOSSWORK_CREDIT_ADJUST_ALLOW_PARTIAL", "").strip() in {
        "1",
        "true",
        "yes",
    }


def cny_to_micro(value: Decimal | str | int | float) -> int:
    quantized = (Decimal(str(value)) * Decimal(1_000_000)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return int(quantized)


def format_cny(micro: int) -> str:
    sign = "-" if micro < 0 else ""
    whole = abs(int(micro))
    return f"{sign}{whole // 1_000_000}.{whole % 1_000_000 // 10_000:02d}"


def calculate_usage_micro_cny(
    *,
    uncached_input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    pricing: ModelPricingRow,
) -> int:
    if pricing.model_ref.startswith(PLUGIN_PREFIX) or pricing.unit in {"call", "image", "second"}:
        price = plugin_unit_micro(pricing)
        return price if price > 0 else 0
    numerator = (
        max(0, uncached_input_tokens) * pricing.input_micro_cny_per_1m
        + max(0, cache_read_tokens) * pricing.cache_read_micro_cny_per_1m
        + max(0, cache_write_tokens) * pricing.cache_write_micro_cny_per_1m
        + max(0, output_tokens) * pricing.output_micro_cny_per_1m
    )
    if numerator == 0:
        return 0
    return (numerator + 999_999) // 1_000_000


def plugin_unit_micro(pricing: ModelPricingRow) -> int:
    if pricing.unit_price_micro_cny is not None:
        return int(pricing.unit_price_micro_cny)
    return pricing.input_micro_cny_per_1m


def _pricing_alive(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"({prefix}effective_to IS NULL OR {prefix}effective_to > ?)"
        if alias
        else "(effective_to IS NULL OR effective_to > ?)"
    )


def credit_billing_enabled(conn: Any, user_id: int) -> bool:
    row = conn.execute(
        "SELECT enabled, value FROM user_policies WHERE user_id = ? AND name = ?",
        (user_id, POLICY_CREDIT_BILLING),
    ).fetchone()
    if row is None or not row["enabled"]:
        return False
    return str(row["value"]).strip() == "1"


def _pricing_row(conn: Any, model_ref: str, now: int) -> Any:
    return conn.execute(
        """
        SELECT * FROM model_pricing
        WHERE model_ref = ? AND enabled = 1 AND effective_from <= ?
          AND (effective_to IS NULL OR effective_to > ?)
        ORDER BY effective_from DESC, id DESC
        LIMIT 1
        """,
        (model_ref, now, now),
    ).fetchone()


def _like_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def lookup_pricing(conn: Any, model_ref: str, now: int) -> ModelPricingRow | None:
    """Match ``provider/model`` first, then the bare model id.

    Usage rows often store ``deepseek-flash`` while the price table stores
    ``deepseek/deepseek-flash``. Either form must find the same price.
    """
    ref = model_ref.strip()
    if not ref:
        return None
    exact = _pricing_row(conn, ref, now)
    if exact is not None:
        return ModelPricingRow.from_row(exact)
    bare = ref.rsplit("/", 1)[-1]
    if bare and bare != ref:
        exact_bare = _pricing_row(conn, bare, now)
        if exact_bare is not None:
            return ModelPricingRow.from_row(exact_bare)
    needle = bare or ref
    pattern = f"%/{_like_literal(needle)}"
    row = conn.execute(
        """
        SELECT * FROM model_pricing
        WHERE enabled = 1 AND effective_from <= ?
          AND (effective_to IS NULL OR effective_to > ?)
          AND model_ref LIKE ? ESCAPE '\\'
        ORDER BY length(model_ref) ASC, effective_from DESC, id DESC
        LIMIT 1
        """,
        (now, now, pattern),
    ).fetchone()
    if row is not None:
        return ModelPricingRow.from_row(row)
    if ref in {"plugin:asr", "plugin:tts"}:
        legacy = _pricing_row(conn, "plugin:voice", now)
        if legacy is not None:
            return ModelPricingRow.from_row(legacy, legacy_voice=True)
    return None


def _active_remaining(conn: Any, user_id: int) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(remaining_micro_cny), 0) AS total
        FROM credit_grants
        WHERE user_id = ? AND expired_at IS NULL AND remaining_micro_cny > 0
        """,
        (user_id,),
    ).fetchone()
    return int(row["total"])


def lock_account(conn: Any, user_id: int, now: int, dialect: str) -> Any:
    conn.execute(
        """
        INSERT INTO credit_accounts(user_id, created_at, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO NOTHING
        """,
        (user_id, now, now),
    )
    return conn.execute(
        f"SELECT * FROM credit_accounts WHERE user_id = ?{for_update(dialect)}",
        (user_id,),
    ).fetchone()


def account_debt(conn: Any, user_id: int) -> int:
    row = conn.execute(
        "SELECT debt_micro_cny FROM credit_accounts WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    return 0 if row is None else int(row["debt_micro_cny"])


def net_balance(conn: Any, user_id: int) -> int:
    return _active_remaining(conn, user_id) - account_debt(conn, user_id)


def _bucket_totals(conn: Any, user_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT bucket, COALESCE(SUM(remaining_micro_cny), 0) AS total, MIN(expires_at) AS expires_at
        FROM credit_grants
        WHERE user_id = ? AND expired_at IS NULL AND remaining_micro_cny > 0
        GROUP BY bucket
        ORDER BY bucket
        """,
        (user_id,),
    ).fetchall()
    totals = []
    for row in rows:
        expires_at = int(row["expires_at"]) if row["expires_at"] is not None else None
        totals.append(
            {
                "bucket": str(row["bucket"]),
                "remaining_micro_cny": int(row["total"]),
                "remaining_cny": format_cny(int(row["total"])),
                "expires_at": expires_at,
                "expires_label": "长期有效"
                if expires_at is not None and expires_at >= PAID_EXPIRES_AT
                else None,
            }
        )
    return totals


def spendable_micro(conn: Any, user_id: int) -> tuple[int, str, int, int]:
    """Return spendable balance, status, reserved, and debt."""
    account = conn.execute(
        "SELECT status, reserved_micro_cny, debt_micro_cny FROM credit_accounts WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    remaining = _active_remaining(conn, user_id)
    if account is None:
        return remaining, "active", 0, 0
    reserved = int(account["reserved_micro_cny"])
    debt = int(account["debt_micro_cny"])
    status = str(account["status"])
    if status != "active":
        return 0, status, reserved, debt
    return max(0, remaining - reserved - debt), status, reserved, debt


def expire_all_due(db: DatabasePool, now: int | None = None) -> int:
    """Zero every grant past its expiry and expire claimed vouchers past the campaign."""
    ts = now if now is not None else now_ts()
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT user_id FROM credit_grants
            WHERE expired_at IS NULL AND expires_at <= ? AND remaining_micro_cny > 0
            """,
            (ts,),
        ).fetchall()
    for row in rows:
        with db.transaction() as conn:
            expire_due_grants(conn, int(row["user_id"]), ts)
    vouchers = expire_lapsed_claimed_vouchers(db, ts)
    if vouchers:
        logger.info("expired %s claimed vouchers past campaign validity", vouchers)
    return len(rows)


def expire_lapsed_claimed_vouchers(db: DatabasePool, now: int) -> int:
    """Mark claimed vouchers expired once the campaign has ended or passed ends_at.

    Redeemed vouchers stay redeemed. Their wallet grants expire on their own clock.
    A paused campaign whose ends_at is still in the future keeps claimed cards.
    """
    with db.transaction() as conn:
        rows = conn.execute(
            """
            SELECT v.id
            FROM promo_vouchers v
            JOIN promo_campaigns c ON c.id = v.campaign_id
            WHERE v.status = 'claimed'
              AND (
                (c.ends_at IS NOT NULL AND c.ends_at < ?)
                OR c.status = 'ended'
              )
            """,
            (now,),
        ).fetchall()
        for row in rows:
            conn.execute(
                """
                UPDATE promo_vouchers
                SET status = 'expired'
                WHERE id = ? AND status = 'claimed'
                """,
                (int(row["id"]),),
            )
    return len(rows)


def expire_due_grants(conn: Any, user_id: int, now: int) -> None:
    rows = conn.execute(
        """
        SELECT id, campaign_id, remaining_micro_cny, bucket
        FROM credit_grants
        WHERE user_id = ? AND expired_at IS NULL AND expires_at <= ? AND remaining_micro_cny > 0
          AND bucket <> 'paid'
        ORDER BY expires_at ASC, id ASC
        """,
        (user_id, now),
    ).fetchall()
    for row in rows:
        updated = conn.execute(
            """
            UPDATE credit_grants
            SET remaining_micro_cny = 0, expired_at = ?
            WHERE id = ? AND expired_at IS NULL AND remaining_micro_cny > 0
            """,
            (now, int(row["id"])),
        )
        if updated.rowcount != 1:
            continue
        balance = net_balance(conn, user_id)
        conn.execute(
            """
            INSERT INTO credit_ledger(
              user_id, grant_id, campaign_id, usage_log_id, kind,
              delta_micro_cny, balance_after_micro_cny, model_ref, pricing_id,
              meta_json, created_at, bucket
            ) VALUES (?, ?, ?, NULL, 'expire', ?, ?, NULL, NULL, '{}', ?, ?)
            """,
            (
                user_id,
                int(row["id"]),
                row["campaign_id"],
                -int(row["remaining_micro_cny"]),
                balance,
                now,
                row["bucket"],
            ),
        )


def assert_credit_precheck(
    db: DatabasePool, user_id: int, *, model_ref: str | None, now: int | None = None
) -> None:
    """Balance floor and priced-model gate for accounts with credit billing on."""
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        if not credit_billing_enabled(conn, user_id):
            return
        expire_due_grants(conn, user_id, ts)
        available, status, _reserved, _debt = spendable_micro(conn, user_id)
        if status == "frozen":
            raise MossworkError(
                ErrorCode.CREDIT_ACCOUNT_FROZEN,
                "credit account frozen",
                details={"available_micro_cny": 0},
            )
        if available < min_balance_micro():
            raise MossworkError(
                ErrorCode.CREDIT_EXHAUSTED,
                "token credit exhausted",
                details={
                    "available_micro_cny": available,
                    "minimum_micro_cny": min_balance_micro(),
                },
            )
        if model_ref:
            pricing = lookup_pricing(conn, model_ref, ts)
            if pricing is None:
                raise MossworkError(
                    ErrorCode.MODEL_PRICING_MISSING,
                    "model pricing missing",
                    details={"model": model_ref},
                )


def _insert_ledger(
    conn: Any,
    *,
    user_id: int,
    grant_id: int | None,
    campaign_id: int | None,
    usage_log_id: int | None,
    kind: str,
    delta: int,
    balance_after: int,
    model_ref: str | None,
    pricing_id: int | None,
    meta: dict[str, Any],
    now: int,
    bucket: str | None = None,
    cost_micro_cny: int | None = None,
    hold_id: int | None = None,
    recharge_order_id: int | None = None,
    refund_id: int | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO credit_ledger(
          user_id, grant_id, campaign_id, usage_log_id, kind,
          delta_micro_cny, balance_after_micro_cny, model_ref, pricing_id,
          meta_json, created_at, bucket, cost_micro_cny, hold_id,
          recharge_order_id, refund_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            grant_id,
            campaign_id,
            usage_log_id,
            kind,
            delta,
            balance_after,
            model_ref,
            pricing_id,
            json.dumps(meta, ensure_ascii=False, sort_keys=True),
            now,
            bucket,
            cost_micro_cny,
            hold_id,
            recharge_order_id,
            refund_id,
        ),
    )
    if pricing_id is not None:
        conn.execute(
            "UPDATE model_pricing SET locked_at = COALESCE(locked_at, ?) WHERE id = ?",
            (now, pricing_id),
        )


def fefo_debit(
    conn: Any,
    *,
    user_id: int,
    amount: int,
    kind: Literal["consume", "adjust", "refund"],
    now: int,
    usage_log_id: int | None = None,
    model_ref: str | None = None,
    pricing_id: int | None = None,
    meta: dict[str, Any] | None = None,
    allow_partial: bool = False,
    dialect: str = "sqlite",
    hold_id: int | None = None,
    bucket: str | None = None,
    cost_micro_cny: int | None = None,
    recharge_order_id: int | None = None,
) -> int:
    """Debit ``amount`` micro-CNY. Non-paid buckets go first, then FEFO. Returns the amount taken."""
    if amount <= 0:
        return 0
    if usage_log_id is not None and hold_id is None:
        existing = conn.execute(
            "SELECT 1 FROM credit_ledger WHERE usage_log_id = ? LIMIT 1",
            (usage_log_id,),
        ).fetchone()
        if existing is not None:
            return 0
    policy = deduction_policy(conn)
    if policy == "fefo_all":
        order = "expires_at ASC, priority ASC, id ASC"
    elif policy == "paid_first":
        order = (
            "CASE WHEN bucket = 'paid' THEN 0 ELSE 1 END ASC, expires_at ASC, priority ASC, id ASC"
        )
    else:
        order = (
            "CASE WHEN bucket = 'paid' THEN 1 ELSE 0 END ASC, expires_at ASC, priority ASC, id ASC"
        )
    bucket_sql = ""
    params: list[Any] = [user_id, now]
    if bucket is not None:
        bucket_sql = " AND bucket = ?"
        params.append(bucket)
    if recharge_order_id is not None:
        bucket_sql += " AND recharge_order_id = ?"
        params.append(recharge_order_id)
    rows = conn.execute(
        f"""
        SELECT id, campaign_id, remaining_micro_cny, bucket
        FROM credit_grants
        WHERE user_id = ? AND expired_at IS NULL AND remaining_micro_cny > 0 AND expires_at > ?
        {bucket_sql}
        ORDER BY {order}{for_update(dialect)}
        """,
        params,
    ).fetchall()
    need = amount
    taken = 0
    parts: list[tuple[Any, int]] = []
    for row in rows:
        if need <= 0:
            break
        have = int(row["remaining_micro_cny"])
        piece = min(have, need)
        parts.append((row, piece))
        need -= piece
        taken += piece
    if need > 0 and kind == "adjust" and not allow_partial:
        raise MossworkError(
            ErrorCode.CREDIT_ADJUST_INSUFFICIENT,
            "insufficient credit to debit",
            status=409,
            details={"requested_micro_cny": amount, "available_micro_cny": taken},
        )
    overflow = need if kind == "consume" and need > 0 else 0
    base_meta = dict(meta or {})
    for index, (row, piece) in enumerate(parts):
        conn.execute(
            "UPDATE credit_grants SET remaining_micro_cny = remaining_micro_cny - ? WHERE id = ?",
            (piece, int(row["id"])),
        )
        entry_meta = dict(base_meta)
        if overflow and index == len(parts) - 1:
            entry_meta["overflow_micro_cny"] = overflow
        _insert_ledger(
            conn,
            user_id=user_id,
            grant_id=int(row["id"]),
            campaign_id=row["campaign_id"],
            usage_log_id=usage_log_id,
            kind=kind,
            delta=-piece,
            balance_after=net_balance(conn, user_id),
            model_ref=model_ref,
            pricing_id=pricing_id,
            meta=entry_meta,
            now=now,
            bucket=str(row["bucket"]) if row["bucket"] is not None else None,
            cost_micro_cny=cost_micro_cny if index == len(parts) - 1 else None,
            hold_id=hold_id,
        )
    if not parts and overflow:
        _insert_ledger(
            conn,
            user_id=user_id,
            grant_id=None,
            campaign_id=None,
            usage_log_id=usage_log_id,
            kind="consume",
            delta=0,
            balance_after=net_balance(conn, user_id),
            model_ref=model_ref,
            pricing_id=pricing_id,
            meta={**base_meta, "overflow_micro_cny": overflow},
            now=now,
            hold_id=hold_id,
        )
    if overflow and kind == "consume":
        _record_debt(
            conn,
            user_id=user_id,
            amount=overflow,
            now=now,
            hold_id=hold_id,
            model_ref=model_ref,
            pricing_id=pricing_id,
            meta=base_meta,
            dialect=dialect,
        )
    return taken


def _record_debt(
    conn: Any,
    *,
    user_id: int,
    amount: int,
    now: int,
    hold_id: int | None,
    model_ref: str | None,
    pricing_id: int | None,
    meta: dict[str, Any],
    dialect: str,
) -> None:
    if amount <= 0:
        return
    account = lock_account(conn, user_id, now, dialect)
    conn.execute(
        """
        UPDATE credit_accounts
        SET debt_micro_cny = debt_micro_cny + ?, updated_at = ?, version = version + 1
        WHERE user_id = ?
        """,
        (amount, now, user_id),
    )
    if int(account["auto_freeze_on_debt"]) == 1 and str(account["status"]) == "active":
        conn.execute(
            """
            UPDATE credit_accounts
            SET status = 'frozen', frozen_reason = ?, frozen_at = ?, updated_at = ?
            WHERE user_id = ? AND status = 'active'
            """,
            ("debt", now, now, user_id),
        )
    _insert_ledger(
        conn,
        user_id=user_id,
        grant_id=None,
        campaign_id=None,
        usage_log_id=None,
        kind="debt",
        delta=-amount,
        balance_after=net_balance(conn, user_id),
        model_ref=model_ref,
        pricing_id=pricing_id,
        meta=meta,
        now=now,
        hold_id=hold_id,
    )


def grant_credit(
    conn: Any,
    *,
    user_id: int,
    amount: int,
    expires_at: int,
    source: GrantSource,
    kind: str,
    now: int,
    campaign_id: int | None = None,
    voucher_id: int | None = None,
    meta: dict[str, Any] | None = None,
    bucket: str | None = None,
    refundable: int = 0,
    priority: int = 0,
    recharge_order_id: int | None = None,
    cost_basis_ppm: int = 1_000_000,
    dialect: str = "sqlite",
) -> int:
    if amount <= 0:
        raise MossworkError(ErrorCode.FORBIDDEN, "credit amount must be positive", status=400)
    chosen = bucket or SOURCE_BUCKET[source]
    if chosen == "paid":
        expires_at = PAID_EXPIRES_AT
        refundable = 1
    grant_id = conn.execute(
        """
        INSERT INTO credit_grants(
          user_id, campaign_id, voucher_id, source, initial_micro_cny,
          remaining_micro_cny, expires_at, expired_at, created_at,
          bucket, refundable, priority, recharge_order_id, cost_basis_ppm
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
        RETURNING id
        """,
        (
            user_id,
            campaign_id,
            voucher_id,
            source,
            amount,
            amount,
            expires_at,
            now,
            chosen,
            refundable,
            priority,
            recharge_order_id,
            cost_basis_ppm,
        ),
    ).fetchone()
    if grant_id is None:
        raise MossworkError(ErrorCode.INTERNAL_ERROR, "credit grant insert failed")
    new_id = int(grant_id["id"])
    _insert_ledger(
        conn,
        user_id=user_id,
        grant_id=new_id,
        campaign_id=campaign_id,
        usage_log_id=None,
        kind=kind,
        delta=amount,
        balance_after=net_balance(conn, user_id),
        model_ref=None,
        pricing_id=None,
        meta=meta or {},
        now=now,
        bucket=chosen,
        recharge_order_id=recharge_order_id,
    )
    _repay_debt_from_grant(
        conn,
        user_id=user_id,
        grant_id=new_id,
        now=now,
        dialect=dialect,
        meta=meta or {},
    )
    return new_id


def _repay_debt_from_grant(
    conn: Any,
    *,
    user_id: int,
    grant_id: int,
    now: int,
    dialect: str,
    meta: dict[str, Any],
) -> int:
    account = lock_account(conn, user_id, now, dialect)
    debt = int(account["debt_micro_cny"])
    if debt <= 0:
        return 0
    grant = conn.execute(
        "SELECT remaining_micro_cny, bucket, campaign_id FROM credit_grants WHERE id = ?",
        (grant_id,),
    ).fetchone()
    if grant is None:
        return 0
    repay = min(debt, int(grant["remaining_micro_cny"]))
    if repay <= 0:
        return 0
    before = debt
    conn.execute(
        "UPDATE credit_grants SET remaining_micro_cny = remaining_micro_cny - ? WHERE id = ?",
        (repay, grant_id),
    )
    conn.execute(
        """
        UPDATE credit_accounts
        SET debt_micro_cny = debt_micro_cny - ?, updated_at = ?, version = version + 1
        WHERE user_id = ?
        """,
        (repay, now, user_id),
    )
    if debt == repay and str(account["status"]) == "frozen" and account["frozen_reason"] == "debt":
        conn.execute(
            """
            UPDATE credit_accounts
            SET status = 'active', frozen_reason = NULL, frozen_at = NULL, updated_at = ?
            WHERE user_id = ?
            """,
            (now, user_id),
        )
    entry = {**meta, "debt_before": before, "debt_after": before - repay}
    _insert_ledger(
        conn,
        user_id=user_id,
        grant_id=grant_id,
        campaign_id=grant["campaign_id"],
        usage_log_id=None,
        kind="debt_repay",
        delta=-repay,
        balance_after=net_balance(conn, user_id),
        model_ref=None,
        pricing_id=None,
        meta=entry,
        now=now,
        bucket=str(grant["bucket"]),
    )
    _insert_ledger(
        conn,
        user_id=user_id,
        grant_id=None,
        campaign_id=None,
        usage_log_id=None,
        kind="debt_repay",
        delta=repay,
        balance_after=net_balance(conn, user_id),
        model_ref=None,
        pricing_id=None,
        meta=entry,
        now=now,
    )
    return repay


def _cost_micro(
    *,
    uncached_input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    pricing: ModelPricingRow,
) -> int | None:
    if (
        pricing.cost_input_micro_cny_per_1m is None
        or pricing.cost_output_micro_cny_per_1m is None
        or pricing.cost_cache_read_micro_cny_per_1m is None
        or pricing.cost_cache_write_micro_cny_per_1m is None
    ):
        return None
    cost_pricing = ModelPricingRow(
        id=pricing.id,
        model_ref=pricing.model_ref,
        input_micro_cny_per_1m=pricing.cost_input_micro_cny_per_1m,
        output_micro_cny_per_1m=pricing.cost_output_micro_cny_per_1m,
        cache_read_micro_cny_per_1m=pricing.cost_cache_read_micro_cny_per_1m,
        cache_write_micro_cny_per_1m=pricing.cost_cache_write_micro_cny_per_1m,
        effective_from=pricing.effective_from,
        enabled=pricing.enabled,
        unit=pricing.unit,
        unit_price_micro_cny=pricing.unit_price_micro_cny,
    )
    return calculate_usage_micro_cny(
        uncached_input_tokens=uncached_input_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        output_tokens=output_tokens,
        pricing=cost_pricing,
    )


def _mark_shadow(
    conn: Any,
    *,
    usage_log_id: int,
    model_ref: str,
    now: int,
    uncached_input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
) -> None:
    pricing = lookup_pricing(conn, model_ref, now)
    sell = 0
    cost = None
    pricing_id = None
    if pricing is not None:
        pricing_id = pricing.id
        sell = calculate_usage_micro_cny(
            uncached_input_tokens=uncached_input_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            output_tokens=output_tokens,
            pricing=pricing,
        )
        cost = _cost_micro(
            uncached_input_tokens=uncached_input_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            output_tokens=output_tokens,
            pricing=pricing,
        )
    conn.execute(
        """
        UPDATE usage_log
        SET billing_status = 'shadow', sell_micro_cny = ?, cost_micro_cny = ?, pricing_id = ?
        WHERE id = ?
        """,
        (sell, cost, pricing_id, usage_log_id),
    )


def settle_usage(
    db: DatabasePool,
    *,
    usage_log_id: int,
    user_id: int,
    model_ref: str,
    uncached_input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    now: int | None = None,
) -> int:
    """Price one usage row and debit FEFO grants. Returns micro-CNY charged."""
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        if not credit_billing_enabled(conn, user_id):
            _mark_shadow(
                conn,
                usage_log_id=usage_log_id,
                model_ref=model_ref,
                now=ts,
                uncached_input_tokens=uncached_input_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                output_tokens=output_tokens,
            )
            return 0
        if conn.execute(
            "SELECT 1 FROM credit_ledger WHERE usage_log_id = ? AND kind = 'consume' LIMIT 1",
            (usage_log_id,),
        ).fetchone():
            return 0
        lock_account(conn, user_id, ts, db.dialect)
        expire_due_grants(conn, user_id, ts)
        pricing = lookup_pricing(conn, model_ref, ts)
        if pricing is None:
            raise MossworkError(
                ErrorCode.MODEL_PRICING_MISSING,
                "model pricing missing",
                details={"model": model_ref},
            )
        cost = calculate_usage_micro_cny(
            uncached_input_tokens=uncached_input_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            output_tokens=output_tokens,
            pricing=pricing,
        )
        if cost <= 0:
            conn.execute(
                "UPDATE usage_log SET billing_status = 'settled', sell_micro_cny = 0, pricing_id = ? WHERE id = ?",
                (pricing.id, usage_log_id),
            )
            return 0
        charged = fefo_debit(
            conn,
            user_id=user_id,
            amount=cost,
            kind="consume",
            now=ts,
            usage_log_id=usage_log_id,
            model_ref=model_ref,
            pricing_id=pricing.id,
            allow_partial=True,
            dialect=db.dialect,
            cost_micro_cny=_cost_micro(
                uncached_input_tokens=uncached_input_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                output_tokens=output_tokens,
                pricing=pricing,
            ),
        )
        conn.execute(
            """
            UPDATE usage_log
            SET billing_status = 'settled', sell_micro_cny = ?, pricing_id = ?
            WHERE id = ?
            """,
            (charged, pricing.id, usage_log_id),
        )
        return charged


def settle_plugin_call(
    db: DatabasePool, *, user_id: int, plugin: str, now: int | None = None
) -> int:
    ref = plugin if plugin.startswith(PLUGIN_PREFIX) else f"{PLUGIN_PREFIX}{plugin}"
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        if not credit_billing_enabled(conn, user_id):
            return 0
        pricing = lookup_pricing(conn, ref, ts)
        price = 0 if pricing is None else plugin_unit_micro(pricing)
        if pricing is None or price <= 0:
            return 0
        lock_account(conn, user_id, ts, db.dialect)
        expire_due_grants(conn, user_id, ts)
        available, status, _reserved, _debt = spendable_micro(conn, user_id)
        if status == "frozen":
            raise MossworkError(ErrorCode.CREDIT_ACCOUNT_FROZEN, "credit account frozen")
        if available < price:
            code = (
                ErrorCode.CREDIT_EXHAUSTED
                if available < min_balance_micro()
                else ErrorCode.CREDIT_HOLD_INSUFFICIENT
            )
            raise MossworkError(
                code,
                "token credit exhausted",
                details={"required_micro_cny": price, "available_micro_cny": available},
            )
        conn.execute(
            f"""
            SELECT id FROM credit_grants
            WHERE user_id = ? AND expired_at IS NULL AND remaining_micro_cny > 0
            {for_update(db.dialect)}
            """,
            (user_id,),
        ).fetchall()
        fefo_debit(
            conn,
            user_id=user_id,
            amount=price,
            kind="consume",
            now=ts,
            model_ref=ref,
            pricing_id=pricing.id,
            meta={"plugin": plugin, "per_call": True},
            allow_partial=False,
            dialect=db.dialect,
        )
        return price


def manual_adjust(
    db: DatabasePool,
    *,
    user_id: int,
    delta_micro: int,
    valid_days: int,
    reason: str,
    actor: str,
    now: int | None = None,
    bucket: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, int]:
    ts = now if now is not None else now_ts()
    if bucket == "paid":
        raise MossworkError(
            ErrorCode.ADJUST_BUCKET_FORBIDDEN,
            "paid balance must be created by a recharge order",
            status=400,
        )
    if delta_micro == 0:
        raise MossworkError(
            ErrorCode.CREDIT_ADJUST_ZERO, "adjustment amount must not be zero", status=400
        )
    with db.transaction() as conn:
        if idempotency_key:
            prior = _adjust_replay(conn, user_id, idempotency_key, delta_micro)
            if prior is not None:
                return prior
        user = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if user is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "user not found")
        expire_due_grants(conn, user_id, ts)
        if delta_micro > 0:
            if valid_days <= 0:
                raise MossworkError(
                    ErrorCode.CREDIT_ADJUST_VALID_DAYS,
                    "valid days must be a positive integer",
                    status=400,
                )
            grant_credit(
                conn,
                user_id=user_id,
                amount=delta_micro,
                expires_at=ts + valid_days * 86400,
                source="manual_adjust",
                kind="adjust",
                now=ts,
                meta={"reason": reason, "actor": actor},
                bucket=bucket or "comp",
                dialect=db.dialect,
            )
            applied = delta_micro
        else:
            applied = fefo_debit(
                conn,
                user_id=user_id,
                amount=-delta_micro,
                kind="adjust",
                now=ts,
                meta={"reason": reason, "actor": actor, "legacy_order": bucket is None},
                allow_partial=adjust_allows_partial(),
                dialect=db.dialect,
                bucket=bucket,
            )
            applied = -applied
        conn.execute(
            "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
            (
                ts,
                actor,
                "credits.adjust",
                str(user_id),
                json.dumps(
                    {
                        "delta_micro_cny": applied,
                        "reason": reason,
                        "idempotency_key": idempotency_key,
                        "bucket": bucket or "comp",
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        available, _status, _reserved, _debt = spendable_micro(conn, user_id)
        return {
            "applied_micro_cny": applied,
            "available_micro_cny": available,
        }


def _adjust_replay(conn: Any, user_id: int, key: str, delta_micro: int) -> dict[str, int] | None:
    rows = conn.execute(
        """
        SELECT payload FROM audit_log
        WHERE action = 'credits.adjust' AND target = ?
        ORDER BY ts DESC
        LIMIT 30
        """,
        (str(user_id),),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except json.JSONDecodeError:
            continue
        if payload.get("idempotency_key") != key:
            continue
        if int(payload.get("delta_micro_cny") or 0) != delta_micro:
            raise MossworkError(
                ErrorCode.IDEMPOTENCY_CONFLICT,
                "idempotency key was used with different parameters",
                status=409,
            )
        available, _status, _reserved, _debt = spendable_micro(conn, user_id)
        return {"applied_micro_cny": delta_micro, "available_micro_cny": available}
    return None


def wallet_summary(db: DatabasePool, user_id: int, now: int | None = None) -> dict[str, Any]:
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        enabled = credit_billing_enabled(conn, user_id)
        expire_due_grants(conn, user_id, ts)
        total_remaining = _active_remaining(conn, user_id)
        available, status, reserved, debt = spendable_micro(conn, user_id)
        granted = conn.execute(
            """
            SELECT COALESCE(SUM(delta_micro_cny), 0) AS total
            FROM credit_ledger
            WHERE user_id = ? AND delta_micro_cny > 0 AND kind IN ('redeem', 'adjust')
            """,
            (user_id,),
        ).fetchone()
        consumed = conn.execute(
            """
            SELECT COALESCE(SUM(-delta_micro_cny), 0) AS total
            FROM credit_ledger
            WHERE user_id = ? AND kind = 'consume' AND delta_micro_cny < 0
            """,
            (user_id,),
        ).fetchone()
        grants = conn.execute(
            """
            SELECT id, remaining_micro_cny, expires_at, source, campaign_id, bucket
            FROM credit_grants
            WHERE user_id = ? AND expired_at IS NULL AND remaining_micro_cny > 0
            ORDER BY expires_at ASC, id ASC
            """,
            (user_id,),
        ).fetchall()
        pending = conn.execute(
            """
            SELECT v.voucher_code, c.name, c.amount_micro_cny
            FROM promo_vouchers v
            JOIN promo_campaigns c ON c.id = v.campaign_id
            WHERE v.claimed_by_user_id = ? AND v.status = 'claimed'
            ORDER BY v.claimed_at DESC, v.id DESC
            """,
            (user_id,),
        ).fetchall()
        buckets = _bucket_totals(conn, user_id)
        threshold = conn.execute(
            "SELECT low_balance_threshold_micro_cny FROM credit_accounts WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        raw_threshold = None if threshold is None else threshold["low_balance_threshold_micro_cny"]
        low_balance_alert = raw_threshold is not None and available < int(raw_threshold)
    return {
        "billing_enabled": enabled,
        "available_micro_cny": available,
        "available_cny": format_cny(available),
        "total_remaining_micro_cny": total_remaining,
        "reserved_micro_cny": reserved,
        "debt_micro_cny": debt,
        "account_status": status,
        "low_balance_alert": low_balance_alert,
        "buckets": buckets,
        "total_granted_cny": format_cny(int(granted["total"])),
        "total_consumed_cny": format_cny(int(consumed["total"])),
        "pending_vouchers": [
            {
                "voucher_code": str(row["voucher_code"]),
                "campaign_name": str(row["name"]),
                "amount_cny": format_cny(int(row["amount_micro_cny"])),
            }
            for row in pending
        ],
        "active_grants": [
            {
                "id": int(row["id"]),
                "remaining_cny": format_cny(int(row["remaining_micro_cny"])),
                "remaining_micro_cny": int(row["remaining_micro_cny"]),
                "expires_at": int(row["expires_at"]),
                "source": str(row["source"]),
                "bucket": str(row["bucket"]) if row["bucket"] is not None else "promo",
                "expires_label": (
                    "长期有效" if int(row["expires_at"]) >= PAID_EXPIRES_AT else None
                ),
            }
            for row in grants
        ],
    }


def upsert_pricing(
    db: DatabasePool,
    *,
    model_ref: str,
    input_micro: int,
    output_micro: int,
    cache_read_micro: int,
    cache_write_micro: int,
    effective_from: int,
    enabled: bool,
    actor_id: int,
    effective_to: int | None = None,
    cost_input_micro: int | None = None,
    cost_output_micro: int | None = None,
    cost_cache_read_micro: int | None = None,
    cost_cache_write_micro: int | None = None,
    unit: str = "token_1m",
    unit_price_micro: int | None = None,
    hold_cap_micro: int | None = None,
    currency_note: str | None = None,
    version_note: str | None = None,
    override_reason: str | None = None,
) -> dict[str, Any]:
    ts = now_ts()
    if model_ref == "plugin:voice":
        raise MossworkError(
            ErrorCode.PRICING_VERSION_LOCKED,
            "plugin:voice is split into plugin:asr and plugin:tts",
            status=409,
        )
    _reject_below_cost(
        sell=(input_micro, output_micro, cache_read_micro, cache_write_micro, unit_price_micro),
        cost=(
            cost_input_micro,
            cost_output_micro,
            cost_cache_read_micro,
            cost_cache_write_micro,
            None,
        ),
        override_reason=override_reason,
    )
    with db.transaction() as conn:
        current = conn.execute(
            """
            SELECT id, locked_at FROM model_pricing
            WHERE model_ref = ? AND effective_from = ?
            """,
            (model_ref, effective_from),
        ).fetchone()
        if current is not None and current["locked_at"] is not None:
            raise MossworkError(
                ErrorCode.PRICING_VERSION_LOCKED,
                "pricing version is locked",
                status=409,
            )
        if current is None:
            conn.execute(
                """
                UPDATE model_pricing
                SET effective_to = ?
                WHERE model_ref = ? AND effective_to IS NULL AND effective_from < ?
                """,
                (effective_from, model_ref, effective_from),
            )
        conn.execute(
            """
            INSERT INTO model_pricing(
              model_ref, input_micro_cny_per_1m, output_micro_cny_per_1m,
              cache_read_micro_cny_per_1m, cache_write_micro_cny_per_1m,
              effective_from, enabled, updated_by, created_at, updated_at,
              effective_to, cost_input_micro_cny_per_1m, cost_output_micro_cny_per_1m,
              cost_cache_read_micro_cny_per_1m, cost_cache_write_micro_cny_per_1m,
              unit, unit_price_micro_cny, hold_cap_micro_cny, currency_note, version_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(model_ref, effective_from) DO UPDATE SET
              input_micro_cny_per_1m = excluded.input_micro_cny_per_1m,
              output_micro_cny_per_1m = excluded.output_micro_cny_per_1m,
              cache_read_micro_cny_per_1m = excluded.cache_read_micro_cny_per_1m,
              cache_write_micro_cny_per_1m = excluded.cache_write_micro_cny_per_1m,
              enabled = excluded.enabled,
              updated_by = excluded.updated_by,
              updated_at = excluded.updated_at,
              effective_to = excluded.effective_to,
              cost_input_micro_cny_per_1m = excluded.cost_input_micro_cny_per_1m,
              cost_output_micro_cny_per_1m = excluded.cost_output_micro_cny_per_1m,
              cost_cache_read_micro_cny_per_1m = excluded.cost_cache_read_micro_cny_per_1m,
              cost_cache_write_micro_cny_per_1m = excluded.cost_cache_write_micro_cny_per_1m,
              unit = excluded.unit,
              unit_price_micro_cny = excluded.unit_price_micro_cny,
              hold_cap_micro_cny = excluded.hold_cap_micro_cny,
              currency_note = excluded.currency_note,
              version_note = excluded.version_note
            WHERE model_pricing.locked_at IS NULL
            """,
            (
                model_ref,
                input_micro,
                output_micro,
                cache_read_micro,
                cache_write_micro,
                effective_from,
                1 if enabled else 0,
                actor_id,
                ts,
                ts,
                effective_to,
                cost_input_micro,
                cost_output_micro,
                cost_cache_read_micro,
                cost_cache_write_micro,
                unit,
                unit_price_micro,
                hold_cap_micro,
                currency_note,
                version_note or override_reason,
            ),
        )
        if override_reason:
            conn.execute(
                "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
                (
                    ts,
                    str(actor_id),
                    "credits.pricing.override",
                    model_ref,
                    json.dumps({"reason": override_reason}, ensure_ascii=False),
                ),
            )
    return {"model_ref": model_ref, "effective_from": effective_from}


def _reject_below_cost(
    *,
    sell: tuple[int | None, ...],
    cost: tuple[int | None, ...],
    override_reason: str | None,
) -> None:
    for price, basis in zip(sell, cost, strict=False):
        if price is None or basis is None:
            continue
        if price < basis and not override_reason:
            raise MossworkError(
                ErrorCode.PRICING_BELOW_COST,
                "price is below cost",
                status=422,
            )


def list_pricing(db: DatabasePool) -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM model_pricing ORDER BY model_ref, effective_from DESC"
        ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "model_ref": str(row["model_ref"]),
            "input_cny_per_1m": format_cny(int(row["input_micro_cny_per_1m"])),
            "output_cny_per_1m": format_cny(int(row["output_micro_cny_per_1m"])),
            "cache_read_cny_per_1m": format_cny(int(row["cache_read_micro_cny_per_1m"])),
            "cache_write_cny_per_1m": format_cny(int(row["cache_write_micro_cny_per_1m"])),
            "input_micro_cny_per_1m": int(row["input_micro_cny_per_1m"]),
            "output_micro_cny_per_1m": int(row["output_micro_cny_per_1m"]),
            "cache_read_micro_cny_per_1m": int(row["cache_read_micro_cny_per_1m"]),
            "cache_write_micro_cny_per_1m": int(row["cache_write_micro_cny_per_1m"]),
            "effective_from": int(row["effective_from"]),
            "effective_to": _cell(row, "effective_to"),
            "enabled": bool(row["enabled"]),
            "per_call": str(row["model_ref"]).startswith(PLUGIN_PREFIX),
            "unit": str(_cell(row, "unit", "token_1m")),
            "locked_at": _cell(row, "locked_at"),
            "currency_note": _cell(row, "currency_note"),
            "version_note": _cell(row, "version_note"),
            "cost_input_cny_per_1m": format_cny(
                int(_cell(row, "cost_input_micro_cny_per_1m") or 0)
            ),
            "cost_output_cny_per_1m": format_cny(
                int(_cell(row, "cost_output_micro_cny_per_1m") or 0)
            ),
            "unit_price_cny": (
                None
                if _cell(row, "unit_price_micro_cny") is None
                else format_cny(int(_cell(row, "unit_price_micro_cny")))
            ),
            "cost_unit_price_cny": (
                None
                if _cell(row, "cost_unit_price_micro_cny") is None
                else format_cny(int(_cell(row, "cost_unit_price_micro_cny")))
            ),
            "hold_cap_cny": (
                None
                if _cell(row, "hold_cap_micro_cny") is None
                else format_cny(int(_cell(row, "hold_cap_micro_cny")))
            ),
        }
        for row in rows
    ]


def ledger_page(
    db: DatabasePool,
    user_id: int,
    *,
    page: int,
    page_size: int,
    kind: str,
    bucket: str | None = None,
    start: int | None = None,
    end: int | None = None,
) -> dict[str, Any]:
    where = "user_id = ?"
    params: list[Any] = [user_id]
    if start is not None:
        where += " AND created_at >= ?"
        params.append(start)
    if end is not None:
        where += " AND created_at < ?"
        params.append(end)
    if kind != "all":
        where += " AND kind = ?"
        params.append(kind)
    if bucket:
        where += " AND bucket = ?"
        params.append(bucket)
    offset = (page - 1) * page_size
    with db.connect() as conn:
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS n FROM credit_ledger WHERE {where}", params
            ).fetchone()["n"]
        )
        rows = conn.execute(
            f"""
            SELECT * FROM credit_ledger
            WHERE {where}
            ORDER BY created_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, page_size, offset),
        ).fetchall()
    return {
        "page": page,
        "page_size": page_size,
        "total": total,
        "items": [
            {
                "id": int(row["id"]),
                "kind": str(row["kind"]),
                "delta_micro_cny": int(row["delta_micro_cny"]),
                "delta_cny": format_cny(int(row["delta_micro_cny"])),
                "balance_after_cny": format_cny(int(row["balance_after_micro_cny"])),
                "model_ref": row["model_ref"],
                "meta": json.loads(row["meta_json"] or "{}"),
                "created_at": int(row["created_at"]),
            }
            for row in rows
        ],
    }
