"""Configurable billing thresholds. Defaults follow PRD Q1–Q7 and stay overridable."""

from __future__ import annotations

import json
import os
from typing import Any

PAID_EXPIRES_AT = 253402300799
DEFAULT_HOLD_CAP_MICRO = 5_000_000
DEFAULT_LOW_BALANCE_MICRO = 10_000_000
DEFAULT_ONLINE_MIN_MICRO = 10_000_000
DEFAULT_ONLINE_MAX_MICRO = 50_000_000_000
DEFAULT_APPROVAL_MICRO = 5_000_000_000
DEFAULT_WRITEOFF_APPROVAL_MICRO = 500_000_000
DEFAULT_BONUS_RATIO_PPM = 100_000
DEFAULT_HOLD_TTL_SECONDS = 900
DEFAULT_CARD_WINDOW_DAYS = 1095
DEFAULT_CARD_PIN_FAILS = 5
DEFAULT_CARD_USER_HOURLY = 5
DEFAULT_CARD_IP_HOURLY = 20


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _setting(conn: Any, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    text = str(row["value"]).strip()
    return text or None


def setting_int(conn: Any, key: str, env_name: str, default: int) -> int:
    stored = _setting(conn, key)
    if stored is not None:
        try:
            return int(stored)
        except ValueError:
            return default
    return _int_env(env_name, default)


def deduction_policy(conn: Any) -> str:
    stored = _setting(conn, "credit.deduction_policy")
    value = stored or os.environ.get("MOSSWORK_CREDIT_DEDUCTION_POLICY", "promo_first_fefo")
    if value not in {"promo_first_fefo", "fefo_all", "paid_first"}:
        return "promo_first_fefo"
    return value


def hold_expire_policy() -> str:
    value = os.environ.get("MOSSWORK_CREDIT_HOLD_EXPIRE_POLICY", "release").strip().lower()
    return value if value in {"release", "settle"} else "release"


def hold_ttl_seconds(conn: Any) -> int:
    value = setting_int(
        conn,
        "credit.hold_ttl_seconds",
        "MOSSWORK_CREDIT_HOLD_TTL_SECONDS",
        DEFAULT_HOLD_TTL_SECONDS,
    )
    return value if value > 0 else DEFAULT_HOLD_TTL_SECONDS


def approval_threshold_micro(conn: Any) -> int:
    return setting_int(
        conn,
        "credit.approval_threshold_micro_cny",
        "MOSSWORK_CREDIT_APPROVAL_THRESHOLD_MICRO",
        DEFAULT_APPROVAL_MICRO,
    )


def writeoff_threshold_micro(conn: Any) -> int:
    return setting_int(
        conn,
        "credit.writeoff_approval_threshold_micro_cny",
        "MOSSWORK_CREDIT_WRITEOFF_THRESHOLD_MICRO",
        DEFAULT_WRITEOFF_APPROVAL_MICRO,
    )


def allow_same_actor(conn: Any) -> bool:
    stored = _setting(conn, "credit.approval_allow_same_actor")
    if stored is not None:
        return stored in {"1", "true", "yes"}
    return os.environ.get("MOSSWORK_CREDIT_APPROVAL_ALLOW_SAME_ACTOR", "").strip() in {
        "1",
        "true",
        "yes",
    }


def auto_credit_on_paid(conn: Any) -> bool:
    stored = _setting(conn, "credit.auto_credit_on_paid")
    if stored is None:
        return os.environ.get("MOSSWORK_CREDIT_AUTO_CREDIT_ON_PAID", "1").strip() not in {
            "0",
            "false",
            "no",
        }
    return stored not in {"0", "false", "no"}


def deduct_used_bonus(conn: Any) -> bool:
    stored = _setting(conn, "credit.refund_deduct_used_bonus")
    if stored is not None:
        return stored in {"1", "true", "yes"}
    return os.environ.get("MOSSWORK_CREDIT_REFUND_DEDUCT_USED_BONUS", "").strip() in {
        "1",
        "true",
        "yes",
    }


def bonus_ratio_cap_ppm(conn: Any) -> int:
    return setting_int(
        conn,
        "credit.bonus_ratio_cap_ppm",
        "MOSSWORK_CREDIT_BONUS_RATIO_CAP_PPM",
        DEFAULT_BONUS_RATIO_PPM,
    )


def online_amount_bounds(conn: Any) -> tuple[int, int]:
    low = setting_int(
        conn,
        "credit.online_min_micro_cny",
        "MOSSWORK_CREDIT_ONLINE_MIN_MICRO",
        DEFAULT_ONLINE_MIN_MICRO,
    )
    high = setting_int(
        conn,
        "credit.online_max_micro_cny",
        "MOSSWORK_CREDIT_ONLINE_MAX_MICRO",
        DEFAULT_ONLINE_MAX_MICRO,
    )
    return low, high


def daily_online_cap_micro(conn: Any) -> int:
    return setting_int(
        conn,
        "credit.online_daily_cap_micro_cny",
        "MOSSWORK_CREDIT_ONLINE_DAILY_CAP_MICRO",
        DEFAULT_ONLINE_MAX_MICRO,
    )


def video_max_seconds() -> int:
    value = _int_env("MOSSWORK_VIDEO_MAX_SECONDS", 30)
    return value if value > 0 else 30


def low_balance_default_micro(conn: Any) -> int:
    return setting_int(
        conn,
        "credit.low_balance_threshold_micro_cny",
        "MOSSWORK_CREDIT_LOW_BALANCE_MICRO",
        DEFAULT_LOW_BALANCE_MICRO,
    )


def recharge_packages(conn: Any) -> list[dict[str, int]]:
    raw = _setting(conn, "credit.recharge_packages")
    if raw is None:
        raw = os.environ.get("MOSSWORK_CREDIT_RECHARGE_PACKAGES", "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    packages: list[dict[str, int]] = []
    if not isinstance(parsed, list):
        return packages
    for item in parsed:
        if not isinstance(item, dict):
            continue
        try:
            packages.append(
                {
                    "paid_micro_cny": int(item["paid_micro_cny"]),
                    "bonus_micro_cny": int(item.get("bonus_micro_cny") or 0),
                    "bonus_valid_days": int(item.get("bonus_valid_days") or 365),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    return packages


def card_limits(conn: Any) -> tuple[int, int, int]:
    fails = setting_int(
        conn, "credit.card_pin_fail_freeze", "MOSSWORK_CARD_PIN_FAILS", DEFAULT_CARD_PIN_FAILS
    )
    user_hour = setting_int(
        conn, "credit.card_user_hourly", "MOSSWORK_CARD_USER_HOURLY", DEFAULT_CARD_USER_HOURLY
    )
    ip_hour = setting_int(
        conn, "credit.card_ip_hourly", "MOSSWORK_CARD_IP_HOURLY", DEFAULT_CARD_IP_HOURLY
    )
    return fails, user_hour, ip_hour


def card_window_min_days(conn: Any) -> int:
    value = setting_int(
        conn,
        "credit.card_redeem_window_min_days",
        "MOSSWORK_CARD_WINDOW_MIN_DAYS",
        DEFAULT_CARD_WINDOW_DAYS,
    )
    return value if value > 0 else DEFAULT_CARD_WINDOW_DAYS
