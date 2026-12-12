import { useEffect, useState } from "react";
import { Button, Form, Input, InputNumber, Switch, Table, Tabs } from "antd";
import { request, requestBlob } from "../../../api/request";

type Campaign = {
  id: number;
  slug: string;
  name: string;
  status: string;
  amount_cny: string;
  auto_redeem_on_claim: boolean;
  counts?: Record<string, number>;
  consumed_cny?: string;
};

type CatalogItem = { ref: string; model?: string; provider_name?: string; priced?: boolean };
type PricingPayload = { items: { model_ref: string; enabled: boolean }[]; catalog: CatalogItem[] };

async function download(path: string, filename: string) {
  const blob = await requestBlob(path);
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

export default function AdminPromosPage() {
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [selected, setSelected] = useState<number | null>(null);
  const [catalog, setCatalog] = useState<CatalogItem[]>([]);
  const [notice, setNotice] = useState("");

  async function reload() {
    const payload = await request<{ items: Campaign[] }>("/api/admin/promos/campaigns");
    setCampaigns(payload.items);
  }

  useEffect(() => {
    void reload().catch((exc: unknown) => setNotice(exc instanceof Error ? exc.message : "加载失败"));
    void request<PricingPayload>("/api/admin/pricing")
      .then((payload) => setCatalog(payload.catalog ?? []))
      .catch(() => setCatalog([]));
  }, []);

  return (
    <div style={{ padding: 24 }}>
      <h1>活动与额度</h1>
      {notice ? <p role="alert">{notice}</p> : null}
      <Tabs
        items={[
          {
            key: "campaigns",
            label: "活动",
            children: (
              <>
                <Form
                  layout="vertical"
                  initialValues={{ amount_cny: "1000.00", valid_days: 365, auto_redeem_on_claim: true, status: "active" }}
                  onFinish={(values: Record<string, unknown>) => {
                    void request<Campaign>("/api/admin/promos/campaigns", {
                      method: "POST",
                      body: JSON.stringify(values),
                    })
                      .then(async (created) => {
                        setSelected(created.id);
                        await reload();
                      })
                      .catch((exc: unknown) => setNotice(exc instanceof Error ? exc.message : "创建失败"));
                  }}
                >
                  <Form.Item name="slug" label="活动标识" rules={[{ required: true }]}><Input /></Form.Item>
                  <Form.Item name="name" label="活动名称" rules={[{ required: true }]}><Input /></Form.Item>
                  <Form.Item name="subtitle" label="副标题"><Input /></Form.Item>
                  <Form.Item name="amount_cny" label="单卡面额（元）"><Input /></Form.Item>
                  <Form.Item name="valid_days" label="有效天数"><InputNumber min={1} /></Form.Item>
                  <Form.Item name="auto_redeem_on_claim" label="领券即自动激活" valuePropName="checked"><Switch /></Form.Item>
                  <Form.Item name="status" label="状态"><Input /></Form.Item>
                  <Button htmlType="submit" type="primary">创建活动</Button>
                </Form>
                <Table
                  rowKey="id"
                  dataSource={campaigns}
                  pagination={false}
                  onRow={(row) => ({ onClick: () => setSelected(row.id) })}
                  columns={[
                    { title: "标识", dataIndex: "slug" },
                    { title: "名称", dataIndex: "name" },
                    { title: "状态", dataIndex: "status" },
                    { title: "面额", dataIndex: "amount_cny" },
                    { title: "已消耗", dataIndex: "consumed_cny" },
                  ]}
                />
                {selected ? (
                  <div style={{ display: "flex", gap: 8, marginTop: 12, flexWrap: "wrap" }}>
                    <Button
                      onClick={() => {
                        const count = Number(window.prompt("发行张数", "10") || "0");
                        const batch_no = window.prompt("批次号", "BATCH-A") || "BATCH-A";
                        void request(`/api/admin/promos/campaigns/${selected}/vouchers/batch`, {
                          method: "POST",
                          body: JSON.stringify({ count, batch_no, code_prefix: "YSS" }),
                        }).then(() => reload());
                      }}
                    >
                      批量生成
                    </Button>
                    <Button onClick={() => void download(`/api/admin/promos/campaigns/${selected}/vouchers/export?format=csv`, "vouchers.csv")}>下载 CSV</Button>
                    <Button onClick={() => void download(`/api/admin/promos/campaigns/${selected}/vouchers/export?format=zip`, "vouchers.zip")}>下载二维码 ZIP</Button>
                    <Button onClick={() => void download(`/api/admin/promos/reconciliation/export.xlsx?campaign_id=${selected}`, "reconciliation.xlsx")}>导出对账</Button>
                    <Button
                      danger
                      onClick={() => {
                        const id = window.prompt("作废凭证数字 id");
                        if (!id) return;
                        void request(`/api/admin/promos/vouchers/${id}/revoke`, {
                          method: "POST",
                          body: JSON.stringify({ note: "operator revoke" }),
                        }).then(() => reload());
                      }}
                    >
                      作废凭证
                    </Button>
                  </div>
                ) : null}
              </>
            ),
          },
          {
            key: "pricing",
            label: "模型计价",
            children: (
              <>
                <ul>
                  {catalog.map((item) => (
                    <li key={item.ref} style={{ color: item.priced ? "inherit" : "#c2410c" }}>
                      {item.ref} {item.priced ? "已定价" : "未定价"}
                    </li>
                  ))}
                </ul>
                <Form
                  layout="vertical"
                  onFinish={(values: { model_ref: string; input_cny_per_1m: string; output_cny_per_1m: string }) => {
                    void request("/api/admin/pricing", { method: "PUT", body: JSON.stringify(values) }).then(() =>
                      request<PricingPayload>("/api/admin/pricing").then((payload) => setCatalog(payload.catalog ?? [])),
                    );
                  }}
                >
                  <Form.Item name="model_ref" label="model_ref" rules={[{ required: true }]}><Input /></Form.Item>
                  <Form.Item name="input_cny_per_1m" label="输入元/百万 token" rules={[{ required: true }]}><Input /></Form.Item>
                  <Form.Item name="output_cny_per_1m" label="输出元/百万 token" rules={[{ required: true }]}><Input /></Form.Item>
                  <Button htmlType="submit">保存单价</Button>
                </Form>
              </>
            ),
          },
          {
            key: "sms",
            label: "短信",
            children: (
              <Form
                layout="vertical"
                onFinish={(values: Record<string, string>) => {
                  void request("/api/admin/sms-config", { method: "PUT", body: JSON.stringify(values) }).then(() =>
                    setNotice("短信配置已保存"),
                  );
                }}
              >
                <Form.Item name="provider" label="provider" initialValue="tencent"><Input /></Form.Item>
                <Form.Item name="sdk_app_id" label="sdk_app_id"><Input /></Form.Item>
                <Form.Item name="sign_name" label="sign_name"><Input /></Form.Item>
                <Form.Item name="template_id" label="template_id"><Input /></Form.Item>
                <Form.Item name="region" label="region" initialValue="ap-guangzhou"><Input /></Form.Item>
                <Form.Item name="secret_id" label="secret_id"><Input.Password /></Form.Item>
                <Form.Item name="secret_key" label="secret_key"><Input.Password /></Form.Item>
                <Button htmlType="submit" type="primary">保存</Button>
                <Button
                  style={{ marginLeft: 8 }}
                  onClick={() => {
                    const phone = window.prompt("测试手机号") || "";
                    if (!phone) return;
                    void request("/api/admin/sms-config/test", {
                      method: "POST",
                      body: JSON.stringify({ phone }),
                    }).then(() => setNotice("测试短信已提交"));
                  }}
                >
                  发送测试
                </Button>
              </Form>
            ),
          },
        ]}
      />
    </div>
  );
}
