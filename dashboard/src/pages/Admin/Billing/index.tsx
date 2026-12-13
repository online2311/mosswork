import { useEffect, useState } from "react";
import {
  Button,
  Card,
  Checkbox,
  Descriptions,
  Form,
  Input,
  Modal,
  Popconfirm,
  Table,
  Tabs,
  Typography,
} from "antd";
import { getApiUrl } from "../../../api/config";
import { getAuthToken, request } from "../../../api/request";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../../utils/formatMessageTime";

type WalletHit = {
  user_id: number;
  username: string;
  phone_masked: string | null;
};

type WalletDetail = {
  summary?: {
    available_cny?: string;
    reserved_micro_cny?: number;
    debt_micro_cny?: number;
    account_status?: string;
    low_balance_alert?: boolean;
    buckets?: { bucket: string; remaining_cny: string }[];
  };
  recharge_orders?: {
    order_no: string;
    status: string;
    principal_cny: string;
  }[];
};

type PriceRow = {
  id: number;
  model_ref: string;
  input_cny_per_1m: string;
  output_cny_per_1m: string;
  cost_input_cny_per_1m?: string;
  cost_output_cny_per_1m?: string;
  hold_cap_cny?: string | null;
  unit_price_cny?: string | null;
  cost_unit_price_cny?: string | null;
  enabled: boolean;
  effective_from: number;
};

type ReconcileBucket = {
  ledger_micro_cny: number;
  remaining_micro_cny: number;
  error_micro_cny: number;
};

type ReconcileReport = {
  conservation_ok?: boolean;
  conservation_error_micro_cny?: number;
  ledger_delta_micro_cny?: number;
  active_remaining_micro_cny?: number;
  debt_side_delta_micro_cny?: number;
  debt_accounts_micro_cny?: number;
  debt_side_error_micro_cny?: number;
  global_conservation_error_micro_cny?: number;
  buckets?: Record<string, ReconcileBucket>;
};

export default function AdminBillingPage() {
  const [wallets, setWallets] = useState<WalletHit[]>([]);
  const [selectedUser, setSelectedUser] = useState<number | null>(null);
  const [walletDetail, setWalletDetail] = useState<WalletDetail | null>(null);
  const [orders, setOrders] = useState<Record<string, unknown>[]>([]);
  const [cards, setCards] = useState<Record<string, unknown>[]>([]);
  const [holds, setHolds] = useState<Record<string, unknown>[]>([]);
  const [exportedPins, setExportedPins] = useState<string>("");
  const [reconcile, setReconcile] = useState<ReconcileReport | null>(null);
  const [refunds, setRefunds] = useState<Record<string, unknown>[]>([]);
  const [approvals, setApprovals] = useState<Record<string, unknown>[]>([]);
  const [prices, setPrices] = useState<PriceRow[]>([]);
  const [pricingForm] = Form.useForm();
  const [payoutTarget, setPayoutTarget] = useState<string | null>(null);
  const [payoutRef, setPayoutRef] = useState("");
  const [rejectTarget, setRejectTarget] = useState<string | null>(null);
  const [rejectReason, setRejectReason] = useState("");
  const timeZone = useServerTimezone();

  function loadOrders() {
    void Promise.all([
      request<{ items: Record<string, unknown>[] }>("/admin/recharge-orders"),
      request<{ items: Record<string, unknown>[] }>("/admin/refunds"),
      request<{ items: Record<string, unknown>[] }>("/admin/approvals"),
    ])
      .then(([orderPage, refundPage, approvalPage]) => {
        setOrders(orderPage.items);
        setRefunds(refundPage.items);
        setApprovals(approvalPage.items);
      })
      .catch((exc: unknown) => message.error(apiErrorMessage(exc, "加载失败")));
  }

  function loadCards() {
    void request<{ items: Record<string, unknown>[] }>("/admin/cards?q=")
      .then((payload) => setCards(payload.items))
      .catch(() => setCards([]));
  }

  function loadHolds() {
    void request<{ items: Record<string, unknown>[] }>(
      "/admin/finance/unsettled-usage",
    )
      .then((payload) => setHolds(payload.items))
      .catch(() => setHolds([]));
  }

  function loadPrices() {
    void request<{ items: PriceRow[] }>("/admin/pricing")
      .then((payload) => setPrices(payload.items))
      .catch(() => setPrices([]));
  }

  function loadReconcile() {
    void request<ReconcileReport>("/admin/finance/reconciliation")
      .then((payload) => setReconcile(payload))
      .catch((exc: unknown) => message.error(apiErrorMessage(exc, "对账失败")));
  }

  useEffect(() => {
    loadHolds();
  }, []);

  return (
    <div style={{ padding: 24 }}>
      <Typography.Title level={3}>钱包与财务</Typography.Title>
      <Tabs
        onChange={(key) => {
          if (key === "orders") loadOrders();
          if (key === "cards") loadCards();
          if (key === "holds") loadHolds();
          if (key === "pricing") loadPrices();
          if (key === "reconcile") loadReconcile();
        }}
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
                            void request<WalletDetail>(
                              `/admin/wallets/${row.user_id}`,
                            ).then((detail) => {
                              setWalletDetail(detail);
                              setSelectedUser(row.user_id);
                            });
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
                    <Descriptions size="small" column={2}>
                      <Descriptions.Item label="可用余额">
                        ¥{walletDetail?.summary?.available_cny ?? "--"}
                      </Descriptions.Item>
                      <Descriptions.Item label="账户状态">
                        {walletDetail?.summary?.account_status ?? "--"}
                      </Descriptions.Item>
                      <Descriptions.Item label="预占">
                        {walletDetail?.summary?.reserved_micro_cny ?? 0}
                      </Descriptions.Item>
                      <Descriptions.Item label="欠款">
                        {walletDetail?.summary?.debt_micro_cny ?? 0}
                      </Descriptions.Item>
                    </Descriptions>
                    <Table
                      style={{ marginTop: 12 }}
                      size="small"
                      pagination={false}
                      rowKey="bucket"
                      dataSource={walletDetail?.summary?.buckets ?? []}
                      columns={[
                        { title: "分桶", dataIndex: "bucket" },
                        { title: "余额", dataIndex: "remaining_cny" },
                      ]}
                    />
                    <Table
                      style={{ marginTop: 12 }}
                      size="small"
                      pagination={false}
                      rowKey="order_no"
                      dataSource={walletDetail?.recharge_orders ?? []}
                      columns={[
                        { title: "充值单", dataIndex: "order_no" },
                        { title: "状态", dataIndex: "status" },
                        { title: "本金", dataIndex: "principal_cny" },
                      ]}
                    />
                    <Popconfirm
                      title="确认冻结该钱包？"
                      onConfirm={() => {
                        void request(`/admin/wallets/${selectedUser}/freeze`, {
                          method: "POST",
                          body: JSON.stringify({ reason: "operator freeze" }),
                        }).then(() => message.success("已冻结"));
                      }}
                    >
                      <Button style={{ marginTop: 12 }}>冻结</Button>
                    </Popconfirm>
                    <Popconfirm
                      title="确认解冻该钱包？"
                      onConfirm={() => {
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
                      <Button style={{ marginLeft: 8 }}>解冻</Button>
                    </Popconfirm>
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
                            proof_file_ids: String(values.proof_ids || "")
                              .split(/[,，\s]+/)
                              .map((item) => item.trim())
                              .filter(Boolean),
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
                  <Form.Item
                    name="proof_ids"
                    label="凭证 ID 或说明"
                    rules={[{ required: true }]}
                  >
                    <Input placeholder="多个凭证用逗号分隔" />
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
                <Button
                  style={{ marginTop: 16 }}
                  onClick={() => {
                    void Promise.all([
                      request<{ items: Record<string, unknown>[] }>(
                        "/admin/recharge-orders",
                      ),
                      request<{ items: Record<string, unknown>[] }>(
                        "/admin/refunds",
                      ),
                      request<{ items: Record<string, unknown>[] }>(
                        "/admin/approvals",
                      ),
                    ]).then(([orderPage, refundPage, approvalPage]) => {
                      setOrders(orderPage.items);
                      setRefunds(refundPage.items);
                      setApprovals(approvalPage.items);
                    });
                  }}
                >
                  刷新订单、退款与复核
                </Button>
                <Table
                  style={{ marginTop: 16 }}
                  rowKey={(row) => String(row.id)}
                  dataSource={refunds}
                  pagination={false}
                  columns={[
                    { title: "退款", dataIndex: "refund_no" },
                    { title: "状态", dataIndex: "status" },
                    { title: "金额", dataIndex: "amount_cny" },
                    { title: "申请人", dataIndex: "requested_by" },
                    {
                      title: "操作",
                      render: (_value, row) => (
                        <>
                          <Button
                            onClick={() => {
                              void request(
                                `/admin/refunds/${String(row.id)}/approve`,
                                {
                                  method: "POST",
                                },
                              )
                                .then(() => message.success("已批准"))
                                .catch((exc: unknown) =>
                                  message.error(
                                    apiErrorMessage(exc, "批准失败"),
                                  ),
                                );
                            }}
                          >
                            批准
                          </Button>
                          <Button
                            style={{ marginLeft: 8 }}
                            onClick={() => {
                              setPayoutRef("");
                              setPayoutTarget(String(row.id));
                            }}
                          >
                            登记打款
                          </Button>
                          <Button
                            style={{ marginLeft: 8 }}
                            onClick={() => {
                              void request(
                                `/admin/refunds/${String(row.id)}/reject`,
                                {
                                  method: "POST",
                                },
                              ).then(() => message.success("已拒绝"));
                            }}
                          >
                            拒绝
                          </Button>
                        </>
                      ),
                    },
                  ]}
                />
                <Form
                  style={{ marginTop: 8 }}
                  layout="inline"
                  onFinish={async (values: {
                    order_id: string;
                    amount_cny: string;
                    reason: string;
                    payee_name: string;
                    identity_verified?: boolean;
                  }) => {
                    try {
                      await request(
                        `/admin/recharge-orders/${values.order_id}/refunds`,
                        {
                          method: "POST",
                          body: JSON.stringify({
                            amount_cny: values.amount_cny,
                            reason: values.reason,
                            idempotency_key: `rf-${Date.now()}`,
                            payout_method: "offline",
                            identity_verified: Boolean(
                              values.identity_verified,
                            ),
                            payee_name: values.payee_name,
                          }),
                        },
                      );
                      message.success("已提交退款申请");
                    } catch (exc) {
                      message.error(apiErrorMessage(exc, "申请失败"));
                    }
                  }}
                >
                  <Form.Item name="order_id" rules={[{ required: true }]}>
                    <Input placeholder="订单 ID" />
                  </Form.Item>
                  <Form.Item name="amount_cny" rules={[{ required: true }]}>
                    <Input placeholder="退款金额" />
                  </Form.Item>
                  <Form.Item name="reason" rules={[{ required: true }]}>
                    <Input placeholder="原因" />
                  </Form.Item>
                  <Form.Item name="payee_name" rules={[{ required: true }]}>
                    <Input placeholder="收款人" />
                  </Form.Item>
                  <Form.Item name="identity_verified" valuePropName="checked">
                    <Checkbox>已核验身份</Checkbox>
                  </Form.Item>
                  <Button htmlType="submit">申请退款</Button>
                </Form>
                <Form
                  style={{ marginTop: 8 }}
                  layout="inline"
                  onFinish={async (values: {
                    order_id: string;
                    reason: string;
                  }) => {
                    try {
                      await request(
                        `/admin/recharge-orders/${values.order_id}/reverse`,
                        {
                          method: "POST",
                          body: JSON.stringify({ reason: values.reason }),
                        },
                      );
                      message.success("已提交冲红，等待另一人审批");
                    } catch (exc) {
                      message.error(apiErrorMessage(exc, "冲红失败"));
                    }
                  }}
                >
                  <Form.Item name="order_id" rules={[{ required: true }]}>
                    <Input placeholder="冲红订单 ID" />
                  </Form.Item>
                  <Form.Item name="reason" rules={[{ required: true }]}>
                    <Input placeholder="冲红原因" />
                  </Form.Item>
                  <Button htmlType="submit">冲红</Button>
                </Form>
                <Typography.Title level={5}>大额复核</Typography.Title>
                <Table
                  rowKey={(row) => String(row.id)}
                  dataSource={approvals}
                  pagination={false}
                  columns={[
                    { title: "复核", dataIndex: "id" },
                    { title: "类型", dataIndex: "kind" },
                    { title: "目标", dataIndex: "target_id" },
                    { title: "状态", dataIndex: "status" },
                    {
                      title: "操作",
                      render: (_value, row) => (
                        <>
                          <Button
                            onClick={() => {
                              void request(
                                `/admin/approvals/${String(row.id)}/approve`,
                                {
                                  method: "POST",
                                },
                              )
                                .then(() => message.success("已批准复核"))
                                .catch((exc: unknown) =>
                                  message.error(
                                    apiErrorMessage(exc, "批准失败"),
                                  ),
                                );
                            }}
                          >
                            批准
                          </Button>
                          <Button
                            style={{ marginLeft: 8 }}
                            onClick={() => {
                              setRejectReason("");
                              setRejectTarget(String(row.id));
                            }}
                          >
                            驳回
                          </Button>
                        </>
                      ),
                    },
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
                  onFinish={async (values: Record<string, string>) => {
                    try {
                      await request(
                        `/admin/card-batches/${values.batch_id}/stock-out`,
                        {
                          method: "POST",
                          body: JSON.stringify({
                            card_no_from: values.card_no_from,
                            card_no_to: values.card_no_to,
                            receiver: values.receiver,
                            amount_received_cny:
                              values.amount_received_cny || "0",
                          }),
                        },
                      );
                      message.success("已出库");
                    } catch (exc) {
                      message.error(apiErrorMessage(exc, "出库失败"));
                    }
                  }}
                >
                  <Form.Item name="batch_id" rules={[{ required: true }]}>
                    <Input placeholder="批次 ID" />
                  </Form.Item>
                  <Form.Item name="card_no_from" rules={[{ required: true }]}>
                    <Input placeholder="起始卡号" />
                  </Form.Item>
                  <Form.Item name="card_no_to" rules={[{ required: true }]}>
                    <Input placeholder="结束卡号" />
                  </Form.Item>
                  <Form.Item name="receiver" rules={[{ required: true }]}>
                    <Input placeholder="领取人" />
                  </Form.Item>
                  <Form.Item name="amount_received_cny">
                    <Input placeholder="实收金额" />
                  </Form.Item>
                  <Button htmlType="submit">出库</Button>
                </Form>
                <Form
                  style={{ marginTop: 12 }}
                  layout="inline"
                  onFinish={async (values: { card_no: string }) => {
                    try {
                      await request(`/admin/cards/${values.card_no}/void`, {
                        method: "POST",
                      });
                      message.success("已作废");
                    } catch (exc) {
                      message.error(apiErrorMessage(exc, "作废失败"));
                    }
                  }}
                >
                  <Form.Item name="card_no" rules={[{ required: true }]}>
                    <Input placeholder="作废卡号" />
                  </Form.Item>
                  <Button htmlType="submit">作废</Button>
                </Form>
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
                <Form
                  style={{ marginTop: 16 }}
                  layout="inline"
                  onFinish={async (values: {
                    hold_id: string;
                    reason: string;
                  }) => {
                    try {
                      await request(
                        `/admin/finance/holds/${values.hold_id}/writeoff`,
                        {
                          method: "POST",
                          body: JSON.stringify({ reason: values.reason }),
                        },
                      );
                      message.success("已核销");
                    } catch (exc) {
                      message.error(apiErrorMessage(exc, "核销失败"));
                    }
                  }}
                >
                  <Form.Item name="hold_id" rules={[{ required: true }]}>
                    <Input placeholder="Hold ID" />
                  </Form.Item>
                  <Form.Item name="reason" rules={[{ required: true }]}>
                    <Input placeholder="核销原因" />
                  </Form.Item>
                  <Button htmlType="submit">人工核销</Button>
                </Form>
              </Card>
            ),
          },
          {
            key: "pricing",
            label: "计价",
            children: (
              <Card>
                <Table
                  style={{ marginBottom: 16 }}
                  rowKey="id"
                  dataSource={prices}
                  pagination={false}
                  onRow={(row) => ({
                    onClick: () => {
                      pricingForm.setFieldsValue({
                        model_ref: row.model_ref,
                        input_cny_per_1m: row.input_cny_per_1m,
                        output_cny_per_1m: row.output_cny_per_1m,
                        cost_input_cny_per_1m: row.cost_input_cny_per_1m,
                        cost_output_cny_per_1m: row.cost_output_cny_per_1m,
                        unit_price_cny: row.unit_price_cny ?? "",
                        hold_cap_cny: row.hold_cap_cny ?? "",
                      });
                    },
                    style: { cursor: "pointer" },
                  })}
                  columns={[
                    {
                      title: "类型",
                      dataIndex: "model_ref",
                      render: (value: string) =>
                        value.startsWith("plugin:") ? "插件" : "模型",
                    },
                    { title: "模型 / 插件", dataIndex: "model_ref" },
                    { title: "输入售价", dataIndex: "input_cny_per_1m" },
                    { title: "输出售价", dataIndex: "output_cny_per_1m" },
                    { title: "输入成本", dataIndex: "cost_input_cny_per_1m" },
                    { title: "输出成本", dataIndex: "cost_output_cny_per_1m" },
                    {
                      title: "插件单价",
                      dataIndex: "unit_price_cny",
                      render: (value: string | null) => value || "—",
                    },
                    {
                      title: "插件成本",
                      dataIndex: "cost_unit_price_cny",
                      render: (value: string | null) => value || "—",
                    },
                    { title: "预占上限", dataIndex: "hold_cap_cny" },
                    {
                      title: "状态",
                      dataIndex: "enabled",
                      render: (value: boolean) => (value ? "生效" : "停用"),
                    },
                    {
                      title: "生效时间",
                      dataIndex: "effective_from",
                      render: (value: number) =>
                        formatServerDateTime(value, timeZone),
                    },
                  ]}
                />
                <Form
                  form={pricingForm}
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
                      loadPrices();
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
                    loadReconcile();
                  }}
                >
                  刷新三口径对账
                </Button>
                <Button
                  style={{ marginLeft: 8 }}
                  onClick={() => {
                    void fetch(
                      getApiUrl("/admin/finance/reconciliation.xlsx"),
                      {
                        headers: { Authorization: `Bearer ${getAuthToken()}` },
                      },
                    )
                      .then((response) => response.blob())
                      .then((blob) => {
                        const url = URL.createObjectURL(blob);
                        const link = document.createElement("a");
                        link.href = url;
                        link.download = "reconciliation.xlsx";
                        link.click();
                        URL.revokeObjectURL(url);
                      });
                  }}
                >
                  下载 Excel
                </Button>
                <Button
                  style={{ marginLeft: 8 }}
                  onClick={() => {
                    void fetch(getApiUrl("/admin/finance/reconciliation.csv"), {
                      headers: { Authorization: `Bearer ${getAuthToken()}` },
                    })
                      .then((response) => response.blob())
                      .then((blob) => {
                        const url = URL.createObjectURL(blob);
                        const link = document.createElement("a");
                        link.href = url;
                        link.download = "reconciliation.csv";
                        link.click();
                        URL.revokeObjectURL(url);
                      });
                  }}
                >
                  下载 CSV
                </Button>
                <Descriptions style={{ marginTop: 16 }} size="small" column={2}>
                  <Descriptions.Item label="守恒">
                    {reconcile
                      ? reconcile.conservation_ok
                        ? "通过"
                        : "有差异"
                      : "加载中"}
                  </Descriptions.Item>
                  <Descriptions.Item label="全局账本">
                    {reconcile?.ledger_delta_micro_cny ?? "—"}
                  </Descriptions.Item>
                  <Descriptions.Item label="全局余额">
                    {reconcile?.active_remaining_micro_cny ?? "—"}
                  </Descriptions.Item>
                  <Descriptions.Item label="全局误差">
                    {reconcile?.global_conservation_error_micro_cny ?? "—"}
                  </Descriptions.Item>
                  <Descriptions.Item label="欠款侧流水">
                    {reconcile?.debt_side_delta_micro_cny ?? "—"}
                  </Descriptions.Item>
                  <Descriptions.Item label="欠款账户">
                    {reconcile?.debt_accounts_micro_cny ?? "—"}
                  </Descriptions.Item>
                  <Descriptions.Item label="欠款侧误差">
                    {reconcile?.debt_side_error_micro_cny ?? "—"}
                  </Descriptions.Item>
                </Descriptions>
                <Table
                  style={{ marginTop: 16 }}
                  size="small"
                  pagination={false}
                  rowKey="bucket"
                  dataSource={Object.entries(reconcile?.buckets ?? {}).map(
                    ([bucket, row]) => ({ bucket, ...row }),
                  )}
                  columns={[
                    { title: "分桶", dataIndex: "bucket" },
                    { title: "账本汇总", dataIndex: "ledger_micro_cny" },
                    { title: "余额", dataIndex: "remaining_micro_cny" },
                    { title: "误差", dataIndex: "error_micro_cny" },
                  ]}
                />
              </Card>
            ),
          },
        ]}
      />
      <Modal
        title="登记打款"
        open={payoutTarget !== null}
        onCancel={() => setPayoutTarget(null)}
        onOk={() => {
          if (!payoutTarget || !payoutRef.trim()) {
            message.error("请填写打款流水号");
            return;
          }
          void request(`/admin/refunds/${payoutTarget}/mark-paid`, {
            method: "POST",
            body: JSON.stringify({ payout_ref: payoutRef.trim() }),
          })
            .then(() => {
              message.success("已登记打款");
              setPayoutTarget(null);
              loadOrders();
            })
            .catch((exc: unknown) =>
              message.error(apiErrorMessage(exc, "登记失败")),
            );
        }}
      >
        <Input
          value={payoutRef}
          placeholder="实际打款流水号"
          onChange={(event) => setPayoutRef(event.target.value)}
        />
      </Modal>
      <Modal
        title="驳回复核"
        open={rejectTarget !== null}
        onCancel={() => setRejectTarget(null)}
        onOk={() => {
          if (!rejectTarget || rejectReason.trim().length < 5) {
            message.error("请填写至少 5 个字的驳回原因");
            return;
          }
          void request(`/admin/approvals/${rejectTarget}/reject`, {
            method: "POST",
            body: JSON.stringify({ reason: rejectReason.trim() }),
          })
            .then(() => {
              message.success("已驳回");
              setRejectTarget(null);
              loadOrders();
            })
            .catch((exc: unknown) =>
              message.error(apiErrorMessage(exc, "驳回失败")),
            );
        }}
      >
        <Input
          value={rejectReason}
          placeholder="驳回原因"
          onChange={(event) => setRejectReason(event.target.value)}
        />
      </Modal>
    </div>
  );
}
