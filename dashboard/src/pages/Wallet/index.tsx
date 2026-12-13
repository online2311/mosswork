import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Alert, Button, Card, Form, Input, Table, Typography } from "antd";
import { QRCodeSVG } from "qrcode.react";
import PageShell from "../../layouts/PageShell";
import { request } from "../../api/request";
import { apiErrorMessage } from "../../utils/apiError";
import { message } from "../../utils/antdMessage";

type Summary = {
  available_cny: string;
  account_status?: string;
  reserved_micro_cny?: number;
  debt_micro_cny?: number;
  buckets?: {
    bucket: string;
    remaining_cny: string;
    expires_label?: string | null;
  }[];
};

type LedgerItem = {
  id: number;
  kind: string;
  delta_cny: string;
  created_at: number;
};
type OrderItem = { order_no: string; status: string; principal_cny: string };
type CaptchaConfig = { provider: string; site_key?: string; mock?: boolean };

export default function WalletPage() {
  const { t } = useTranslation();
  const [summary, setSummary] = useState<Summary | null>(null);
  const [ledger, setLedger] = useState<LedgerItem[]>([]);
  const [orders, setOrders] = useState<OrderItem[]>([]);
  const [statement, setStatement] = useState<LedgerItem[]>([]);
  const [pendingOrder, setPendingOrder] = useState<string | null>(null);
  const [payUrl, setPayUrl] = useState("");
  const [captcha, setCaptcha] = useState<CaptchaConfig>({
    provider: "unconfigured",
  });
  const [captchaToken, setCaptchaToken] = useState("");

  async function reload() {
    const [wallet, page, recharge] = await Promise.all([
      request<Summary>("/credits/summary"),
      request<{ items: LedgerItem[] }>("/credits/ledger?page=1&page_size=20"),
      request<{ items: OrderItem[] }>("/credits/recharge-orders"),
    ]);
    setSummary(wallet);
    setLedger(page.items);
    setOrders(recharge.items);
  }

  useEffect(() => {
    void reload().catch(() => setSummary(null));
    void request<CaptchaConfig>("/auth/phone/captcha")
      .then(setCaptcha)
      .catch(() => setCaptcha({ provider: "unconfigured" }));
  }, []);

  useEffect(() => {
    if (captcha.provider !== "turnstile" || !captcha.site_key) return;
    const script = document.createElement("script");
    script.src =
      "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
    script.async = true;
    script.onload = () => {
      const host = document.getElementById("wallet-turnstile");
      const api = (
        window as unknown as {
          turnstile?: {
            render: (
              el: HTMLElement,
              options: { sitekey: string; callback: (token: string) => void },
            ) => void;
          };
        }
      ).turnstile;
      if (host && api && captcha.site_key) {
        api.render(host, {
          sitekey: captcha.site_key,
          callback: (token) => setCaptchaToken(token),
        });
      }
    };
    document.body.appendChild(script);
  }, [captcha]);

  useEffect(() => {
    if (!pendingOrder) return;
    let ticks = 0;
    const timer = window.setInterval(() => {
      ticks += 1;
      void request<{ status: string }>(
        `/credits/recharge-orders/${pendingOrder}`,
      )
        .then(async (order) => {
          if (order.status === "credited" || order.status === "paid") {
            window.clearInterval(timer);
            message.success("充值已到账");
            setPendingOrder(null);
            setPayUrl("");
            await reload();
          } else if (ticks >= 20) {
            window.clearInterval(timer);
            message.warning("支付结果尚未确认，请稍后在充值记录中查看");
          }
        })
        .catch(() => undefined);
    }, 3000);
    return () => window.clearInterval(timer);
  }, [pendingOrder]);

  return (
    <PageShell
      title={t("pageShell.wallet.title")}
      subtitle={t("pageShell.wallet.subtitle")}
    >
      <div style={{ maxWidth: 960 }}>
        {summary?.account_status === "frozen" ? (
          <Alert
            type="warning"
            showIcon
            message="钱包已冻结"
            style={{ marginBottom: 16 }}
          />
        ) : null}
        <Card>
          <Typography.Title level={2}>
            ¥{summary?.available_cny ?? "--"}
          </Typography.Title>
          <div>
            {(summary?.buckets ?? []).map((bucket) => (
              <span key={bucket.bucket} style={{ marginRight: 16 }}>
                {bucket.bucket} ¥{bucket.remaining_cny}
                {bucket.expires_label ? `（${bucket.expires_label}）` : ""}
              </span>
            ))}
          </div>
        </Card>
        <Card title="在线充值" style={{ marginTop: 16 }}>
          <Form
            layout="inline"
            onFinish={async (values: { amount_cny: string }) => {
              try {
                const created = await request<{
                  order_no: string;
                  payment?: { code_url?: string };
                }>("/credits/recharge-orders", {
                  method: "POST",
                  headers: { "Idempotency-Key": `wallet-${Date.now()}` },
                  body: JSON.stringify({
                    amount_cny: values.amount_cny,
                    provider: "mock",
                  }),
                });
                setPendingOrder(created.order_no);
                setPayUrl(
                  created.payment?.code_url || `mock://pay/${created.order_no}`,
                );
                message.success("已创建充值单，请确认模拟支付");
                await reload();
              } catch (exc) {
                message.error(apiErrorMessage(exc, "充值失败"));
              }
            }}
          >
            <Form.Item name="amount_cny" rules={[{ required: true }]}>
              <Input placeholder="金额，例如 10.00" />
            </Form.Item>
            <Button htmlType="submit" type="primary">
              下单
            </Button>
          </Form>
          {pendingOrder ? (
            <div style={{ marginTop: 12 }}>
              <QRCodeSVG value={payUrl || pendingOrder} size={160} />
              <div>
                <Typography.Text>收银台：{payUrl}</Typography.Text>
              </div>
              <div style={{ marginTop: 8 }}>
                <Button
                  style={{ marginTop: 12 }}
                  onClick={() => {
                    void request(
                      `/credits/recharge-orders/${pendingOrder}/mock-pay`,
                      { method: "POST" },
                    )
                      .then(async () => {
                        message.success("模拟支付已到账");
                        setPendingOrder(null);
                        await reload();
                      })
                      .catch((exc: unknown) =>
                        message.error(apiErrorMessage(exc, "支付失败")),
                      );
                  }}
                >
                  确认模拟支付 {pendingOrder}
                </Button>
              </div>
            </div>
          ) : null}
        </Card>
        <Card title="充值卡兑换" style={{ marginTop: 16 }}>
          <Form
            layout="inline"
            onFinish={async (values: {
              card_no: string;
              pin: string;
              captcha_token?: string;
            }) => {
              const token =
                captcha.provider === "turnstile" || captcha.mock
                  ? captchaToken
                  : values.captcha_token || captchaToken;
              if (!token) {
                message.error("请先完成验证码");
                return;
              }
              try {
                await request("/credits/cards/redeem", {
                  method: "POST",
                  body: JSON.stringify({ ...values, captcha_token: token }),
                });
                message.success("兑换成功");
                await reload();
              } catch (exc) {
                message.error(apiErrorMessage(exc, "兑换失败"));
              }
            }}
          >
            <Form.Item name="card_no" rules={[{ required: true }]}>
              <Input placeholder="卡号" />
            </Form.Item>
            <Form.Item name="pin" rules={[{ required: true }]}>
              <Input.Password placeholder="卡密" />
            </Form.Item>
            {captcha.provider === "turnstile" && captcha.site_key ? (
              <div id="wallet-turnstile" style={{ marginRight: 8 }} />
            ) : captcha.mock || captcha.provider === "mock" ? (
              <Button
                style={{ marginRight: 8 }}
                onClick={() => setCaptchaToken("mock-ok")}
              >
                {captchaToken ? "本地验证已完成" : "完成本地验证"}
              </Button>
            ) : (
              <Form.Item name="captcha_token" rules={[{ required: true }]}>
                <Input placeholder="验证码令牌" />
              </Form.Item>
            )}
            <Button htmlType="submit">兑换</Button>
          </Form>
        </Card>
        <Card title="月账单" style={{ marginTop: 16 }}>
          <Form
            layout="inline"
            onFinish={async (values: { month: string }) => {
              try {
                const payload = await request<{ items: LedgerItem[] }>(
                  `/credits/statements?month=${encodeURIComponent(
                    values.month,
                  )}`,
                );
                setStatement(payload.items);
              } catch (exc) {
                message.error(apiErrorMessage(exc, "账单加载失败"));
              }
            }}
          >
            <Form.Item name="month" rules={[{ required: true }]}>
              <Input placeholder="YYYY-MM" />
            </Form.Item>
            <Button htmlType="submit">查看</Button>
          </Form>
          <Table
            style={{ marginTop: 16 }}
            rowKey="id"
            dataSource={statement}
            pagination={false}
            columns={[
              { title: "类型", dataIndex: "kind" },
              { title: "金额", dataIndex: "delta_cny" },
            ]}
          />
        </Card>
        <Card title="低余额提醒" style={{ marginTop: 16 }}>
          <Form
            layout="inline"
            onFinish={async (values: { low_balance_cny: string }) => {
              try {
                await request("/credits/preferences", {
                  method: "PUT",
                  body: JSON.stringify(values),
                });
                message.success("已保存阈值");
              } catch (exc) {
                message.error(apiErrorMessage(exc, "保存失败"));
              }
            }}
          >
            <Form.Item name="low_balance_cny" rules={[{ required: true }]}>
              <Input placeholder="阈值，例如 5.00" />
            </Form.Item>
            <Button htmlType="submit">保存</Button>
          </Form>
        </Card>
        <Card title="发票申请" style={{ marginTop: 16 }}>
          <Form
            layout="inline"
            onFinish={async (values: {
              title: string;
              amount_cny: string;
              order_no?: string;
            }) => {
              try {
                await request("/credits/invoices", {
                  method: "POST",
                  body: JSON.stringify(values),
                });
                message.success("已提交发票申请");
              } catch (exc) {
                message.error(apiErrorMessage(exc, "申请失败"));
              }
            }}
          >
            <Form.Item name="title" rules={[{ required: true }]}>
              <Input placeholder="抬头" />
            </Form.Item>
            <Form.Item name="amount_cny" rules={[{ required: true }]}>
              <Input placeholder="金额" />
            </Form.Item>
            <Form.Item name="order_no">
              <Input placeholder="订单号（可选）" />
            </Form.Item>
            <Button htmlType="submit">申请</Button>
          </Form>
        </Card>
        <Card title="充值记录" style={{ marginTop: 16 }}>
          <Table
            rowKey="order_no"
            dataSource={orders}
            pagination={false}
            columns={[
              { title: "单号", dataIndex: "order_no" },
              { title: "状态", dataIndex: "status" },
              { title: "本金", dataIndex: "principal_cny" },
            ]}
          />
        </Card>
        <Card title="流水" style={{ marginTop: 16 }}>
          <Table
            rowKey="id"
            dataSource={ledger}
            pagination={false}
            columns={[
              { title: "类型", dataIndex: "kind" },
              { title: "金额", dataIndex: "delta_cny" },
            ]}
          />
        </Card>
      </div>
    </PageShell>
  );
}
