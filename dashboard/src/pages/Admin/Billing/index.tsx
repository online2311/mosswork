import { useEffect, useState } from "react";
import { Button, Card, Form, Input, Table, Tabs, Typography } from "antd";
import { request } from "../../../api/request";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";

type WalletHit = {
  user_id: number;
  username: string;
  phone_masked: string | null;
};

export default function AdminBillingPage() {
  const [wallets, setWallets] = useState<WalletHit[]>([]);
  const [selectedUser, setSelectedUser] = useState<number | null>(null);
  const [walletDetail, setWalletDetail] = useState<unknown>(null);
  const [orders, setOrders] = useState<Record<string, unknown>[]>([]);
  const [cards, setCards] = useState<Record<string, unknown>[]>([]);
  const [holds, setHolds] = useState<Record<string, unknown>[]>([]);
  const [exportedPins, setExportedPins] = useState<string>("");
  const [reconcile, setReconcile] = useState<unknown>(null);

  useEffect(() => {
    void request<{ items: Record<string, unknown>[] }>(
      "/admin/finance/unsettled-usage",
    )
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
                    {
                      title: "操作",
                      render: (_value, row) => (
                        <Button
                          onClick={() => {
                            void request(`/admin/wallets/${row.user_id}`).then(
                              (detail) => {
                                setWalletDetail(detail);
                                setSelectedUser(row.user_id);
                              },
                            );
                          }}
                        >
                          详情
                        </Button>
                      ),
                    },
                  ]}
                />
                {selectedUser ? (
                  <Card
                    title={`用户 ${selectedUser}`}
                    style={{ marginTop: 16 }}
                  >
                    <pre>{JSON.stringify(walletDetail, null, 2)}</pre>
                    <Button
                      onClick={() => {
                        void request(`/admin/wallets/${selectedUser}/freeze`, {
                          method: "POST",
                          body: JSON.stringify({ reason: "operator freeze" }),
                        }).then(() => message.success("已冻结"));
                      }}
                    >
                      冻结
                    </Button>
                    <Button
                      style={{ marginLeft: 8 }}
                      onClick={() => {
                        void request(
                          `/admin/wallets/${selectedUser}/unfreeze`,
                          {
                            method: "POST",
                            body: JSON.stringify({
                              reason: "operator unfreeze",
                            }),
                          },
                        ).then(() => message.success("已解冻"));
                      }}
                    >
                      解冻
                    </Button>
                    <Form
                      style={{ marginTop: 12 }}
                      layout="inline"
                      onFinish={async (values: {
                        delta_cny: string;
                        reason: string;
                      }) => {
                        await request("/admin/credits/adjust", {
                          method: "POST",
                          body: JSON.stringify({
                            user_id: selectedUser,
                            delta_cny: values.delta_cny,
                            reason: values.reason,
                            bucket: "comp",
                            idempotency_key: `adj-${Date.now()}`,
                          }),
                        });
                        message.success("已调账");
                      }}
                    >
                      <Form.Item name="delta_cny" rules={[{ required: true }]}>
                        <Input placeholder="调账金额，可负" />
                      </Form.Item>
                      <Form.Item name="reason" rules={[{ required: true }]}>
                        <Input placeholder="原因" />
                      </Form.Item>
                      <Button htmlType="submit">调账</Button>
                    </Form>
                  </Card>
                ) : null}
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
                      const created = await request<Record<string, unknown>>(
                        "/admin/recharge-orders",
                        {
                          method: "POST",
                          body: JSON.stringify({
                            ...values,
                            proof_file_ids: ["proof"],
                            idempotency_key: `ops-${Date.now()}`,
                          }),
                        },
                      );
                      setOrders((current) => [created, ...current]);
                      message.success("已建单");
                    } catch (exc) {
                      message.error(apiErrorMessage(exc, "建单失败"));
                    }
                  }}
                >
                  <Form.Item
                    name="user_id"
                    label="用户 ID"
                    rules={[{ required: true }]}
                  >
                    <Input />
                  </Form.Item>
                  <Form.Item
                    name="principal_cny"
                    label="本金"
                    rules={[{ required: true }]}
                  >
                    <Input />
                  </Form.Item>
                  <Form.Item
                    name="paid_cny"
                    label="实收"
                    rules={[{ required: true }]}
                  >
                    <Input />
                  </Form.Item>
                  <Form.Item
                    name="method"
                    label="方式"
                    initialValue="bank_transfer"
                  >
                    <Input />
                  </Form.Item>
                  <Form.Item
                    name="payment_ref"
                    label="流水号"
                    rules={[{ required: true }]}
                  >
                    <Input />
                  </Form.Item>
                  <Form.Item
                    name="payer_name"
                    label="付款方"
                    rules={[{ required: true }]}
                  >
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
                    { title: "ID", dataIndex: "id" },
                    {
                      title: "操作",
                      render: (_value, row) => (
                        <Button
                          onClick={() => {
                            void request(
                              `/admin/recharge-orders/${String(
                                row.id,
                              )}/confirm-paid`,
                              {
                                method: "POST",
                              },
                            )
                              .then(() => message.success("已确认到账"))
                              .catch((exc: unknown) =>
                                message.error(apiErrorMessage(exc, "确认失败")),
                              );
                          }}
                        >
                          确认到账
                        </Button>
                      ),
                    },
                  ]}
                />
                <Form
                  style={{ marginTop: 16 }}
                  layout="inline"
                  onFinish={async (values: { refund_id: string }) => {
                    await request(
                      `/admin/refunds/${values.refund_id}/approve`,
                      { method: "POST" },
                    );
                    message.success("已审批退款");
                  }}
                >
                  <Form.Item name="refund_id" rules={[{ required: true }]}>
                    <Input placeholder="退款单 ID" />
                  </Form.Item>
                  <Button htmlType="submit">审批退款</Button>
                </Form>
              </Card>
            ),
          },
          {
            key: "cards",
            label: "充值卡",
            children: (
              <Card>
                <Form
                  layout="inline"
                  onFinish={async (values: Record<string, string>) => {
                    const created = await request<{ id: number }>(
                      "/admin/card-batches",
                      {
                        method: "POST",
                        body: JSON.stringify(values),
                      },
                    );
                    const exported = await request<{
                      pins: { card_no: string; pin: string }[];
                    }>(`/admin/card-batches/${created.id}/export`, {
                      method: "POST",
                    });
                    setExportedPins(
                      exported.pins
                        .map((item) => `${item.card_no},${item.pin}`)
                        .join("\n"),
                    );
                    message.success("已制卡并一次性导出卡密");
                  }}
                >
                  <Form.Item name="face_value_cny" initialValue="10.00">
                    <Input placeholder="面值" />
                  </Form.Item>
                  <Form.Item name="sale_price_cny" initialValue="10.00">
                    <Input placeholder="售价" />
                  </Form.Item>
                  <Form.Item name="quantity" initialValue="1">
                    <Input placeholder="数量" />
                  </Form.Item>
                  <Form.Item name="brand_code" initialValue="1234">
                    <Input placeholder="品牌码" />
                  </Form.Item>
                  <Button htmlType="submit" type="primary">
                    制卡并导出
                  </Button>
                </Form>
                {exportedPins ? (
                  <Typography.Paragraph copyable style={{ marginTop: 12 }}>
                    {exportedPins}
                  </Typography.Paragraph>
                ) : null}
                <Form
                  style={{ marginTop: 12 }}
                  layout="inline"
                  onFinish={async (values: { card_no: string }) => {
                    await request(`/admin/cards/${values.card_no}/loss`, {
                      method: "POST",
                    });
                    message.success("已挂失");
                  }}
                >
                  <Form.Item name="card_no" rules={[{ required: true }]}>
                    <Input placeholder="挂失卡号" />
                  </Form.Item>
                  <Button htmlType="submit">挂失</Button>
                </Form>
                <Form
                  style={{ marginTop: 12 }}
                  layout="inline"
                  onFinish={async (values: {
                    card_no: string;
                    payee_name: string;
                  }) => {
                    await request(`/admin/cards/${values.card_no}/return`, {
                      method: "POST",
                      body: JSON.stringify({
                        identity_verified: true,
                        payee_name: values.payee_name,
                        payout_method: "original",
                      }),
                    });
                    message.success("已登记退卡");
                  }}
                >
                  <Form.Item name="card_no" rules={[{ required: true }]}>
                    <Input placeholder="退卡卡号" />
                  </Form.Item>
                  <Form.Item name="payee_name" rules={[{ required: true }]}>
                    <Input placeholder="收款人" />
                  </Form.Item>
                  <Button htmlType="submit">退卡</Button>
                </Form>
                <Button
                  style={{ marginTop: 12 }}
                  onClick={() => {
                    void request<{ items: Record<string, unknown>[] }>(
                      "/admin/cards?q=",
                    )
                      .then((payload) => setCards(payload.items))
                      .catch((exc: unknown) =>
                        message.error(apiErrorMessage(exc, "查询失败")),
                      );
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
                <Form
                  layout="vertical"
                  onFinish={async (values: Record<string, string>) => {
                    try {
                      await request("/admin/pricing", {
                        method: "PUT",
                        body: JSON.stringify({
                          model_ref: values.model_ref,
                          input_cny_per_1m: values.input_cny_per_1m,
                          output_cny_per_1m: values.output_cny_per_1m,
                          cost_input_cny_per_1m:
                            values.cost_input_cny_per_1m || null,
                          cost_output_cny_per_1m:
                            values.cost_output_cny_per_1m || null,
                          unit_price_cny: values.unit_price_cny || null,
                          hold_cap_cny: values.hold_cap_cny || null,
                          effective_to: values.effective_to
                            ? Number(values.effective_to)
                            : null,
                          currency_note: values.currency_note || null,
                          override_reason: values.override_reason || null,
                        }),
                      });
                      message.success("已保存计价");
                    } catch (exc) {
                      message.error(apiErrorMessage(exc, "保存失败"));
                    }
                  }}
                >
                  <Form.Item
                    name="model_ref"
                    label="模型"
                    rules={[{ required: true }]}
                  >
                    <Input />
                  </Form.Item>
                  <Form.Item
                    name="input_cny_per_1m"
                    label="输入单价 / 百万"
                    rules={[{ required: true }]}
                  >
                    <Input />
                  </Form.Item>
                  <Form.Item
                    name="output_cny_per_1m"
                    label="输出单价 / 百万"
                    rules={[{ required: true }]}
                  >
                    <Input />
                  </Form.Item>
                  <Form.Item name="cost_input_cny_per_1m" label="输入成本">
                    <Input />
                  </Form.Item>
                  <Form.Item name="cost_output_cny_per_1m" label="输出成本">
                    <Input />
                  </Form.Item>
                  <Form.Item name="unit_price_cny" label="插件单价">
                    <Input />
                  </Form.Item>
                  <Form.Item name="hold_cap_cny" label="预占上限">
                    <Input />
                  </Form.Item>
                  <Form.Item name="effective_to" label="失效时间（unix）">
                    <Input />
                  </Form.Item>
                  <Form.Item name="currency_note" label="币种说明">
                    <Input />
                  </Form.Item>
                  <Form.Item name="override_reason" label="改价原因">
                    <Input />
                  </Form.Item>
                  <Button htmlType="submit" type="primary">
                    保存计价
                  </Button>
                </Form>
              </Card>
            ),
          },
          {
            key: "reconcile",
            label: "对账",
            children: (
              <Card>
                <Button
                  onClick={() => {
                    void request("/admin/finance/reconciliation")
                      .then((payload) => setReconcile(payload))
                      .catch((exc: unknown) =>
                        message.error(apiErrorMessage(exc, "对账失败")),
                      );
                  }}
                >
                  刷新三口径对账
                </Button>
                <pre>{JSON.stringify(reconcile, null, 2)}</pre>
              </Card>
            ),
          },
        ]}
      />
    </div>
  );
}
