"""SMS delivery for standalone phone login. Secrets come from the environment or the secrets table."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from octop.infra.errors import ErrorCode, MossworkError

SMS_SETTINGS_KEY = "standalone_sms"
_SMS_HOST = "sms.tencentcloudapi.com"
_SMS_SERVICE = "sms"
_SMS_ACTION = "SendSms"
_SMS_VERSION = "2021-01-11"


class SmsSender(Protocol):
    def send(self, phone: str, code: str) -> None: ...


@dataclass
class MockSmsSender:
    sent: list[tuple[str, str]]

    def __init__(self) -> None:
        self.sent = []

    def send(self, phone: str, code: str) -> None:
        self.sent.append((phone, code))


@dataclass(frozen=True)
class SmsConfig:
    provider: str
    sdk_app_id: str
    sign_name: str
    template_id: str
    region: str
    secret_id: str
    secret_key: str

    @property
    def configured(self) -> bool:
        if self.provider == "mock":
            return True
        return bool(
            self.provider == "tencent"
            and self.sdk_app_id
            and self.sign_name
            and self.template_id
            and self.secret_id
            and self.secret_key
        )


def load_sms_config(settings_repo: Any, secret_repo: Any) -> SmsConfig:
    stored: dict[str, Any] = {}
    raw = settings_repo.get(SMS_SETTINGS_KEY) if settings_repo is not None else None
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = {}
        if isinstance(parsed, dict):
            stored = parsed
    secret_id = _secret_text(secret_repo, "sms.secret_id")
    secret_key = _secret_text(secret_repo, "sms.secret_key")
    provider = os.environ.get("MOSSWORK_SMS_PROVIDER", "").strip() or str(
        stored.get("provider") or ""
    )
    return SmsConfig(
        provider=provider,
        sdk_app_id=_prefer("MOSSWORK_SMS_SDK_APP_ID", stored.get("sdk_app_id")),
        sign_name=_prefer("MOSSWORK_SMS_SIGN_NAME", stored.get("sign_name")),
        template_id=_prefer("MOSSWORK_SMS_TEMPLATE_ID", stored.get("template_id")),
        region=_prefer("MOSSWORK_SMS_REGION", stored.get("region")) or "ap-guangzhou",
        secret_id=os.environ.get("MOSSWORK_SMS_SECRET_ID", "").strip() or secret_id,
        secret_key=os.environ.get("MOSSWORK_SMS_SECRET_KEY", "").strip() or secret_key,
    )


def public_sms_config(config: SmsConfig) -> dict[str, Any]:
    return {
        "provider": config.provider or "unconfigured",
        "configured": config.configured,
        "sdk_app_id": config.sdk_app_id,
        "sign_name": config.sign_name,
        "template_id": config.template_id,
        "region": config.region,
        "secret_id_set": bool(config.secret_id),
        "secret_key_set": bool(config.secret_key),
    }


def save_sms_config(
    settings_repo: Any,
    secret_repo: Any,
    *,
    provider: str,
    sdk_app_id: str,
    sign_name: str,
    template_id: str,
    region: str,
    secret_id: str | None,
    secret_key: str | None,
) -> SmsConfig:
    settings_repo.set(
        SMS_SETTINGS_KEY,
        json.dumps(
            {
                "provider": provider,
                "sdk_app_id": sdk_app_id,
                "sign_name": sign_name,
                "template_id": template_id,
                "region": region or "ap-guangzhou",
            },
            ensure_ascii=False,
        ),
    )
    if secret_id:
        secret_repo.put("sms.secret_id", secret_id.encode("utf-8"))
    if secret_key:
        secret_repo.put("sms.secret_key", secret_key.encode("utf-8"))
    return load_sms_config(settings_repo, secret_repo)


_mock_sender = MockSmsSender()


class _UnconfiguredSender:
    def send(self, phone: str, code: str) -> None:
        del phone, code
        raise MossworkError(ErrorCode.SMS_NOT_CONFIGURED, "sms is not configured")


def get_sms_sender(config: SmsConfig) -> SmsSender:
    if config.provider == "mock":
        return _mock_sender
    if config.provider == "tencent":
        return TencentSmsSender(config)
    return _UnconfiguredSender()


def peek_mock_codes() -> list[tuple[str, str]]:
    return list(_mock_sender.sent)


def reset_mock_sms() -> None:
    _mock_sender.sent.clear()


class TencentSmsSender:
    """Tencent Cloud SMS SendSms over the TC3-HMAC-SHA256 API. No SDK and no embedded secrets."""

    def __init__(self, config: SmsConfig, transport: Any | None = None) -> None:
        self._config = config
        self._transport = transport or _post_json

    def send(self, phone: str, code: str) -> None:
        if not self._config.configured:
            raise MossworkError(ErrorCode.SMS_NOT_CONFIGURED, "sms is not configured")
        payload = {
            "PhoneNumberSet": [f"+86{phone}"],
            "SmsSdkAppId": self._config.sdk_app_id,
            "SignName": self._config.sign_name,
            "TemplateId": self._config.template_id,
            "TemplateParamSet": [code],
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        timestamp = int(time.time())
        authorization = _tc3_authorization(
            secret_id=self._config.secret_id,
            secret_key=self._config.secret_key,
            timestamp=timestamp,
            payload=body,
            region=self._config.region,
        )
        headers = {
            "Authorization": authorization,
            "Content-Type": "application/json; charset=utf-8",
            "Host": _SMS_HOST,
            "X-TC-Action": _SMS_ACTION,
            "X-TC-Timestamp": str(timestamp),
            "X-TC-Version": _SMS_VERSION,
            "X-TC-Region": self._config.region,
        }
        try:
            response = self._transport(f"https://{_SMS_HOST}", body, headers)
        except httpx.HTTPError as exc:
            raise MossworkError(ErrorCode.SMS_NOT_CONFIGURED, "sms delivery failed") from exc
        data = response if isinstance(response, dict) else {}
        status = ((data.get("Response") or {}).get("SendStatusSet") or [{}])[0]
        if status.get("Code") not in {None, "Ok"} and data.get("Response", {}).get("Error"):
            raise MossworkError(ErrorCode.SMS_NOT_CONFIGURED, "sms delivery failed")
        error = (data.get("Response") or {}).get("Error")
        if error:
            raise MossworkError(ErrorCode.SMS_NOT_CONFIGURED, "sms delivery failed")


def _post_json(url: str, body: str, headers: dict[str, str]) -> dict[str, Any]:
    with httpx.Client(timeout=10.0) as client:
        response = client.post(url, content=body.encode("utf-8"), headers=headers)
        response.raise_for_status()
        parsed = response.json()
    if not isinstance(parsed, dict):
        raise MossworkError(ErrorCode.SMS_NOT_CONFIGURED, "sms delivery failed")
    return parsed


def _tc3_authorization(
    *,
    secret_id: str,
    secret_key: str,
    timestamp: int,
    payload: str,
    region: str,
) -> str:
    date = time.strftime("%Y-%m-%d", time.gmtime(timestamp))
    canonical_headers = (
        "content-type:application/json; charset=utf-8\n" + f"host:{_SMS_HOST}\n"
    )
    signed_headers = "content-type;host"
    hashed_payload = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    canonical = "\n".join(
        ["POST", "/", "", canonical_headers, signed_headers, hashed_payload]
    )
    scope = f"{date}/{_SMS_SERVICE}/tc3_request"
    string_to_sign = "\n".join(
        [
            "TC3-HMAC-SHA256",
            str(timestamp),
            scope,
            hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        ]
    )
    secret_date = hmac.new(
        f"TC3{secret_key}".encode(), date.encode("utf-8"), hashlib.sha256
    ).digest()
    secret_service = hmac.new(secret_date, _SMS_SERVICE.encode("utf-8"), hashlib.sha256).digest()
    secret_signing = hmac.new(secret_service, b"tc3_request", hashlib.sha256).digest()
    signature = hmac.new(
        secret_signing, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    del region
    return (
        "TC3-HMAC-SHA256 "
        f"Credential={secret_id}/{scope}, "
        f"SignedHeaders={signed_headers}, "
        f"Signature={signature}"
    )


def _prefer(env_name: str, stored: Any) -> str:
    env = os.environ.get(env_name, "").strip()
    if env:
        return env
    return str(stored or "").strip()


def _secret_text(secret_repo: Any, key: str) -> str:
    if secret_repo is None:
        return ""
    raw = secret_repo.get(key)
    if raw is None:
        return ""
    return bytes(raw).decode("utf-8")
