import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Descriptions,
  Form,
  Input,
  Modal,
  Popconfirm,
  Select,
  Table,
  Typography,
} from "antd";
import { Clock, Coins, CreditCard, Receipt, Scale, Wallet } from "lucide-react";
import PageShell from "../../../layouts/PageShell";
import TabBar, { type TabBarItem } from "../../../components/TabLabel/TabBar";
import { getApiUrl } from "../../../api/config";
import { getAuthToken, request } from "../../../api/request";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../../utils/formatMessageTime";

type BillingTab =
  | "wallets"
  | "orders"
  | "cards"
  | "holds"
  | "pricing"
  | "reconcile";

const TABS: TabBarItem<BillingTab>[] = [
  { key: "wallets", labelKey: "billingAdmin.tabs.wallets", icon: Wallet },
  { key: "orders", labelKey: "billingAdmin.tabs.orders", icon: Receipt },
  { key: "cards", labelKey: "billingAdmin.tabs.cards", icon: CreditCard },
  { key: "holds", labelKey: "billingAdmin.tabs.holds", icon: Clock },
  { key: "pricing", labelKey: "billingAdmin.tabs.pricing", icon: Coins },
  { key: "reconcile", labelKey: "billingAdmin.tabs.reconcile", icon: Scale },
];

const OFFLINE_METHODS = [
  { value: "bank_transfer", label: "银行转账" },
  { value: "wechat_offline", label: "微信线下" },
  { value: "alipay_offline", label: "支付宝线下" },
  { value: "cash", label: "现金" },
  { value: "agent_on_behalf", label: "代充" },
];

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
  cache_read_cny_per_1m?: string;
  cache_write_cny_per_1m?: string;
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

type CardRevenue = {
  recognized_sale_micro_cny?: number;
  deferred_sale_micro_cny?: number;
  unredeemed_face_micro_cny?: number;
  discount_micro_cny?: number;
  reversal_sale_micro_cny?: number;
  unredeemed_count?: number;
  redeemed_count?: number;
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
  card_revenue?: CardRevenue;
};

/** Same 2-decimal yuan shape as the server `format_cny` (1 CNY = 1_000_000 micro). */
function formatMicroCny(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  const sign = value < 0 ? "-" : "";
  const whole = Math.abs(Math.trunc(value));
  const yuan = Math.trunc(whole / 1_000_000);
  const cents = Math.trunc((whole % 1_000_000) / 10_000);
  return `¥${sign}${yuan}.${String(cents).padStart(2, "0")}`;
}

function accountStatusLabel(status: string | undefined): string {
  if (status === "active") return "正常";
  if (status === "frozen") return "已冻结";
  if (status === "closed") return "已关闭";
  if (!status) return "—";
  return "未知";
}

const nowrap = { whiteSpace: "nowrap" as const };

export default function AdminBillingPage() {
  const { t } = useTranslation();
  const [tab, setTab] = useState<BillingTab>("wallets");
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
  const [freezeOpen, setFreezeOpen] = useState<"freeze" | "unfreeze" | null>(
    null,
  );
  const [freezeReason, setFreezeReason] = useState("");
  const [adjustOpen, setAdjustOpen] = useState(false);
  const [orderOpen, setOrderOpen] = useState(false);
  const [refundOpen, setRefundOpen] = useState(false);
  const [reverseOpen, setReverseOpen] = useState(false);
  const [issueOpen, setIssueOpen] = useState(false);
  const [stockOpen, setStockOpen] = useState(false);
  const [returnOpen, setReturnOpen] = useState(false);
  const [stockCard, setStockCard] = useState<Record<string, unknown> | null>(
    null,
  );
  const [returnCard, setReturnCard] = useState<string | null>(null);
  const [writeoffOpen, setWriteoffOpen] = useState(false);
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

  function selectTab(key: BillingTab) {
    setTab(key);
    if (key === "orders") loadOrders();
    if (key === "cards") loadCards();
    if (key === "holds") loadHolds();
    if (key === "pricing") loadPrices();
    if (key === "reconcile") loadReconcile();
  }

  const panels = [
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
            <Card title={`用户 ${selectedUser}`} style={{ marginTop: 16 }}>
              <Descriptions size="small" column={2}>
                <Descriptions.Item label="可用余额">
                  ¥{walletDetail?.summary?.available_cny ?? "--"}
                </Descriptions.Item>
                <Descriptions.Item label="账户状态">
                  {accountStatusLabel(walletDetail?.summary?.account_status)}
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
              <Button
                style={{ marginTop: 12 }}
                onClick={() => {
                  setFreezeReason("");
                  setFreezeOpen("freeze");
                }}
              >
                冻结
              </Button>
              <Button
                style={{ marginLeft: 8 }}
                onClick={() => {
                  setFreezeReason("");
                  setFreezeOpen("unfreeze");
                }}
              >
                解冻
              </Button>
              <Button
                style={{ marginLeft: 8 }}
                onClick={() => setAdjustOpen(true)}
              >
                调账
              </Button>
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
          <Button type="primary" onClick={() => setOrderOpen(true)}>
            新建充值
          </Button>
          <Button style={{ marginLeft: 8 }} onClick={() => setRefundOpen(true)}>
            申请退款
          </Button>
          <Button
            style={{ marginLeft: 8 }}
            onClick={() => setReverseOpen(true)}
          >
            冲红
          </Button>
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
                  <Popconfirm
                    title="确认这笔充值已到账？"
                    onConfirm={() => {
                      void request(
                        `/admin/recharge-orders/${String(row.id)}/confirm-paid`,
                        { method: "POST" },
                      )
                        .then(() => message.success("已确认到账"))
                        .catch((exc: unknown) =>
                          message.error(apiErrorMessage(exc, "确认失败")),
                        );
                    }}
                  >
                    <Button>确认到账</Button>
                  </Popconfirm>
                ),
              },
            ]}
          />
          <Button
            style={{ marginTop: 16 }}
            onClick={() => {
              void Promise.all([
                request<{ items: Record<string, unknown>[] }>(
                  "/admin/recharge-orders",
                ),
                request<{ items: Record<string, unknown>[] }>("/admin/refunds"),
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
                    <Popconfirm
                      title="确认批准这笔退款？"
                      onConfirm={() => {
                        void request(
                          `/admin/refunds/${String(row.id)}/approve`,
                          { method: "POST" },
                        )
                          .then(() => message.success("已批准"))
                          .catch((exc: unknown) =>
                            message.error(apiErrorMessage(exc, "批准失败")),
                          );
                      }}
                    >
                      <Button>批准</Button>
                    </Popconfirm>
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
                    <Popconfirm
                      title="确认批准这笔复核？"
                      onConfirm={() => {
                        void request(
                          `/admin/approvals/${String(row.id)}/approve`,
                          { method: "POST" },
                        )
                          .then(() => message.success("已批准复核"))
                          .catch((exc: unknown) =>
                            message.error(apiErrorMessage(exc, "批准失败")),
                          );
                      }}
                    >
                      <Button>批准</Button>
                    </Popconfirm>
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
          <Button type="primary" onClick={() => setIssueOpen(true)}>
            制卡
          </Button>
          {exportedPins ? (
            <Typography.Paragraph copyable style={{ marginTop: 12 }}>
              {exportedPins}
            </Typography.Paragraph>
          ) : null}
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
              { title: "批次", dataIndex: "batch_id" },
              {
                title: "操作",
                render: (_value, row) => (
                  <>
                    <Button
                      onClick={() => {
                        setStockCard(row);
                        setStockOpen(true);
                      }}
                    >
                      出库
                    </Button>
                    <Popconfirm
                      title="确认作废这张卡？"
                      onConfirm={() => {
                        void request(
                          `/admin/cards/${String(row.card_no)}/void`,
                          {
                            method: "POST",
                          },
                        )
                          .then(() => {
                            message.success("已作废");
                            loadCards();
                          })
                          .catch((exc: unknown) =>
                            message.error(apiErrorMessage(exc, "作废失败")),
                          );
                      }}
                    >
                      <Button style={{ marginLeft: 8 }}>作废</Button>
                    </Popconfirm>
                    <Popconfirm
                      title="确认挂失这张卡？"
                      onConfirm={() => {
                        void request(
                          `/admin/cards/${String(row.card_no)}/loss`,
                          {
                            method: "POST",
                          },
                        )
                          .then(() => {
                            message.success("已挂失");
                            loadCards();
                          })
                          .catch((exc: unknown) =>
                            message.error(apiErrorMessage(exc, "挂失失败")),
                          );
                      }}
                    >
                      <Button style={{ marginLeft: 8 }}>挂失</Button>
                    </Popconfirm>
                    <Button
                      style={{ marginLeft: 8 }}
                      onClick={() => {
                        setReturnCard(String(row.card_no));
                        setReturnOpen(true);
                      }}
                    >
                      退卡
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
      key: "holds",
      label: "未结算",
      children: (
        <Card>
          <Button type="primary" onClick={() => setWriteoffOpen(true)}>
            人工核销
          </Button>
          <Table
            style={{ marginTop: 16 }}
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
          <Alert
            type="info"
            showIcon
            style={{ marginBottom: 16 }}
            message={t("billingAdmin.pricingHint")}
          />
          <Table
            style={{ marginBottom: 16 }}
            rowKey="id"
            dataSource={prices}
            pagination={false}
            scroll={{ x: "max-content" }}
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
                  cache_read_cny_per_1m: row.cache_read_cny_per_1m ?? "",
                  cache_write_cny_per_1m: row.cache_write_cny_per_1m ?? "",
                });
              },
              style: { cursor: "pointer" },
            })}
            columns={[
              {
                title: <span style={nowrap}>类型</span>,
                dataIndex: "model_ref",
                onCell: () => ({ style: nowrap }),
                render: (value: string) =>
                  value.startsWith("plugin:") ? "插件" : "模型",
              },
              {
                title: <span style={nowrap}>模型 / 插件</span>,
                dataIndex: "model_ref",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>输入售价</span>,
                dataIndex: "input_cny_per_1m",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>输出售价</span>,
                dataIndex: "output_cny_per_1m",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>输入成本</span>,
                dataIndex: "cost_input_cny_per_1m",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>输出成本</span>,
                dataIndex: "cost_output_cny_per_1m",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>缓存读售价</span>,
                dataIndex: "cache_read_cny_per_1m",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>缓存写售价</span>,
                dataIndex: "cache_write_cny_per_1m",
                onCell: () => ({ style: nowrap }),
              },
              {
                title: <span style={nowrap}>插件单价</span>,
                dataIndex: "unit_price_cny",
                onCell: () => ({ style: nowrap }),
                render: (value: string | null) => value || "—",
              },
              {
                title: <span style={nowrap}>插件成本</span>,
                dataIndex: "cost_unit_price_cny",
                onCell: () => ({ style: nowrap }),
                render: (value: string | null) => value || "—",
              },
              {
                title: <span style={nowrap}>预占上限</span>,
                dataIndex: "hold_cap_cny",
                onCell: () => ({ style: nowrap }),
                render: (value: string | null) => value || "—",
              },
              {
                title: <span style={nowrap}>状态</span>,
                dataIndex: "enabled",
                onCell: () => ({ style: nowrap }),
                render: (value: boolean) => (value ? "生效" : "停用"),
              },
              {
                title: <span style={nowrap}>生效时间</span>,
                dataIndex: "effective_from",
                onCell: () => ({ style: nowrap }),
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
                    cost_input_cny_per_1m: values.cost_input_cny_per_1m || null,
                    cost_output_cny_per_1m:
                      values.cost_output_cny_per_1m || null,
                    unit_price_cny: values.unit_price_cny || null,
                    hold_cap_cny: values.hold_cap_cny || null,
                    cache_read_cny_per_1m: values.cache_read_cny_per_1m || null,
                    cache_write_cny_per_1m:
                      values.cache_write_cny_per_1m || null,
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
            <Form.Item name="cache_read_cny_per_1m" label="缓存读售价 / 百万">
              <Input />
            </Form.Item>
            <Form.Item name="cache_write_cny_per_1m" label="缓存写售价 / 百万">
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
          <Alert
            type="info"
            showIcon
            style={{ marginBottom: 16 }}
            message={t("billingAdmin.reconcileHint")}
          />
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
              void fetch(getApiUrl("/admin/finance/reconciliation.xlsx"), {
                headers: { Authorization: `Bearer ${getAuthToken()}` },
              })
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
          <Typography.Title level={5} style={{ marginTop: 24 }}>
            充值卡收入确认与递延
          </Typography.Title>
          <Descriptions size="small" column={2}>
            <Descriptions.Item label="已确认收入">
              {formatMicroCny(
                reconcile?.card_revenue?.recognized_sale_micro_cny,
              )}
            </Descriptions.Item>
            <Descriptions.Item label="未兑递延">
              {formatMicroCny(reconcile?.card_revenue?.deferred_sale_micro_cny)}
            </Descriptions.Item>
            <Descriptions.Item label="未兑面值">
              {formatMicroCny(
                reconcile?.card_revenue?.unredeemed_face_micro_cny,
              )}
            </Descriptions.Item>
            <Descriptions.Item label="销售折扣">
              {formatMicroCny(reconcile?.card_revenue?.discount_micro_cny)}
            </Descriptions.Item>
            <Descriptions.Item label="作废冲回">
              {formatMicroCny(reconcile?.card_revenue?.reversal_sale_micro_cny)}
            </Descriptions.Item>
            <Descriptions.Item label="未兑张数">
              {reconcile?.card_revenue?.unredeemed_count ?? "—"}
            </Descriptions.Item>
            <Descriptions.Item label="已兑张数">
              {reconcile?.card_revenue?.redeemed_count ?? "—"}
            </Descriptions.Item>
          </Descriptions>
        </Card>
      ),
    },
  ];

  return (
    <PageShell.Tabbed
      title={t("pageShell.adminBilling.title")}
      subtitle={t("pageShell.adminBilling.subtitle")}
      tabBar={<TabBar tabs={TABS} activeKey={tab} onChange={selectTab} />}
    >
      {panels.find((panel) => panel.key === tab)?.children}
      <Modal
        title="新建充值"
        open={orderOpen}
        onCancel={() => setOrderOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          initialValues={{ method: "bank_transfer" }}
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
              setOrderOpen(false);
            } catch (exc) {
              message.error(apiErrorMessage(exc, "建单失败"));
            }
          }}
        >
          <Form.Item
            name="user_id"
            label="用户 ID"
            rules={[{ required: true, message: "请填写用户 ID" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="principal_cny"
            label="本金"
            rules={[{ required: true, message: "请填写本金" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="paid_cny"
            label="实收"
            rules={[{ required: true, message: "请填写实收" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="method"
            label="方式"
            rules={[{ required: true, message: "请选择方式" }]}
          >
            <Select options={OFFLINE_METHODS} />
          </Form.Item>
          <Form.Item
            name="payment_ref"
            label="流水号"
            rules={[{ required: true, message: "请填写流水号" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="payer_name"
            label="付款方"
            rules={[{ required: true, message: "请填写付款方" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="proof_ids"
            label="凭证 ID 或说明"
            rules={[{ required: true, message: "请填写凭证" }]}
          >
            <Input placeholder="多个凭证用逗号分隔" />
          </Form.Item>
          <Button onClick={() => setOrderOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="申请退款"
        open={refundOpen}
        onCancel={() => setRefundOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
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
                    identity_verified: Boolean(values.identity_verified),
                    payee_name: values.payee_name,
                  }),
                },
              );
              message.success("已提交退款申请");
              setRefundOpen(false);
              loadOrders();
            } catch (exc) {
              message.error(apiErrorMessage(exc, "申请失败"));
            }
          }}
        >
          <Form.Item
            name="order_id"
            label="订单 ID"
            rules={[{ required: true, message: "请填写订单 ID" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="amount_cny"
            label="退款金额"
            rules={[{ required: true, message: "请填写金额" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="reason"
            label="原因"
            rules={[
              { required: true, min: 5, message: "请填写至少 5 个字的原因" },
            ]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="payee_name"
            label="收款人"
            rules={[{ required: true, message: "请填写收款人" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item name="identity_verified" valuePropName="checked">
            <Checkbox>已核验身份</Checkbox>
          </Form.Item>
          <Button onClick={() => setRefundOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="冲红"
        open={reverseOpen}
        onCancel={() => setReverseOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          onFinish={async (values: { order_id: string; reason: string }) => {
            try {
              await request(
                `/admin/recharge-orders/${values.order_id}/reverse`,
                {
                  method: "POST",
                  body: JSON.stringify({ reason: values.reason }),
                },
              );
              message.success("已提交冲红，等待另一人审批");
              setReverseOpen(false);
              loadOrders();
            } catch (exc) {
              message.error(apiErrorMessage(exc, "冲红失败"));
            }
          }}
        >
          <Form.Item
            name="order_id"
            label="订单 ID"
            rules={[{ required: true, message: "请填写订单 ID" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="reason"
            label="冲红原因"
            rules={[
              { required: true, min: 5, message: "请填写至少 5 个字的原因" },
            ]}
          >
            <Input />
          </Form.Item>
          <Button onClick={() => setReverseOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="制卡"
        open={issueOpen}
        onCancel={() => setIssueOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          initialValues={{}}
          onFinish={async (values: Record<string, string>) => {
            try {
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
              setIssueOpen(false);
              loadCards();
            } catch (exc) {
              message.error(apiErrorMessage(exc, "制卡失败"));
            }
          }}
        >
          <Form.Item
            name="face_value_cny"
            label="面值"
            rules={[{ required: true, message: "请填写面值" }]}
          >
            <Input placeholder="例如 10.00" />
          </Form.Item>
          <Form.Item
            name="sale_price_cny"
            label="售价"
            rules={[{ required: true, message: "请填写售价" }]}
          >
            <Input placeholder="例如 10.00" />
          </Form.Item>
          <Form.Item
            name="quantity"
            label="数量"
            rules={[{ required: true, message: "请填写数量" }]}
          >
            <Input placeholder="例如 1" />
          </Form.Item>
          <Form.Item
            name="brand_code"
            label="品牌码"
            rules={[{ required: true, message: "请填写 4 位品牌码" }]}
          >
            <Input placeholder="例如 AB12" />
          </Form.Item>
          <Button onClick={() => setIssueOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="出库"
        open={stockOpen}
        onCancel={() => setStockOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          initialValues={{
            batch_id: stockCard ? String(stockCard.batch_id ?? "") : "",
            card_no_from: stockCard ? String(stockCard.card_no ?? "") : "",
            card_no_to: stockCard ? String(stockCard.card_no ?? "") : "",
          }}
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
                    amount_received_cny: values.amount_received_cny || "0",
                  }),
                },
              );
              message.success("已出库");
              setStockOpen(false);
              loadCards();
            } catch (exc) {
              message.error(apiErrorMessage(exc, "出库失败"));
            }
          }}
        >
          <Form.Item
            name="batch_id"
            label="批次 ID"
            rules={[{ required: true, message: "请填写批次" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="card_no_from"
            label="起始卡号"
            rules={[{ required: true, message: "请填写起始卡号" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="card_no_to"
            label="结束卡号"
            rules={[{ required: true, message: "请填写结束卡号" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="receiver"
            label="领取人"
            rules={[{ required: true, message: "请填写领取人" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item name="amount_received_cny" label="实收金额">
            <Input />
          </Form.Item>
          <Button onClick={() => setStockOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="退卡"
        open={returnOpen}
        onCancel={() => setReturnOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          onFinish={(values: { payee_name: string }) => {
            if (!returnCard) return;
            Modal.confirm({
              title: "确认登记退卡？",
              content: `卡号 ${returnCard} 将退回给 ${values.payee_name}`,
              onOk: () =>
                request(`/admin/cards/${returnCard}/return`, {
                  method: "POST",
                  body: JSON.stringify({
                    identity_verified: true,
                    payee_name: values.payee_name,
                    payout_method: "original",
                  }),
                }).then(() => {
                  message.success("已登记退卡");
                  setReturnOpen(false);
                  loadCards();
                }),
            });
          }}
        >
          <Form.Item label="卡号">
            <Input value={returnCard ?? ""} disabled />
          </Form.Item>
          <Form.Item
            name="payee_name"
            label="同名收款人"
            rules={[{ required: true, message: "请填写与账户同名的收款人" }]}
          >
            <Input />
          </Form.Item>
          <Button onClick={() => setReturnOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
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
      <Modal
        title={freezeOpen === "unfreeze" ? "解冻钱包" : "冻结钱包"}
        open={freezeOpen !== null}
        onCancel={() => setFreezeOpen(null)}
        onOk={() => {
          if (!selectedUser || freezeReason.trim().length < 5) {
            message.error("请填写至少 5 个字的原因");
            return;
          }
          const action = freezeOpen === "unfreeze" ? "unfreeze" : "freeze";
          void request(`/admin/wallets/${selectedUser}/${action}`, {
            method: "POST",
            body: JSON.stringify({ reason: freezeReason.trim() }),
          })
            .then(() => {
              message.success(action === "freeze" ? "已冻结" : "已解冻");
              setFreezeOpen(null);
              setFreezeReason("");
            })
            .catch((exc: unknown) =>
              message.error(apiErrorMessage(exc, "操作失败")),
            );
        }}
      >
        <Form layout="vertical">
          <Form.Item label="原因" required>
            <Input
              value={freezeReason}
              onChange={(event) => setFreezeReason(event.target.value)}
            />
          </Form.Item>
        </Form>
      </Modal>
      <Modal
        title="调账"
        open={adjustOpen}
        onCancel={() => setAdjustOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          onFinish={(values: {
            amount_cny: string;
            direction: string;
            reason: string;
          }) => {
            const amount =
              values.direction === "debit"
                ? `-${values.amount_cny}`
                : values.amount_cny;
            Modal.confirm({
              title: "确认调账？",
              content: `${values.direction === "debit" ? "扣减" : "增加"} ${
                values.amount_cny
              }`,
              onOk: () =>
                request("/admin/credits/adjust", {
                  method: "POST",
                  body: JSON.stringify({
                    user_id: selectedUser,
                    delta_cny: amount,
                    reason: values.reason,
                    bucket: "comp",
                    idempotency_key: `adj-${Date.now()}`,
                  }),
                }).then(() => {
                  message.success("已调账");
                  setAdjustOpen(false);
                }),
            });
          }}
        >
          <Form.Item
            name="amount_cny"
            label="金额"
            rules={[{ required: true, message: "请填写金额" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="direction"
            label="方向"
            rules={[{ required: true, message: "请选择方向" }]}
          >
            <Select
              options={[
                { value: "credit", label: "增加" },
                { value: "debit", label: "扣减" },
              ]}
            />
          </Form.Item>
          <Form.Item
            name="reason"
            label="原因"
            rules={[
              { required: true, min: 5, message: "请填写至少 5 个字的原因" },
            ]}
          >
            <Input />
          </Form.Item>
          <Button onClick={() => setAdjustOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
      <Modal
        title="人工核销"
        open={writeoffOpen}
        onCancel={() => setWriteoffOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form
          layout="vertical"
          onFinish={(values: { hold_id: string; reason: string }) => {
            Modal.confirm({
              title: "确认核销这笔预占？",
              content: `Hold ${values.hold_id}`,
              onOk: () =>
                request(`/admin/finance/holds/${values.hold_id}/writeoff`, {
                  method: "POST",
                  body: JSON.stringify({ reason: values.reason }),
                }).then(() => {
                  message.success("已核销");
                  setWriteoffOpen(false);
                  loadHolds();
                }),
            });
          }}
        >
          <Form.Item
            name="hold_id"
            label="Hold ID"
            rules={[{ required: true, message: "请填写 Hold ID" }]}
          >
            <Input />
          </Form.Item>
          <Form.Item
            name="reason"
            label="核销原因"
            rules={[
              { required: true, min: 5, message: "请填写至少 5 个字的原因" },
            ]}
          >
            <Input />
          </Form.Item>
          <Button onClick={() => setWriteoffOpen(false)}>取消</Button>
          <Button htmlType="submit" type="primary" style={{ marginLeft: 8 }}>
            确定
          </Button>
        </Form>
      </Modal>
    </PageShell.Tabbed>
  );
}
