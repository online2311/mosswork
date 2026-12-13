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

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError

logger = logging.getLogger(__name__)

POLICY_CREDIT_BILLING = "credit_billing"
MIN_BALANCE_MICRO = 50_000
PLUGIN_PREFIX = "plugin:"

LedgerKind = Literal["redeem", "consume", "expire", "adjust"]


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

    @classmethod
    def from_row(cls, row: Any) -> ModelPricingRow:
        return cls(
            id=int(row["id"]),
            model_ref=str(row["model_ref"]),
            input_micro_cny_per_1m=int(row["input_micro_cny_per_1m"]),
            output_micro_cny_per_1m=int(row["output_micro_cny_per_1m"]),
            cache_read_micro_cny_per_1m=int(row["cache_read_micro_cny_per_1m"]),
            cache_write_micro_cny_per_1m=int(row["cache_write_micro_cny_per_1m"]),
            effective_from=int(row["effective_from"]),
            enabled=bool(row["enabled"]),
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
    if pricing.model_ref.startswith(PLUGIN_PREFIX):
        return pricing.input_micro_cny_per_1m if pricing.input_micro_cny_per_1m > 0 else 0
    numerator = (
        max(0, uncached_input_tokens) * pricing.input_micro_cny_per_1m
        + max(0, cache_read_tokens) * pricing.cache_read_micro_cny_per_1m
        + max(0, cache_write_tokens) * pricing.cache_write_micro_cny_per_1m
        + max(0, output_tokens) * pricing.output_micro_cny_per_1m
    )
    if numerator == 0:
        return 0
    return (numerator + 999_999) // 1_000_000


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
        ORDER BY effective_from DESC, id DESC
        LIMIT 1
        """,
        (model_ref, now),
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
          AND model_ref LIKE ? ESCAPE '\\'
        ORDER BY length(model_ref) ASC, effective_from DESC, id DESC
        LIMIT 1
        """,
        (now, pattern),
    ).fetchone()
    return ModelPricingRow.from_row(row) if row is not None else None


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
        SELECT id, campaign_id, remaining_micro_cny
        FROM credit_grants
        WHERE user_id = ? AND expired_at IS NULL AND expires_at <= ? AND remaining_micro_cny > 0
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
        balance = _active_remaining(conn, user_id)
        conn.execute(
            """
            INSERT INTO credit_ledger(
              user_id, grant_id, campaign_id, usage_log_id, kind,
              delta_micro_cny, balance_after_micro_cny, model_ref, pricing_id,
              meta_json, created_at
            ) VALUES (?, ?, ?, NULL, 'expire', ?, ?, NULL, NULL, '{}', ?)
            """,
            (
                user_id,
                int(row["id"]),
                row["campaign_id"],
                -int(row["remaining_micro_cny"]),
                balance,
                now,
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
        available = _active_remaining(conn, user_id)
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
) -> None:
    conn.execute(
        """
        INSERT INTO credit_ledger(
          user_id, grant_id, campaign_id, usage_log_id, kind,
          delta_micro_cny, balance_after_micro_cny, model_ref, pricing_id,
          meta_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        ),
    )


def fefo_debit(
    conn: Any,
    *,
    user_id: int,
    amount: int,
    kind: Literal["consume", "adjust"],
    now: int,
    usage_log_id: int | None = None,
    model_ref: str | None = None,
    pricing_id: int | None = None,
    meta: dict[str, Any] | None = None,
    allow_partial: bool = False,
    dialect: str = "sqlite",
) -> int:
    """Debit ``amount`` micro-CNY in expires_at, id order. Returns the amount taken."""
    if amount <= 0:
        return 0
    if usage_log_id is not None:
        existing = conn.execute(
            "SELECT 1 FROM credit_ledger WHERE usage_log_id = ? LIMIT 1",
            (usage_log_id,),
        ).fetchone()
        if existing is not None:
            return 0
    rows = conn.execute(
        f"""
        SELECT id, campaign_id, remaining_micro_cny
        FROM credit_grants
        WHERE user_id = ? AND expired_at IS NULL AND remaining_micro_cny > 0 AND expires_at > ?
        ORDER BY expires_at ASC, id ASC{for_update(dialect)}
        """,
        (user_id, now),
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
            balance_after=_active_remaining(conn, user_id),
            model_ref=model_ref,
            pricing_id=pricing_id,
            meta=entry_meta,
            now=now,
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
            balance_after=0,
            model_ref=model_ref,
            pricing_id=pricing_id,
            meta={**base_meta, "overflow_micro_cny": overflow},
            now=now,
        )
    return taken


def grant_credit(
    conn: Any,
    *,
    user_id: int,
    amount: int,
    expires_at: int,
    source: Literal["voucher", "manual_adjust"],
    kind: Literal["redeem", "adjust"],
    now: int,
    campaign_id: int | None = None,
    voucher_id: int | None = None,
    meta: dict[str, Any] | None = None,
) -> int:
    if amount <= 0:
        raise MossworkError(ErrorCode.FORBIDDEN, "credit amount must be positive", status=400)
    grant_id = conn.execute(
        """
        INSERT INTO credit_grants(
          user_id, campaign_id, voucher_id, source, initial_micro_cny,
          remaining_micro_cny, expires_at, expired_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
        RETURNING id
        """,
        (user_id, campaign_id, voucher_id, source, amount, amount, expires_at, now),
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
        balance_after=_active_remaining(conn, user_id),
        model_ref=None,
        pricing_id=None,
        meta=meta or {},
        now=now,
    )
    return new_id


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
            return 0
        if conn.execute(
            "SELECT 1 FROM credit_ledger WHERE usage_log_id = ? LIMIT 1",
            (usage_log_id,),
        ).fetchone():
            return 0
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
            return 0
        fefo_debit(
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
        )
        return cost


def settle_plugin_call(
    db: DatabasePool, *, user_id: int, plugin: str, now: int | None = None
) -> int:
    ref = plugin if plugin.startswith(PLUGIN_PREFIX) else f"{PLUGIN_PREFIX}{plugin}"
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        if not credit_billing_enabled(conn, user_id):
            return 0
        pricing = lookup_pricing(conn, ref, ts)
        if pricing is None or pricing.input_micro_cny_per_1m <= 0:
            return 0
        expire_due_grants(conn, user_id, ts)
        if _active_remaining(conn, user_id) < pricing.input_micro_cny_per_1m:
            raise MossworkError(ErrorCode.CREDIT_EXHAUSTED, "token credit exhausted")
        fefo_debit(
            conn,
            user_id=user_id,
            amount=pricing.input_micro_cny_per_1m,
            kind="consume",
            now=ts,
            model_ref=ref,
            pricing_id=pricing.id,
            meta={"plugin": plugin, "per_call": True},
            allow_partial=False,
            dialect=db.dialect,
        )
        return pricing.input_micro_cny_per_1m


def manual_adjust(
    db: DatabasePool,
    *,
    user_id: int,
    delta_micro: int,
    valid_days: int,
    reason: str,
    actor: str,
    now: int | None = None,
) -> dict[str, int]:
    ts = now if now is not None else now_ts()
    if delta_micro == 0:
        raise MossworkError(
            ErrorCode.CREDIT_ADJUST_ZERO, "adjustment amount must not be zero", status=400
        )
    with db.transaction() as conn:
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
            )
            applied = delta_micro
        else:
            applied = fefo_debit(
                conn,
                user_id=user_id,
                amount=-delta_micro,
                kind="adjust",
                now=ts,
                meta={"reason": reason, "actor": actor},
                allow_partial=adjust_allows_partial(),
                dialect=db.dialect,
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
                    {"delta_micro_cny": applied, "reason": reason},
                    ensure_ascii=False,
                ),
            ),
        )
        return {
            "applied_micro_cny": applied,
            "available_micro_cny": _active_remaining(conn, user_id),
        }


def wallet_summary(db: DatabasePool, user_id: int, now: int | None = None) -> dict[str, Any]:
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        enabled = credit_billing_enabled(conn, user_id)
        expire_due_grants(conn, user_id, ts)
        available = _active_remaining(conn, user_id)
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
            SELECT id, remaining_micro_cny, expires_at, source, campaign_id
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
    return {
        "billing_enabled": enabled,
        "available_micro_cny": available,
        "available_cny": format_cny(available),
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
) -> dict[str, Any]:
    ts = now_ts()
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO model_pricing(
              model_ref, input_micro_cny_per_1m, output_micro_cny_per_1m,
              cache_read_micro_cny_per_1m, cache_write_micro_cny_per_1m,
              effective_from, enabled, updated_by, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(model_ref, effective_from) DO UPDATE SET
              input_micro_cny_per_1m = excluded.input_micro_cny_per_1m,
              output_micro_cny_per_1m = excluded.output_micro_cny_per_1m,
              cache_read_micro_cny_per_1m = excluded.cache_read_micro_cny_per_1m,
              cache_write_micro_cny_per_1m = excluded.cache_write_micro_cny_per_1m,
              enabled = excluded.enabled,
              updated_by = excluded.updated_by,
              updated_at = excluded.updated_at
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
            ),
        )
    return {"model_ref": model_ref, "effective_from": effective_from}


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
            "effective_from": int(row["effective_from"]),
            "enabled": bool(row["enabled"]),
            "per_call": str(row["model_ref"]).startswith(PLUGIN_PREFIX),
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
) -> dict[str, Any]:
    where = "user_id = ?"
    params: list[Any] = [user_id]
    if kind != "all":
        where += " AND kind = ?"
        params.append(kind)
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
