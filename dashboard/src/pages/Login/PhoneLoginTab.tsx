import { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { Alert, Button, Input } from "antd";
import { KeyRound, Smartphone } from "lucide-react";
import { request, setAuthToken } from "../../api/request";
import { message } from "../../utils/antdMessage";
import styles from "./Login.module.less";

const consumedHandoffs = new Set<string>();

type LoginResult = {
  access_token: string;
  user: { locale?: string };
};

type Handoff = {
  phone: string;
  voucher_code?: string | null;
};

type TurnstileApi = {
  render: (
    el: HTMLElement,
    options: { sitekey: string; callback: (token: string) => void },
  ) => string;
  reset: (id?: string) => void;
};

export default function PhoneLoginTab() {
  const { t } = useTranslation();
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const [phone, setPhone] = useState("");
  const [code, setCode] = useState("");
  const [voucher, setVoucher] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const [captchaToken, setCaptchaToken] = useState("");
  const [captchaMode, setCaptchaMode] = useState("unconfigured");
  const widgetId = useRef<string | undefined>(undefined);

  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = window.setTimeout(
      () => setCooldown((value) => Math.max(0, value - 1)),
      1000,
    );
    return () => window.clearTimeout(timer);
  }, [cooldown]);

  useEffect(() => {
    void request<{ provider: string; site_key?: string; mock?: boolean }>(
      "/api/auth/phone/captcha",
    )
      .then((config) => {
        setCaptchaMode(config.mock ? "mock" : config.provider);
        if (config.provider === "turnstile" && config.site_key) {
          const script = document.createElement("script");
          script.src = "https://challenges.cloudflare.com/turnstile/v0/api.js";
          script.async = true;
          script.onload = () => {
            const host = document.getElementById("phone-turnstile");
            const widget = (window as unknown as { turnstile?: TurnstileApi })
              .turnstile;
            if (host && widget && config.site_key) {
              widgetId.current = widget.render(host, {
                sitekey: config.site_key,
                callback: (token) => setCaptchaToken(token),
              });
            }
          };
          document.head.append(script);
        }
      })
      .catch(() => setCaptchaMode("unconfigured"));
  }, []);

  useEffect(() => {
    const meta = document.createElement("meta");
    meta.name = "referrer";
    meta.content = "no-referrer";
    document.head.append(meta);
    const token = params.get("handoff_token");
    if (!token || consumedHandoffs.has(token)) return () => meta.remove();
    consumedHandoffs.add(token);
    void request<Handoff>(
      `/api/auth/phone/handoff?handoff_token=${encodeURIComponent(token)}`,
    )
      .then((payload) => {
        setPhone(payload.phone);
        setVoucher(payload.voucher_code ?? "");
      })
      .catch(() => setError(t("login.phone.handoffInvalid")));
    return () => meta.remove();
  }, [params, t]);

  function resetCaptcha() {
    setCaptchaToken("");
    const widget = (window as unknown as { turnstile?: TurnstileApi })
      .turnstile;
    if (widget && widgetId.current) widget.reset(widgetId.current);
  }

  async function sendCode() {
    setBusy(true);
    setError("");
    try {
      await request("/api/auth/phone/send-code", {
        method: "POST",
        body: JSON.stringify({
          phone,
          purpose: "login",
          captcha_token: captchaMode === "mock" ? "mock-ok" : captchaToken,
        }),
      });
      setCooldown(60);
      resetCaptcha();
    } catch (exc: unknown) {
      const text =
        exc instanceof Error ? exc.message : t("login.phone.sendFailed");
      setError(text);
      message.error(text);
      resetCaptcha();
    } finally {
      setBusy(false);
    }
  }

  async function login() {
    setBusy(true);
    setError("");
    try {
      const payload = await request<LoginResult>("/api/auth/phone/login", {
        method: "POST",
        body: JSON.stringify({ phone, code }),
      });
      setAuthToken(payload.access_token, true);
      if (voucher) {
        await request("/api/credits/redeem", {
          method: "POST",
          body: JSON.stringify({ voucher_code: voucher }),
        }).catch(() => undefined);
      }
      navigate("/chat");
    } catch (exc: unknown) {
      const text = exc instanceof Error ? exc.message : t("login.phone.failed");
      setError(text);
      message.error(text);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className={styles.form}>
      <Input
        prefix={
          <Smartphone
            size={16}
            style={{ color: "var(--fn-text-quaternary)" }}
          />
        }
        placeholder={t("login.phone.number")}
        size="large"
        inputMode="tel"
        value={phone}
        onChange={(event) => setPhone(event.target.value)}
        style={{ borderRadius: 8 }}
      />
      {captchaMode === "turnstile" ? (
        <div
          id="phone-turnstile"
          style={{ display: "flex", justifyContent: "center" }}
        />
      ) : null}
      <Button
        size="large"
        block
        loading={busy}
        disabled={cooldown > 0}
        onClick={() => void sendCode()}
        style={{ borderRadius: 8, height: 40 }}
      >
        {cooldown > 0
          ? t("eventClaim.resend", { seconds: cooldown })
          : t("login.phone.send")}
      </Button>
      <Input
        prefix={
          <KeyRound size={16} style={{ color: "var(--fn-text-quaternary)" }} />
        }
        placeholder={t("login.phone.code")}
        size="large"
        inputMode="numeric"
        value={code}
        onChange={(event) => setCode(event.target.value)}
        onPressEnter={() => void login()}
        style={{ borderRadius: 8 }}
      />
      {voucher ? (
        <div
          style={{
            marginTop: -8,
            fontSize: 12,
            lineHeight: 1.4,
            color: "var(--fn-text-tertiary)",
          }}
        >
          {t("login.phone.voucher", { code: voucher })}
        </div>
      ) : null}
      {error ? <Alert type="error" showIcon message={error} /> : null}
      <Button
        className={styles.submitButton}
        type="primary"
        size="large"
        block
        loading={busy}
        disabled={!phone || !code}
        onClick={() => void login()}
        style={{ borderRadius: 8, height: 40, fontWeight: 500 }}
      >
        {t("login.submit")}
      </Button>
    </div>
  );
}
