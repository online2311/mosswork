import { useState } from "react";
import { Button, Form, Input, InputNumber, Switch } from "antd";
import { request } from "../../../api/request";

type Campaign = { id: number; slug: string; name: string; counts?: Record<string, number> };

export default function AdminPromosPage() {
  const [campaign, setCampaign] = useState<Campaign | null>(null);
  const [message, setMessage] = useState("");

  return (
    <div style={{ padding: 24, maxWidth: 720, display: "grid", gap: 24 }}>
      <h1>活动与额度</h1>
      <Form
        layout="vertical"
        initialValues={{ amount_cny: "1000.00", valid_days: 365, auto_redeem_on_claim: true, status: "active" }}
        onFinish={(values: Record<string, unknown>) => {
          void request<Campaign>("/api/admin/promos/campaigns", {
            method: "POST",
            body: JSON.stringify(values),
          })
            .then(setCampaign)
            .catch((exc: unknown) => setMessage(exc instanceof Error ? exc.message : "创建失败"));
        }}
      >
        <Form.Item name="slug" label="活动标识" rules={[{ required: true }]}>
          <Input />
        </Form.Item>
        <Form.Item name="name" label="活动名称" rules={[{ required: true }]}>
          <Input />
        </Form.Item>
        <Form.Item name="subtitle" label="副标题">
          <Input />
        </Form.Item>
        <Form.Item name="amount_cny" label="单卡面额（元）">
          <Input />
        </Form.Item>
        <Form.Item name="valid_days" label="兑换后有效天数">
          <InputNumber min={1} />
        </Form.Item>
        <Form.Item name="auto_redeem_on_claim" label="领券即自动激活" valuePropName="checked">
          <Switch />
        </Form.Item>
        <Form.Item name="status" label="状态">
          <Input />
        </Form.Item>
        <Button htmlType="submit" type="primary">
          创建活动
        </Button>
      </Form>
      {campaign ? (
        <section>
          <p>
            已创建 #{campaign.id} {campaign.name}
          </p>
          <Button
            onClick={() => {
              const count = Number(window.prompt("发行张数", "10") || "0");
              const batch_no = window.prompt("批次号", "BATCH-A") || "BATCH-A";
              void request(`/api/admin/promos/campaigns/${campaign.id}/vouchers/batch`, {
                method: "POST",
                body: JSON.stringify({ count, batch_no, code_prefix: "YSS" }),
              }).then(() => setMessage(`已生成 ${count} 张`));
            }}
          >
            批量生成凭证
          </Button>
          <a href={`/api/admin/promos/campaigns/${campaign.id}/vouchers/export?format=zip`}> 导出制卡包</a>
          <a href={`/api/admin/promos/reconciliation/export.xlsx?campaign_id=${campaign.id}`}> 导出对账</a>
        </section>
      ) : null}
      {message ? <p>{message}</p> : null}
    </div>
  );
}
