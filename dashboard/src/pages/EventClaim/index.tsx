import { useEffect, useRef, useState } from "react";
import { useParams } from "react-router-dom";
import { request } from "../../api/request";

type VoucherView = {
  campaign: {
    name: string;
    subtitle?: string | null;
    amount_cny: string;
    valid_days: number;
    status: string;
  };
  voucher: { status: string; can_claim: boolean; can_recover: boolean };
  captcha: { provider: string; site_key?: string; mock?: boolean };
};

type ClaimResult = {
  voucher_code: string;
  status: string;
  auto_redeemed: boolean;
  amount_cny: string;
  web_login_url: string;
  client_downloads: { macos_url: string; windows_url: string; version: string };
};

type TurnstileApi = {
  render: (
    el: HTMLElement,
    options: { sitekey: string; callback: (token: string) => void },
  ) => string;
  reset: (id?: string) => void;
};

function turnstileApi(): TurnstileApi | undefined {
  return (window as unknown as { turnstile?: TurnstileApi }).turnstile;
}

function useNoReferrer() {
  useEffect(() => {
    const meta = document.createElement("meta");
    meta.name = "referrer";
    meta.content = "no-referrer";
    document.head.append(meta);
    return () => meta.remove();
  }, []);
}

export default function EventClaimPage() {
  const { qrToken = "" } = useParams();
  useNoReferrer();
  const [view, setView] = useState<VoucherView | null>(null);
  const [error, setError] = useState("");
  const [phone, setPhone] = useState("");
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const [captchaToken, setCaptchaToken] = useState("");
  const [result, setResult] = useState<ClaimResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const widgetId = useRef<string | undefined>(undefined);

  useEffect(() => {
    void request<VoucherView>(`/api/public/events/vouchers/${qrToken}`)
      .then(setView)
      .catch((exc: unknown) => setError(exc instanceof Error ? exc.message : "无法打开礼卡"));
  }, [qrToken]);

  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = window.setTimeout(() => setCooldown((value) => Math.max(0, value - 1)), 1000);
    return () => window.clearTimeout(timer);
  }, [cooldown]);

  useEffect(() => {
    if (!view || view.captcha.provider !== "turnstile" || !view.captcha.site_key) return;
    const script = document.createElement("script");
    script.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
    script.async = true;
    script.onload = () => {
      const host = document.getElementById("turnstile-host");
      const api = turnstileApi();
      if (host && api && view.captcha.site_key) {
        widgetId.current = api.render(host, {
          sitekey: view.captcha.site_key,
          callback: (token) => setCaptchaToken(token),
        });
      }
    };
    document.head.append(script);
    return () => script.remove();
  }, [view]);

  function resetCaptcha() {
    setCaptchaToken("");
    const api = turnstileApi();
    if (api && widgetId.current) api.reset(widgetId.current);
  }

  async function sendCode() {
    setBusy(true);
    setError("");
    try {
      await request("/api/auth/phone/send-code", {
        method: "POST",
        body: JSON.stringify({
          phone,
          purpose: "event_claim",
          captcha_token: view?.captcha.mock ? "mock-ok" : captchaToken,
        }),
      });
      setCooldown(60);
      resetCaptcha();
    } catch (exc: unknown) {
      setError(exc instanceof Error ? exc.message : "验证码发送失败");
      resetCaptcha();
    } finally {
      setBusy(false);
    }
  }

  async function claim() {
    setBusy(true);
    setError("");
    try {
      const payload = await request<ClaimResult>("/api/public/events/claim", {
        method: "POST",
        body: JSON.stringify({
          qr_token: qrToken,
          phone,
          code,
          display_name: name || undefined,
        }),
      });
      setResult(payload);
    } catch (exc: unknown) {
      setError(exc instanceof Error ? exc.message : "领取失败");
    } finally {
      setBusy(false);
    }
  }

  const status = view?.voucher.status;
  const blocked =
    status === "expired" ||
    status === "revoked" ||
    view?.campaign.status === "ended" ||
    view?.campaign.status === "paused";
  const takenByOther = status === "claimed" || status === "redeemed";
  const showForm = Boolean(view && (view.voucher.can_claim || view.voucher.can_recover) && !result && !blocked);

  return (
    <main
      style={{
        minHeight: "100dvh",
        boxSizing: "border-box",
        display: "flex",
        justifyContent: "center",
        padding: "max(16px, env(safe-area-inset-top)) 16px max(24px, env(safe-area-inset-bottom))",
        background: "#f4f6f8",
        fontFamily: "system-ui, sans-serif",
      }}
    >
      <section style={{ width: "100%", maxWidth: 440, display: "grid", gap: 16, alignContent: "start" }}>
        <h1 style={{ fontSize: "clamp(24px, 6vw, 32px)", margin: 0 }}>{view?.campaign.name ?? "活动礼卡"}</h1>
        {view?.campaign.subtitle ? <p style={{ margin: 0, color: "#555" }}>{view.campaign.subtitle}</p> : null}
        {view ? (
          <p style={{ margin: 0 }}>
            面额 ¥{view.campaign.amount_cny} · 兑换后 {view.campaign.valid_days} 天
          </p>
        ) : null}
        {blocked ? (
          <p role="status">
            {status === "revoked" ? "这张礼卡已作废。" : "活动已结束或礼卡已失效。"}
          </p>
        ) : null}
        {result ? (
          <div style={{ display: "grid", gap: 8 }}>
            <strong style={{ fontSize: 28, letterSpacing: 1 }}>{result.voucher_code}</strong>
            <button
              type="button"
              onClick={() => void navigator.clipboard.writeText(result.voucher_code)}
            >
              复制优惠码
            </button>
            <p>{result.auto_redeemed ? "额度已自动到账" : "请在登录后兑换"} · {result.status}</p>
            <a href={result.web_login_url}>打开网页端</a>
            <a href={result.client_downloads.macos_url}>下载 macOS</a>
            <a href={result.client_downloads.windows_url}>下载 Windows</a>
          </div>
        ) : null}
        {showForm ? (
          <form
            style={{ display: "grid", gap: 10 }}
            onSubmit={(event) => {
              event.preventDefault();
              void claim();
            }}
          >
            <p>
              {view?.voucher.can_recover
                ? "本人已领？验证手机号找回优惠码"
                : takenByOther
                  ? "这张卡已被领取。如果是你领的，验证手机号即可找回。"
                  : "手机号领取"}
            </p>
            <input
              placeholder="姓名（可选）"
              value={name}
              onChange={(event) => setName(event.target.value)}
              style={{ fontSize: 16, padding: 10 }}
            />
            <input
              placeholder="手机号"
              inputMode="tel"
              value={phone}
              onChange={(event) => setPhone(event.target.value)}
              style={{ fontSize: 16, padding: 10 }}
            />
            {view?.captcha.provider === "turnstile" ? <div id="turnstile-host" /> : null}
            {view?.captcha.mock ? <p>本地校验已开启，将使用测试令牌。</p> : null}
            <button type="button" disabled={busy || cooldown > 0} onClick={() => void sendCode()}>
              {cooldown > 0 ? `${cooldown} 秒后可重发` : "获取验证码"}
            </button>
            <input
              placeholder="短信验证码"
              inputMode="numeric"
              value={code}
              onChange={(event) => setCode(event.target.value)}
              style={{ fontSize: 16, padding: 10 }}
            />
            <button type="submit" disabled={busy}>
              {view?.voucher.can_recover ? "找回优惠码" : "领取"}
            </button>
          </form>
        ) : null}
        {!view && !error ? <p>正在打开礼卡…</p> : null}
        {error ? <p role="alert">{error}</p> : null}
      </section>
    </main>
  );
}
