"""Activity reconciliation workbook. Conservation error is reported in micro-CNY."""

from __future__ import annotations

import io
from typing import Any

from openpyxl import Workbook

from octop.infra.credits.billing import format_cny
from octop.infra.db.pool import DatabasePool
from octop.infra.errors import ErrorCode, MossworkError


def build_reconciliation_xlsx(
    db: DatabasePool, *, campaign_id: int | None, start: int | None, end: int | None
) -> bytes:
    with db.connect() as conn:
        campaign = None
        if campaign_id is not None:
            campaign = conn.execute(
                "SELECT * FROM promo_campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
            if campaign is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
        ledger_where, params = _window(campaign_id, start, end)
        grants_where = "1 = 1"
        grant_params: list[Any] = []
        if campaign_id is not None:
            grants_where = "campaign_id = ?"
            grant_params.append(campaign_id)
        history_where = grants_where
        history_params = list(grant_params)
        history = conn.execute(
            f"SELECT delta_micro_cny FROM credit_ledger WHERE {history_where}",
            history_params,
        ).fetchall()
        ledger = conn.execute(
            f"SELECT * FROM credit_ledger WHERE {ledger_where} ORDER BY created_at, id",
            params,
        ).fetchall()
        grants = conn.execute(
            f"SELECT * FROM credit_grants WHERE {grants_where} ORDER BY user_id, id",
            grant_params,
        ).fetchall()
        by_model = conn.execute(
            f"""
            SELECT COALESCE(model_ref, '') AS model_ref,
                   COALESCE(SUM(-delta_micro_cny), 0) AS spent
            FROM credit_ledger
            WHERE {ledger_where} AND kind = 'consume'
            GROUP BY model_ref
            ORDER BY spent DESC
            """,
            params,
        ).fetchall()
        users = conn.execute(
            f"""
            SELECT user_id,
                   COALESCE(SUM(remaining_micro_cny), 0) AS remaining
            FROM credit_grants
            WHERE {grants_where} AND expired_at IS NULL
            GROUP BY user_id
            ORDER BY user_id
            """,
            grant_params,
        ).fetchall()
    delta = sum(int(row["delta_micro_cny"]) for row in history)
    window_delta = sum(int(row["delta_micro_cny"]) for row in ledger)
    remaining = sum(int(row["remaining_micro_cny"]) for row in grants if row["expired_at"] is None)
    # Conservation uses the full campaign history. start/end only filter the
    # model and raw-ledger sheets.
    book = Workbook()
    overview = book.active
    overview.title = "overview"
    overview.append(["field", "value"])
    overview.append(["campaign_id", campaign_id or ""])
    overview.append(["campaign_slug", "" if campaign is None else campaign["slug"]])
    overview.append(["ledger_delta_micro_cny", delta])
    overview.append(["active_remaining_micro_cny", remaining])
    overview.append(["window_delta_micro_cny", window_delta])
    overview.append(["conservation_error_micro_cny", delta - remaining])
    overview.append(
        ["issued_cny", format_cny(sum(int(row["initial_micro_cny"]) for row in grants))]
    )
    overview.append(["remaining_cny", format_cny(remaining)])
    sms = _sms_delivery(db)
    overview.append(["sms_ok", sms["sms_ok"]])
    overview.append(["sms_failed", sms["sms_failed"]])
    rate = "" if sms["sms_success_rate"] is None else sms["sms_success_rate"]
    overview.append(["sms_success_rate", rate])

    balances = book.create_sheet("balances")
    balances.append(["user_id", "remaining_micro_cny", "remaining_cny"])
    for row in users:
        amount = int(row["remaining"])
        balances.append([int(row["user_id"]), amount, format_cny(amount)])

    models = book.create_sheet("models")
    models.append(["model_ref", "spent_micro_cny", "spent_cny"])
    for row in by_model:
        spent = int(row["spent"])
        models.append([row["model_ref"], spent, format_cny(spent)])

    raw = book.create_sheet("ledger")
    raw.append(
        [
            "id",
            "user_id",
            "grant_id",
            "kind",
            "delta_micro_cny",
            "balance_after_micro_cny",
            "model_ref",
            "usage_log_id",
            "created_at",
            "meta_json",
        ]
    )
    for row in ledger:
        raw.append(
            [
                int(row["id"]),
                int(row["user_id"]),
                row["grant_id"],
                row["kind"],
                int(row["delta_micro_cny"]),
                int(row["balance_after_micro_cny"]),
                row["model_ref"],
                row["usage_log_id"],
                int(row["created_at"]),
                row["meta_json"],
            ]
        )
    blob = io.BytesIO()
    book.save(blob)
    return blob.getvalue()


def reconciliation_overview(
    db: DatabasePool,
    *,
    campaign_id: int | None,
    start: int | None,
    end: int | None,
    ledger_limit: int = 80,
) -> dict[str, Any]:
    """JSON twin of the workbook overview.

    Conservation uses the full campaign history. ``start`` / ``end`` filter only
    the windowed ledger preview, matching the workbook sheets.
    """
    with db.connect() as conn:
        campaign = None
        if campaign_id is not None:
            campaign = conn.execute(
                "SELECT * FROM promo_campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
            if campaign is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
        ledger_where, params = _window(campaign_id, start, end)
        grants_where = "1 = 1"
        grant_params: list[Any] = []
        if campaign_id is not None:
            grants_where = "campaign_id = ?"
            grant_params.append(campaign_id)
        history = conn.execute(
            f"SELECT delta_micro_cny, kind FROM credit_ledger WHERE {grants_where}",
            grant_params,
        ).fetchall()
        ledger = conn.execute(
            f"""
            SELECT id, user_id, kind, delta_micro_cny, model_ref, created_at
            FROM credit_ledger
            WHERE {ledger_where}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (*params, max(1, ledger_limit)),
        ).fetchall()
        window_row = conn.execute(
            "SELECT COALESCE(SUM(delta_micro_cny), 0) AS total "
            f"FROM credit_ledger WHERE {ledger_where}",
            params,
        ).fetchone()
        grants = conn.execute(
            "SELECT initial_micro_cny, remaining_micro_cny, expired_at "
            f"FROM credit_grants WHERE {grants_where}",
            grant_params,
        ).fetchall()
        voucher_sql = "SELECT status, COUNT(*) AS n FROM promo_vouchers"
        voucher_params: list[Any] = []
        if campaign_id is not None:
            voucher_sql += " WHERE campaign_id = ?"
            voucher_params.append(campaign_id)
        voucher_rows = conn.execute(voucher_sql + " GROUP BY status", voucher_params).fetchall()
    counts = dict.fromkeys(("unclaimed", "claimed", "redeemed", "expired", "revoked"), 0)
    for row in voucher_rows:
        counts[str(row["status"])] = int(row["n"])
    delta = sum(int(row["delta_micro_cny"]) for row in history)
    consumed = sum(
        -int(row["delta_micro_cny"])
        for row in history
        if str(row["kind"]) == "consume" and int(row["delta_micro_cny"]) < 0
    )
    remaining = sum(int(row["remaining_micro_cny"]) for row in grants if row["expired_at"] is None)
    issued = sum(counts.values())
    error = delta - remaining
    return {
        "campaign_id": campaign_id,
        "campaign_slug": "" if campaign is None else str(campaign["slug"]),
        "ledger_delta_micro_cny": delta,
        "active_remaining_micro_cny": remaining,
        "window_delta_micro_cny": 0 if window_row is None else int(window_row["total"]),
        "conservation_error_micro_cny": error,
        "conservation_ok": error == 0,
        "issued_cny": format_cny(sum(int(row["initial_micro_cny"]) for row in grants)),
        "remaining_cny": format_cny(remaining),
        "consumed_cny": format_cny(consumed),
        "issued_count": issued,
        "claimed_count": counts["claimed"] + counts["redeemed"],
        "redeemed_count": counts["redeemed"],
        "expired_count": counts["expired"],
        "revoked_count": counts["revoked"],
        "unclaimed_count": counts["unclaimed"],
        **_sms_delivery(db),
        "ledger": [
            {
                "id": int(row["id"]),
                "user_id": int(row["user_id"]),
                "kind": str(row["kind"]),
                "delta_cny": format_cny(int(row["delta_micro_cny"])),
                "model_ref": row["model_ref"],
                "created_at": int(row["created_at"]),
            }
            for row in ledger
        ],
    }


def reconciliation_filename(slug: str | None, day: str) -> str:
    """PRD workbook name: ``reconciliation_{slug}_{YYYYMMDD}.xlsx``.

    A global export uses ``reconciliation_all_{YYYYMMDD}.xlsx``.
    """
    stamp = day if len(day) == 8 and day.isdigit() else "00000000"
    if not slug:
        return f"reconciliation_all_{stamp}.xlsx"
    safe = "".join(ch for ch in slug if ch.isalnum() or ch in "-_") or "campaign"
    return f"reconciliation_{safe}_{stamp}.xlsx"


def reconciliation_download_name(db: DatabasePool, campaign_id: int | None, day: str) -> str:
    slug = None
    if campaign_id is not None:
        with db.connect() as conn:
            row = conn.execute(
                "SELECT slug FROM promo_campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
        slug = str(row["slug"])
    return reconciliation_filename(slug, day)


def _sms_delivery(db: DatabasePool) -> dict[str, Any]:
    with db.connect() as conn:
        row = conn.execute(
            """
            SELECT
              SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_n,
              SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_n
            FROM phone_sms_sends
            """
        ).fetchone()
    ok = 0 if row is None or row["ok_n"] is None else int(row["ok_n"])
    failed = 0 if row is None or row["failed_n"] is None else int(row["failed_n"])
    finished = ok + failed
    return {
        "sms_ok": ok,
        "sms_failed": failed,
        "sms_success_rate": None if finished == 0 else ok / finished,
    }


def _window(campaign_id: int | None, start: int | None, end: int | None) -> tuple[str, list[Any]]:
    clauses = ["1 = 1"]
    params: list[Any] = []
    if campaign_id is not None:
        clauses.append("campaign_id = ?")
        params.append(campaign_id)
    if start is not None:
        clauses.append("created_at >= ?")
        params.append(start)
    if end is not None:
        clauses.append("created_at <= ?")
        params.append(end)
    return " AND ".join(clauses), params
