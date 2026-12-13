"""Request holds: reserve, settle once, release, and retry."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from octop.infra.credits.billing import (
    PLUGIN_PREFIX,
    ModelPricingRow,
    _cost_micro,
    calculate_usage_micro_cny,
    credit_billing_enabled,
    expire_due_grants,
    fefo_debit,
    for_update,
    lock_account,
    lookup_pricing,
    min_balance_micro,
    plugin_unit_micro,
    settle_usage,
    spendable_micro,
)
from octop.infra.credits.policy import (
    DEFAULT_HOLD_CAP_MICRO,
    hold_expire_policy,
    hold_ttl_seconds,
    video_max_seconds,
)
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError

_ZONE = "Asia/Shanghai"


def _zone() -> ZoneInfo:
    name = os.environ.get("MOSSWORK_DEFAULT_TIMEZONE", _ZONE)
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo(_ZONE)


def period_start(now: int, *, month: bool = False) -> int:
    current = datetime.fromtimestamp(now, _zone())
    if month:
        current = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        current = current.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(current.timestamp())


def quote_model_hold(pricing: Any, prompt_tokens: int, max_output_tokens: int) -> int:
    estimated_prompt = max(0, int(prompt_tokens * 1.1))
    output = max(0, max_output_tokens)
    raw = calculate_usage_micro_cny(
        uncached_input_tokens=estimated_prompt,
        cache_read_tokens=0,
        cache_write_tokens=0,
        output_tokens=output,
        pricing=pricing,
    )
    floor = min_balance_micro()
    cap = int(pricing.hold_cap_micro_cny or DEFAULT_HOLD_CAP_MICRO)
    if raw <= 0:
        raw = floor
    return max(floor, min(raw, cap)) if cap >= floor else max(raw, floor)


def _usage_payload(
    *,
    uncached_input_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    output_tokens: int = 0,
    units: int | None = None,
) -> str:
    return json.dumps(
        {
            "uncached_input_tokens": uncached_input_tokens,
            "cache_read_tokens": cache_read_tokens,
            "cache_write_tokens": cache_write_tokens,
            "output_tokens": output_tokens,
            "units": units,
        },
        sort_keys=True,
    )


def _check_caps(conn: Any, user_id: int, now: int, incoming: int) -> None:
    account = conn.execute(
        "SELECT daily_cap_micro_cny, monthly_cap_micro_cny, reserved_micro_cny FROM credit_accounts WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    if account is None:
        return
    reserved = int(account["reserved_micro_cny"])

    def spent_since(start: int) -> int:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(-delta_micro_cny), 0) AS total
            FROM credit_ledger
            WHERE user_id = ? AND kind = 'consume' AND delta_micro_cny < 0 AND created_at >= ?
            """,
            (user_id, start),
        ).fetchone()
        return int(row["total"])

    daily = account["daily_cap_micro_cny"]
    if daily is not None and spent_since(period_start(now)) + reserved + incoming > int(daily):
        raise MossworkError(
            ErrorCode.CREDIT_DAILY_CAP_REACHED, "daily credit cap reached", status=429
        )
    monthly = account["monthly_cap_micro_cny"]
    if monthly is not None and spent_since(
        period_start(now, month=True)
    ) + reserved + incoming > int(monthly):
        raise MossworkError(
            ErrorCode.CREDIT_MONTHLY_CAP_REACHED, "monthly credit cap reached", status=429
        )


def _active_slots(conn: Any, user_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM credit_holds WHERE user_id = ? AND status = 'held'",
        (user_id,),
    ).fetchone()
    return int(row["n"])


def place_hold(
    db: DatabasePool,
    *,
    user_id: int,
    request_id: str,
    kind: str,
    model_ref: str,
    amount: int,
    turn_key: str | None = None,
    pricing_id: int | None = None,
    max_slots: int | None = None,
    now: int | None = None,
) -> int | None:
    """Reserve balance. Returns None when credit billing is off."""
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        if not credit_billing_enabled(conn, user_id):
            return None
        existing = conn.execute(
            "SELECT id FROM credit_holds WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if existing is not None:
            return int(existing["id"])
        lock_account(conn, user_id, ts, db.dialect)
        expire_due_grants(conn, user_id, ts)
        available, status, _reserved, _debt = spendable_micro(conn, user_id)
        if status == "frozen":
            raise MossworkError(ErrorCode.CREDIT_ACCOUNT_FROZEN, "credit account frozen")
        if available < min_balance_micro():
            raise MossworkError(
                ErrorCode.CREDIT_EXHAUSTED,
                "token credit exhausted",
                details={
                    "available_micro_cny": available,
                    "minimum_micro_cny": min_balance_micro(),
                },
            )
        if available < amount:
            raise MossworkError(
                ErrorCode.CREDIT_HOLD_INSUFFICIENT,
                "available balance is below the hold",
                details={"required_micro_cny": amount, "available_micro_cny": available},
            )
        _check_caps(conn, user_id, ts, amount)
        if (
            max_slots is not None
            and kind != "legacy_usage"
            and _active_slots(conn, user_id) >= max_slots
        ):
            raise MossworkError(
                ErrorCode.CREDIT_STREAM_LIMIT,
                "too many concurrent streams",
                details={"limit": max_slots},
            )
        if kind == "legacy_usage":
            amount = 0
        elif amount <= 0:
            raise MossworkError(ErrorCode.CREDIT_HOLD_INSUFFICIENT, "hold amount must be positive")
        expires = ts + hold_ttl_seconds(conn)
        row = conn.execute(
            """
            INSERT INTO credit_holds(
              user_id, request_id, kind, model_ref, pricing_id, amount_micro_cny,
              turn_key, status, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'held', ?, ?)
            RETURNING id
            """,
            (user_id, request_id, kind, model_ref, pricing_id, amount, turn_key, ts, expires),
        ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.INTERNAL_ERROR, "hold insert failed")
        if amount:
            conn.execute(
                """
                UPDATE credit_accounts
                SET reserved_micro_cny = reserved_micro_cny + ?, updated_at = ?, version = version + 1
                WHERE user_id = ?
                """,
                (amount, ts, user_id),
            )
        return int(row["id"])


def release_hold(
    db: DatabasePool, hold_id: int, *, now: int | None = None, status: str = "released"
) -> bool:
    ts = now if now is not None else now_ts()
    if status not in {"released", "expired"}:
        status = "released"
    with db.transaction() as conn:
        hold = conn.execute("SELECT * FROM credit_holds WHERE id = ?", (hold_id,)).fetchone()
        if hold is None:
            return False
        updated = conn.execute(
            """
            UPDATE credit_holds
            SET status = ?, closed_at = ?
            WHERE id = ? AND status IN ('held', 'settlement_failed')
            """,
            (status, ts, hold_id),
        )
        if updated.rowcount != 1:
            return False
        amount = int(hold["amount_micro_cny"])
        if str(hold["kind"]) != "legacy_usage" and amount:
            conn.execute(
                """
                UPDATE credit_accounts
                SET reserved_micro_cny = CASE
                      WHEN reserved_micro_cny >= ? THEN reserved_micro_cny - ?
                      ELSE 0 END,
                    updated_at = ?,
                    version = version + 1
                WHERE user_id = ?
                """,
                (amount, amount, ts, int(hold["user_id"])),
            )
        return True


def mark_settlement_failed(
    db: DatabasePool,
    hold_id: int,
    *,
    usage: dict[str, Any],
    error: str,
    now: int | None = None,
) -> None:
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        conn.execute(
            """
            UPDATE credit_holds
            SET status = 'settlement_failed',
                actual_usage_json = ?,
                last_error = ?,
                last_retry_at = ?,
                retry_count = CASE WHEN status = 'settlement_failed' THEN retry_count + 1 ELSE retry_count END
            WHERE id = ? AND status IN ('held', 'settlement_failed')
            """,
            (json.dumps(usage, ensure_ascii=False, sort_keys=True), error[:500], ts, hold_id),
        )
        linked = conn.execute(
            "SELECT usage_log_id FROM credit_holds WHERE id = ?",
            (hold_id,),
        ).fetchone()
        if linked is not None and linked["usage_log_id"] is not None:
            _sync_usage_log(conn, int(linked["usage_log_id"]))


def record_legacy_failure(
    db: DatabasePool,
    *,
    usage_log_id: int,
    user_id: int,
    model_ref: str,
    usage: dict[str, Any],
    error: str,
    now: int | None = None,
) -> int:
    ts = now if now is not None else now_ts()
    request_id = f"legacy:{usage_log_id}"
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT id FROM credit_holds WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if existing is not None:
            return int(existing["id"])
        lock_account(conn, user_id, ts, db.dialect)
        row = conn.execute(
            """
            INSERT INTO credit_holds(
              user_id, request_id, kind, model_ref, amount_micro_cny, status,
              actual_usage_json, last_error, usage_log_id, created_at, expires_at, retry_count
            ) VALUES (?, ?, 'legacy_usage', ?, 0, 'settlement_failed', ?, ?, ?, ?, ?, 0)
            RETURNING id
            """,
            (
                user_id,
                request_id,
                model_ref or "unknown",
                json.dumps(usage, ensure_ascii=False, sort_keys=True),
                error[:500],
                usage_log_id,
                ts,
                ts,
            ),
        ).fetchone()
        if usage_log_id:
            conn.execute(
                "UPDATE usage_log SET billing_status = 'failed', billing_error = ? WHERE id = ?",
                (error[:500], usage_log_id),
            )
        return int(row["id"]) if row is not None else 0


_USAGE_KEYS = (
    "uncached_input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "units",
)


def usage_has_measure(payload: dict[str, Any] | None) -> bool:
    """True when the payload carries a real token or unit count."""
    if not payload:
        return False
    return any(int(payload.get(key) or 0) > 0 for key in _USAGE_KEYS)


def _alert_missing_usage(db: DatabasePool, hold_id: int, *, now: int) -> None:
    with db.transaction() as conn:
        recent = conn.execute(
            """
            SELECT id FROM audit_log
            WHERE action = 'credits.settlement.usage_missing' AND target = ? AND ts >= ?
            """,
            (str(hold_id), now - 3600),
        ).fetchone()
        if recent is not None:
            return
        conn.execute(
            "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
            (
                now,
                "billing",
                "credits.settlement.usage_missing",
                str(hold_id),
                json.dumps({"hold_id": hold_id}),
            ),
        )


def _hold_cost(conn: Any, hold: Any, usage: dict[str, Any], now: int) -> tuple[Any, int]:
    pricing = None
    if hold["pricing_id"] is not None:
        row = conn.execute(
            "SELECT * FROM model_pricing WHERE id = ?", (int(hold["pricing_id"]),)
        ).fetchone()
        if row is not None:
            pricing = ModelPricingRow.from_row(row)
    if pricing is None:
        pricing = lookup_pricing(conn, str(hold["model_ref"]), now)
    if pricing is None:
        raise MossworkError(
            ErrorCode.MODEL_PRICING_MISSING,
            "model pricing missing",
            details={"model": str(hold["model_ref"])},
        )
    units = usage.get("units")
    if str(hold["kind"]) == "plugin" or str(hold["model_ref"]).startswith(PLUGIN_PREFIX):
        unit_price = plugin_unit_micro(pricing)
        count = int(units) if units is not None else 1
        return pricing, unit_price * max(0, count)
    return pricing, calculate_usage_micro_cny(
        uncached_input_tokens=int(usage.get("uncached_input_tokens") or 0),
        cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
        cache_write_tokens=int(usage.get("cache_write_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        pricing=pricing,
    )


def settle_hold(
    db: DatabasePool,
    hold_id: int,
    usage: dict[str, Any] | None = None,
    usage_log_id: int | None = None,
    *,
    now: int | None = None,
) -> int:
    """Settle one hold. A second call is a no-op."""
    ts = now if now is not None else now_ts()
    payload = dict(usage or {})
    missing_usage = False
    settled_cost = 0
    with db.transaction() as conn:
        hold = conn.execute(
            f"SELECT * FROM credit_holds WHERE id = ?{for_update(db.dialect)}",
            (hold_id,),
        ).fetchone()
        if hold is None:
            return 0
        if str(hold["status"]) not in {"held", "settlement_failed"}:
            return int(hold["settled_micro_cny"] or 0)
        user_id = int(hold["user_id"])
        lock_account(conn, user_id, ts, db.dialect)
        if not usage_has_measure(payload) and hold["actual_usage_json"]:
            stored = json.loads(str(hold["actual_usage_json"]))
            if isinstance(stored, dict):
                payload = stored
        if str(hold["kind"]) != "legacy_usage" and not usage_has_measure(payload):
            missing_usage = True
        else:
            pricing, cost = _hold_cost(conn, hold, payload, ts)
            settled_cost = _apply_settlement(
                conn,
                db,
                hold,
                payload,
                pricing,
                cost,
                usage_log_id,
                ts,
                hold_id,
                user_id,
            )
    if missing_usage:
        _alert_missing_usage(db, hold_id, now=ts)
        raise MossworkError(
            ErrorCode.SETTLEMENT_USAGE_MISSING,
            "hold has no usage to settle",
            status=409,
            details={"hold_id": hold_id},
        )
    return settled_cost


def _apply_settlement(
    conn: Any,
    db: DatabasePool,
    hold: Any,
    payload: dict[str, Any],
    pricing: Any,
    cost: int,
    usage_log_id: int | None,
    ts: int,
    hold_id: int,
    user_id: int,
) -> int:
    updated = conn.execute(
        """
        UPDATE credit_holds
        SET status = 'settled', closed_at = ?, settled_micro_cny = ?,
            usage_log_id = COALESCE(?, usage_log_id),
            actual_usage_json = ?, pricing_id = ?
        WHERE id = ? AND status IN ('held', 'settlement_failed')
        """,
        (
            ts,
            cost,
            usage_log_id,
            _usage_payload(
                **{k: int(payload.get(k) or 0) for k in _USAGE_KEYS if k != "units"},
                units=payload.get("units"),
            ),
            pricing.id,
            hold_id,
        ),
    )
    if updated.rowcount != 1:
        return int(hold["settled_micro_cny"] or 0)
    ledger_usage_id = None
    if str(hold["kind"]) == "legacy_usage":
        raw_usage = usage_log_id if usage_log_id is not None else hold["usage_log_id"]
        ledger_usage_id = None if raw_usage is None else int(raw_usage)
    if cost > 0:
        fefo_debit(
            conn,
            user_id=user_id,
            amount=cost,
            kind="consume",
            now=ts,
            usage_log_id=ledger_usage_id,
            model_ref=str(hold["model_ref"]),
            pricing_id=pricing.id,
            allow_partial=True,
            dialect=db.dialect,
            hold_id=hold_id,
            cost_micro_cny=_settlement_cost(pricing, hold, payload),
            meta={"hold_id": hold_id},
        )
    amount = int(hold["amount_micro_cny"])
    if str(hold["kind"]) != "legacy_usage" and amount:
        conn.execute(
            """
            UPDATE credit_accounts
            SET reserved_micro_cny = CASE
                  WHEN reserved_micro_cny >= ? THEN reserved_micro_cny - ?
                  ELSE 0 END,
                updated_at = ?,
                version = version + 1
            WHERE user_id = ?
            """,
            (amount, amount, ts, user_id),
        )
    linked = usage_log_id or hold["usage_log_id"]
    if linked is not None:
        _sync_usage_log(conn, int(linked))
    return cost


def _settlement_cost(pricing: Any, hold: Any, payload: dict[str, Any]) -> int:
    """Cost of this hold from the pricing row's cost columns. Never leaves the ledger NULL."""
    plugin = str(hold["kind"]) == "plugin" or str(pricing.model_ref).startswith("plugin:")
    if plugin:
        unit = pricing.cost_unit_price_micro_cny
        if unit is None:
            unit = pricing.cost_input_micro_cny_per_1m
        count = int(payload.get("units") or 1)
        return 0 if unit is None else int(unit) * max(0, count)
    priced = _cost_micro(
        uncached_input_tokens=int(payload.get("uncached_input_tokens") or 0),
        cache_read_tokens=int(payload.get("cache_read_tokens") or 0),
        cache_write_tokens=int(payload.get("cache_write_tokens") or 0),
        output_tokens=int(payload.get("output_tokens") or 0),
        pricing=pricing,
    )
    return 0 if priced is None else int(priced)


def _sync_usage_log(conn: Any, usage_log_id: int) -> None:
    """Sum every settled hold on this usage row. One hold must not replace the total."""
    rows = conn.execute(
        """
        SELECT id, status, settled_micro_cny, pricing_id
        FROM credit_holds WHERE usage_log_id = ?
        """,
        (usage_log_id,),
    ).fetchall()
    if not rows:
        return
    sell = sum(
        int(row["settled_micro_cny"] or 0) for row in rows if str(row["status"]) == "settled"
    )
    ids = [int(row["id"]) for row in rows]
    placeholders = ", ".join("?" for _ in ids)
    cost_row = conn.execute(
        f"SELECT COALESCE(SUM(cost_micro_cny), 0) AS total FROM credit_ledger WHERE hold_id IN ({placeholders})",
        ids,
    ).fetchone()
    pricing_id = next((row["pricing_id"] for row in rows if row["pricing_id"] is not None), None)
    held = any(str(row["status"]) == "held" for row in rows)
    failed = any(str(row["status"]) == "settlement_failed" for row in rows)
    if held and sell == 0:
        conn.execute(
            "UPDATE usage_log SET billing_status = 'pending' WHERE id = ?",
            (usage_log_id,),
        )
        return
    if held:
        status = "pending"
    elif failed:
        status = "partial_failed"
    else:
        status = "settled"
    conn.execute(
        """
        UPDATE usage_log
        SET billing_status = ?, sell_micro_cny = ?, cost_micro_cny = ?, pricing_id = ?,
            billing_error = NULL
        WHERE id = ?
        """,
        (status, sell, int(cost_row["total"]), pricing_id, usage_log_id),
    )


def settle_turn(
    db: DatabasePool,
    *,
    usage_log_id: int,
    user_id: int,
    model_ref: str,
    usage: dict[str, Any],
    turn_key: str | None,
) -> int:
    """Backfill holds for a turn, or fall through to usage-log settlement.

    A keyless caller must not charge again when this turn already has a model hold.
    """
    ts = now_ts()
    with db.transaction() as conn:
        if turn_key:
            holds = conn.execute(
                "SELECT id, status FROM credit_holds WHERE turn_key = ?",
                (turn_key,),
            ).fetchall()
        else:
            holds = conn.execute(
                """
                SELECT id, status FROM credit_holds
                WHERE user_id = ? AND model_ref = ? AND usage_log_id IS NULL
                  AND kind = 'model'
                  AND status IN ('held', 'settled', 'settlement_failed')
                  AND created_at >= ?
                """,
                (user_id, model_ref, ts - 180),
            ).fetchall()
        linked = list(holds)
    if not linked:
        return settle_usage(
            db,
            usage_log_id=usage_log_id,
            user_id=user_id,
            model_ref=model_ref,
            uncached_input_tokens=int(usage.get("uncached_input_tokens") or 0),
            cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
            cache_write_tokens=int(usage.get("cache_write_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
        )
    failed_ids = [int(row["id"]) for row in linked if str(row["status"]) == "settlement_failed"]
    for hold_id in failed_ids:
        try:
            settle_hold(db, hold_id, None, usage_log_id=usage_log_id)
        except MossworkError:
            continue
    ids = [int(row["id"]) for row in linked]
    placeholders = ", ".join("?" for _ in ids)
    with db.transaction() as conn:
        conn.execute(
            f"UPDATE credit_holds SET usage_log_id = ? WHERE id IN ({placeholders}) AND usage_log_id IS NULL",
            (usage_log_id, *ids),
        )
        _sync_usage_log(conn, usage_log_id)
        total = conn.execute(
            "SELECT sell_micro_cny FROM usage_log WHERE id = ?",
            (usage_log_id,),
        ).fetchone()
    return 0 if total is None or total["sell_micro_cny"] is None else int(total["sell_micro_cny"])


def begin_plugin_hold(
    db: DatabasePool,
    user_id: int,
    plugin: str,
    units: int = 1,
    *,
    request_id: str | None = None,
) -> int | None:
    ref = plugin if plugin.startswith(PLUGIN_PREFIX) else f"{PLUGIN_PREFIX}{plugin}"
    ts = now_ts()
    with db.connect() as conn:
        if not credit_billing_enabled(conn, user_id):
            return None
        pricing = lookup_pricing(conn, ref, ts)
    if pricing is None or plugin_unit_micro(pricing) <= 0:
        return None
    amount = plugin_unit_micro(pricing) * max(1, units)
    return place_hold(
        db,
        user_id=user_id,
        request_id=request_id or uuid.uuid4().hex,
        kind="plugin",
        model_ref=ref,
        amount=amount,
        pricing_id=pricing.id,
        max_slots=_stream_limit(),
        now=ts,
    )


def _stream_limit() -> int:
    raw = os.environ.get("MOSSWORK_CREDIT_MAX_CONCURRENT_STREAMS", "3")
    try:
        value = int(raw)
    except ValueError:
        return 3
    return min(3, max(2, value))


def assert_video_units(duration: int | None) -> int:
    seconds = 5 if duration is None else int(duration)
    cap = video_max_seconds()
    if seconds <= 0 or seconds > cap:
        raise MossworkError(
            ErrorCode.FORBIDDEN,
            "video duration exceeds limit",
            status=422,
            details={"max_seconds": cap, "duration": seconds},
        )
    return seconds


def expire_stale_holds(db: DatabasePool, *, now: int | None = None) -> int:
    ts = now if now is not None else now_ts()
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id FROM credit_holds WHERE status = 'held' AND expires_at < ?",
            (ts,),
        ).fetchall()
    policy = hold_expire_policy()
    changed = 0
    for row in rows:
        hold_id = int(row["id"])
        if policy == "settle":
            try:
                settle_hold(db, hold_id, None, now=ts)
                changed += 1
                continue
            except MossworkError as exc:
                if exc.code is not ErrorCode.SETTLEMENT_USAGE_MISSING:
                    mark_settlement_failed(
                        db, hold_id, usage={}, error="expire settle failed", now=ts
                    )
                else:
                    mark_settlement_failed(db, hold_id, usage={}, error="usage missing", now=ts)
                changed += 1
                continue
        if release_hold(db, hold_id, now=ts, status="expired"):
            changed += 1
    return changed


def retry_failed_holds(db: DatabasePool, *, limit: int = 50, now: int | None = None) -> int:
    ts = now if now is not None else now_ts()
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT id, actual_usage_json FROM credit_holds
            WHERE status = 'settlement_failed' AND retry_count < 3
            ORDER BY created_at ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    done = 0
    for row in rows:
        usage: dict[str, Any] = {}
        if row["actual_usage_json"]:
            try:
                parsed = json.loads(str(row["actual_usage_json"]))
                if isinstance(parsed, dict):
                    usage = parsed
            except json.JSONDecodeError:
                usage = {}
        if not usage_has_measure(usage):
            _alert_missing_usage(db, int(row["id"]), now=ts)
            continue
        try:
            settle_hold(db, int(row["id"]), usage, now=ts)
            done += 1
        except MossworkError as exc:
            if exc.code is ErrorCode.SETTLEMENT_USAGE_MISSING:
                continue
            mark_settlement_failed(db, int(row["id"]), usage=usage, error=str(exc), now=ts)
    return done


def writeoff_hold(
    db: DatabasePool, hold_id: int, *, reason: str, actor: str, now: int | None = None
) -> dict[str, int]:
    """Explicit zero settlement. Automatic retry must not call this."""
    if len(reason.strip()) < 5:
        raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "reason is required", status=400)
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        hold = conn.execute(
            f"SELECT * FROM credit_holds WHERE id = ?{for_update(db.dialect)}",
            (hold_id,),
        ).fetchone()
        if hold is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "hold not found")
        if str(hold["status"]) not in {"held", "settlement_failed"}:
            return {"settled_micro_cny": int(hold["settled_micro_cny"] or 0)}
        amount = int(hold["amount_micro_cny"])
        if str(hold["kind"]) != "legacy_usage" and amount:
            conn.execute(
                """
                UPDATE credit_accounts
                SET reserved_micro_cny = CASE
                      WHEN reserved_micro_cny >= ? THEN reserved_micro_cny - ?
                      ELSE 0 END,
                    updated_at = ?
                WHERE user_id = ?
                """,
                (amount, amount, ts, int(hold["user_id"])),
            )
        conn.execute(
            """
            UPDATE credit_holds
            SET status = 'settled', settled_micro_cny = 0, closed_at = ?, last_error = ?
            WHERE id = ? AND status IN ('held', 'settlement_failed')
            """,
            (ts, reason[:500], hold_id),
        )
        conn.execute(
            "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
            (
                ts,
                actor,
                "credits.hold.writeoff",
                str(hold_id),
                json.dumps({"reason": reason}),
            ),
        )
    return {"settled_micro_cny": 0}


def reserved_formula(conn: Any, user_id: int) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(amount_micro_cny), 0) AS total
        FROM credit_holds
        WHERE user_id = ? AND status IN ('held', 'settlement_failed') AND kind <> 'legacy_usage'
        """,
        (user_id,),
    ).fetchone()
    return int(row["total"])


def reconcile_reserved(db: DatabasePool, user_id: int) -> dict[str, int]:
    with db.transaction() as conn:
        account = lock_account(conn, user_id, now_ts(), db.dialect)
        expected = reserved_formula(conn, user_id)
        cached = int(account["reserved_micro_cny"])
        slots = _active_slots(conn, user_id)
        if cached != expected:
            conn.execute(
                "UPDATE credit_accounts SET reserved_micro_cny = ?, updated_at = ? WHERE user_id = ?",
                (expected, now_ts(), user_id),
            )
    return {"cached": cached, "expected": expected, "slots": slots}
