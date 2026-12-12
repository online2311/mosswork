import { useEffect, useState } from "react";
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

declare global {
  interface Window {
    turnstile?: {
      render: (
        el: HTMLElement,
        options: {
          sitekey: string;
          callback: (token: string) => void;
        },
      ) => string;
    };
  }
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

  useEffect(() => {
    void request<VoucherView>(`/api/public/events/vouchers/${qrToken}`)
      .then(setView)
      .catch((exc: unknown) => setError(exc instanceof Error ? exc.message : "无法打开礼卡"));
  }, [qrToken]);

  useEffect(() => {
    if (!view || view.captcha.provider !== "turnstile" || !view.captcha.site_key) return;
    const script = document.createElement("script");
    script.src = "https://challenges.cloudflare.com/turnstile/v0/api.js";
    script.async = true;
    script.onload = () => {
      const host = document.getElementById("turnstile-host");
      if (host && window.turnstile && view.captcha.site_key) {
        window.turnstile.render(host, {
          sitekey: view.captcha.site_key,
          callback: (token) => setCaptchaToken(token),
        });
      }
    };
    document.head.append(script);
    return () => script.remove();
  }, [view]);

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
    } catch (exc: unknown) {
      setError(exc instanceof Error ? exc.message : "验证码发送失败");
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
          captcha_token: view?.captcha.mock ? "mock-ok" : captchaToken,
        }),
      });
      setResult(payload);
    } catch (exc: unknown) {
      setError(exc instanceof Error ? exc.message : "领取失败");
    } finally {
      setBusy(false);
    }
  }

  const showForm = Boolean(view && (view.voucher.can_claim || view.voucher.can_recover) && !result);

  return (
    <main
      style={{
        minHeight: "100dvh",
        display: "flex",
        justifyContent: "center",
        padding: 24,
        background: "var(--fn-bg-layout, #f6f7f9)",
      }}
    >
      <section style={{ width: "100%", maxWidth: 420, display: "grid", gap: 16 }}>
        <h1 style={{ fontSize: 28, margin: 0 }}>{view?.campaign.name ?? "活动礼卡"}</h1>
        <p style={{ margin: 0, color: "#555" }}>{view?.campaign.subtitle}</p>
        {view ? (
          <p style={{ margin: 0 }}>
            面额 ¥{view.campaign.amount_cny} · 兑换后 {view.campaign.valid_days} 天
          </p>
        ) : null}
        {result ? (
          <div style={{ display: "grid", gap: 8 }}>
            <strong style={{ fontSize: 28 }}>{result.voucher_code}</strong>
            <p>{result.auto_redeemed ? "额度已自动到账" : "请在登录后兑换"} · {result.status}</p>
            <a href={result.web_login_url}>打开网页端</a>
            <a href={result.client_downloads.macos_url}>下载 macOS</a>
            <a href={result.client_downloads.windows_url}>下载 Windows</a>
          </div>
        ) : null}
        {showForm ? (
          <form
            style={{ display: "grid", gap: 8 }}
            onSubmit={(event) => {
              event.preventDefault();
              void claim();
            }}
          >
            <p>{view?.voucher.can_recover ? "本人已领？验证手机号找回优惠码" : "手机号领取"}</p>
            <input placeholder="姓名（可选）" value={name} onChange={(e) => setName(e.target.value)} />
            <input placeholder="手机号" value={phone} onChange={(e) => setPhone(e.target.value)} />
            {view?.captcha.provider === "turnstile" ? <div id="turnstile-host" /> : null}
            {view?.captcha.mock ? <p>本地校验已开启，将使用测试令牌。</p> : null}
            <button type="button" disabled={busy} onClick={() => void sendCode()}>
              获取验证码
            </button>
            <input placeholder="短信验证码" value={code} onChange={(e) => setCode(e.target.value)} />
            <button type="submit" disabled={busy}>
              {view?.voucher.can_recover ? "找回优惠码" : "领取"}
            </button>
          </form>
        ) : null}
        {error ? <p role="alert">{error}</p> : null}
      </section>
    </main>
  );
}
