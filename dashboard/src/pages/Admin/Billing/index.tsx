import { useEffect, useState } from "react";
import { Button, Card, Form, Input, Table, Tabs, Typography } from "antd";
import { request } from "../../../api/request";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";

type WalletHit = { user_id: number; username: string; phone_masked: string | null };

export default function AdminBillingPage() {
  const [wallets, setWallets] = useState<WalletHit[]>([]);
  const [orders, setOrders] = useState<Record<string, unknown>[]>([]);
  const [cards, setCards] = useState<Record<string, unknown>[]>([]);
  const [holds, setHolds] = useState<Record<string, unknown>[]>([]);

  useEffect(() => {
    void request<{ items: Record<string, unknown>[] }>("/admin/finance/unsettled-usage")
      .then((payload) => setHolds(payload.items))
      .catch(() => setHolds([]));
  }, []);

  return (
    <div style={{ padding: 24 }}>
      <Typography.Title level={3}>钱包与财务</Typography.Title>
      <Tabs
        items={[
          {
            key: "wallets",
            label: "钱包",
            children: (
              <Card>
                <Form
                  layout="inline"
                  onFinish={async (values: { q: string }) => {
                    const payload = await request<{ items: WalletHit[] }>(
                      `/admin/wallets?q=${encodeURIComponent(values.q)}`,
                    );
                    setWallets(payload.items);
                  }}
                >
                  <Form.Item name="q" rules={[{ required: true }]}>
                    <Input placeholder="手机号 / 用户 ID / 流水号" />
                  </Form.Item>
                  <Button htmlType="submit" type="primary">
                    查询
                  </Button>
                </Form>
                <Table
                  style={{ marginTop: 16 }}
                  rowKey="user_id"
                  dataSource={wallets}
                  pagination={false}
                  columns={[
                    { title: "用户", dataIndex: "user_id" },
                    { title: "账号", dataIndex: "username" },
                    { title: "手机", dataIndex: "phone_masked" },
                  ]}
                />
              </Card>
            ),
          },
          {
            key: "orders",
            label: "充值单",
            children: (
              <Card>
                <Form
                  layout="vertical"
                  onFinish={async (values: Record<string, string>) => {
                    try {
                      const created = await request<Record<string, unknown>>("/admin/recharge-orders", {
                        method: "POST",
                        body: JSON.stringify({
                          ...values,
                          proof_file_ids: ["proof"],
                          idempotency_key: `ops-${Date.now()}`,
                        }),
                      });
                      setOrders((current) => [created, ...current]);
                      message.success("已建单");
                    } catch (exc) {
                      message.error(apiErrorMessage(exc, "建单失败"));
                    }
                  }}
                >
                  <Form.Item name="user_id" label="用户 ID" rules={[{ required: true }]}>
                    <Input />
                  </Form.Item>
                  <Form.Item name="principal_cny" label="本金" rules={[{ required: true }]}>
                    <Input />
                  </Form.Item>
                  <Form.Item name="paid_cny" label="实收" rules={[{ required: true }]}>
                    <Input />
                  </Form.Item>
                  <Form.Item name="method" label="方式" initialValue="bank_transfer">
                    <Input />
                  </Form.Item>
                  <Form.Item name="payment_ref" label="流水号" rules={[{ required: true }]}>
                    <Input />
                  </Form.Item>
                  <Form.Item name="payer_name" label="付款方" rules={[{ required: true }]}>
                    <Input />
                  </Form.Item>
                  <Button htmlType="submit" type="primary">
                    新建后台充值
                  </Button>
                </Form>
                <Table
                  style={{ marginTop: 16 }}
                  rowKey={(row) => String(row.order_no)}
                  dataSource={orders}
                  pagination={false}
                  columns={[
                    { title: "单号", dataIndex: "order_no" },
                    { title: "状态", dataIndex: "status" },
                  ]}
                />
              </Card>
            ),
          },
          {
            key: "cards",
            label: "充值卡",
            children: (
              <Card>
                <Button
                  onClick={() => {
                    void request<{ items: Record<string, unknown>[] }>("/admin/cards?q=")
                      .then((payload) => setCards(payload.items))
                      .catch((exc: unknown) => message.error(apiErrorMessage(exc, "查询失败")));
                  }}
                >
                  刷新
                </Button>
                <Table
                  style={{ marginTop: 16 }}
                  rowKey={(row) => String(row.card_no)}
                  dataSource={cards}
                  pagination={false}
                  columns={[
                    { title: "卡号", dataIndex: "card_no" },
                    { title: "状态", dataIndex: "status" },
                  ]}
                />
              </Card>
            ),
          },
          {
            key: "holds",
            label: "未结算",
            children: (
              <Card>
                <Table
                  rowKey={(row) => String(row.id)}
                  dataSource={holds}
                  pagination={false}
                  columns={[
                    { title: "Hold", dataIndex: "id" },
                    { title: "模型", dataIndex: "model_ref" },
                    { title: "错误", dataIndex: "last_error" },
                  ]}
                />
              </Card>
            ),
          },
          {
            key: "pricing",
            label: "计价",
            children: (
              <Card>
                <Typography.Paragraph>
                  售价与成本在「活动与额度」计价表维护。已锁定版本不可覆盖，缓存单价按当前生效版本的微元继承。
                </Typography.Paragraph>
              </Card>
            ),
          },
        ]}
      />
    </div>
  );
}
