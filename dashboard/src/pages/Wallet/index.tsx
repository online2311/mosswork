import { useEffect, useState } from "react";
import { Alert, Button, Card, Form, Input, Table, Typography } from "antd";
import { request } from "../../api/request";
import { apiErrorMessage } from "../../utils/apiError";
import { message } from "../../utils/antdMessage";

type Summary = {
  available_cny: string;
  account_status?: string;
  reserved_micro_cny?: number;
  debt_micro_cny?: number;
  buckets?: { bucket: string; remaining_cny: string; expires_label?: string | null }[];
};

type LedgerItem = { id: number; kind: string; delta_cny: string; created_at: number };

export default function WalletPage() {
  const [summary, setSummary] = useState<Summary | null>(null);
  const [ledger, setLedger] = useState<LedgerItem[]>([]);
  const [orders, setOrders] = useState<{ order_no: string; status: string; principal_cny: string }[]>([]);

  async function reload() {
    const [wallet, page, recharge] = await Promise.all([
      request<Summary>("/credits/summary"),
      request<{ items: LedgerItem[] }>("/credits/ledger?page=1&page_size=20"),
      request<{ items: { order_no: string; status: string; principal_cny: string }[] }>(
        "/credits/recharge-orders",
      ),
    ]);
    setSummary(wallet);
    setLedger(page.items);
    setOrders(recharge.items);
  }

  useEffect(() => {
    void reload().catch(() => setSummary(null));
  }, []);

  return (
    <div style={{ padding: 24, maxWidth: 960 }}>
      <Typography.Title level={3}>钱包</Typography.Title>
      {summary?.account_status === "frozen" ? (
        <Alert type="warning" showIcon message="钱包已冻结" style={{ marginBottom: 16 }} />
      ) : null}
      <Card>
        <Typography.Title level={2}>¥{summary?.available_cny ?? "--"}</Typography.Title>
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
              await request("/credits/recharge-orders", {
                method: "POST",
                headers: { "Idempotency-Key": `wallet-${Date.now()}` },
                body: JSON.stringify({ amount_cny: values.amount_cny, provider: "mock" }),
              });
              message.success("已创建充值单");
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
            充值
          </Button>
        </Form>
      </Card>
      <Card title="充值卡兑换" style={{ marginTop: 16 }}>
        <Form
          layout="inline"
          onFinish={async (values: { card_no: string; pin: string }) => {
            try {
              await request("/credits/cards/redeem", {
                method: "POST",
                body: JSON.stringify({ ...values, captcha_token: "mock-ok" }),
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
          <Button htmlType="submit">兑换</Button>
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
  );
}
