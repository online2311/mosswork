import { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Button, Input } from "antd";
import { request, setAuthToken } from "../../api/request";

const consumedHandoffs = new Set<string>();

type LoginResult = {
  access_token: string;
  user: { locale?: string };
};

type Handoff = {
  phone: string;
  voucher_code?: string | null;
};

export default function PhoneLoginTab() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const [phone, setPhone] = useState("");
  const [code, setCode] = useState("");
  const [voucher, setVoucher] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [captchaToken, setCaptchaToken] = useState("");
  const [captchaMode, setCaptchaMode] = useState("unconfigured");

  useEffect(() => {
    void request<{ provider: string; site_key?: string; mock?: boolean }>("/api/auth/phone/captcha")
      .then((config) => {
        setCaptchaMode(config.mock ? "mock" : config.provider);
        if (config.provider === "turnstile" && config.site_key) {
          const script = document.createElement("script");
          script.src = "https://challenges.cloudflare.com/turnstile/v0/api.js";
          script.async = true;
          script.onload = () => {
            const host = document.getElementById("phone-turnstile");
            const widget = (window as unknown as { turnstile?: { render: (el: HTMLElement, options: { sitekey: string; callback: (token: string) => void }) => void } }).turnstile;
            if (host && widget && config.site_key) {
              widget.render(host, { sitekey: config.site_key, callback: (token) => setCaptchaToken(token) });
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
    void request<Handoff>(`/api/auth/phone/handoff?handoff_token=${encodeURIComponent(token)}`)
      .then((payload) => {
        setPhone(payload.phone);
        setVoucher(payload.voucher_code ?? "");
      })
      .catch((exc: unknown) => setError(exc instanceof Error ? exc.message : "登录链接已失效"));
    return () => meta.remove();
  }, [params]);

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
    } catch (exc: unknown) {
      setError(exc instanceof Error ? exc.message : "发送失败");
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
      setError(exc instanceof Error ? exc.message : "登录失败");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div style={{ display: "grid", gap: 12, width: "100%" }}>
      <Input placeholder="手机号" value={phone} onChange={(event) => setPhone(event.target.value)} />
      {captchaMode === "turnstile" ? <div id="phone-turnstile" /> : null}
      <Button onClick={() => void sendCode()} loading={busy}>
        获取验证码
      </Button>
      <Input placeholder="短信验证码" value={code} onChange={(event) => setCode(event.target.value)} />
      {voucher ? <p>待兑换优惠码 {voucher}</p> : null}
      {error ? <p>{error}</p> : null}
      <Button type="primary" onClick={() => void login()} loading={busy}>
        手机号登录
      </Button>
    </div>
  );
}
