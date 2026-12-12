import { useEffect, useState } from "react";
import { Modal } from "antd";
import { request } from "../api/request";

type Summary = {
  billing_enabled: boolean;
  available_cny: string;
  available_micro_cny: number;
  pending_vouchers: { voucher_code: string; amount_cny: string; campaign_name: string }[];
};

type Ledger = { items: { id: number; kind: string; delta_cny: string; created_at: number }[] };

export default function CreditBadge() {
  const [summary, setSummary] = useState<Summary | null>(null);
  const [open, setOpen] = useState(false);
  const [ledger, setLedger] = useState<Ledger["items"]>([]);
  const [code, setCode] = useState("");

  function reload() {
    void request<Summary>("/api/credits/summary")
      .then((payload) => {
        setSummary(payload);
        const pending = payload.pending_vouchers[0];
        if (pending && sessionStorage.getItem("mosswork:credit-activate") !== "1") {
          sessionStorage.setItem("mosswork:credit-activate", "1");
          Modal.confirm({
            title: `激活 ¥${pending.amount_cny} 权益`,
            content: pending.campaign_name,
            okText: "立即激活",
            onOk: () =>
              request("/api/credits/redeem", {
                method: "POST",
                body: JSON.stringify({ voucher_code: pending.voucher_code }),
              }).then(() => reload()),
          });
        }
      })
      .catch(() => setSummary(null));
  }

  useEffect(() => {
    reload();
  }, []);

  if (!summary?.billing_enabled) return null;

  return (
    <div style={{ padding: "8px 12px", fontSize: 13 }}>
      <button
        type="button"
        onClick={() => {
          setOpen(true);
          void request<Ledger>("/api/credits/ledger?page=1&page_size=20").then((payload) =>
            setLedger(payload.items),
          );
        }}
        style={{ fontWeight: 650, background: "transparent", border: 0, cursor: "pointer" }}
      >
        ¥{summary.available_cny}
      </button>
      <Modal
        open={open}
        title="额度流水"
        onCancel={() => setOpen(false)}
        footer={null}
      >
        {summary.available_micro_cny <= 0 ? <p>额度已用尽，暂时无法继续对话。</p> : null}
        <form
          onSubmit={(event) => {
            event.preventDefault();
            if (!code) return;
            void request("/api/credits/redeem", {
              method: "POST",
              body: JSON.stringify({ voucher_code: code }),
            }).then(() => {
              setCode("");
              reload();
            });
          }}
        >
          <input value={code} placeholder="兑换新优惠码" onChange={(event) => setCode(event.target.value)} />
          <button type="submit">兑换</button>
        </form>
        <ul>
          {ledger.map((item) => (
            <li key={item.id}>
              {item.kind} {item.delta_cny}
            </li>
          ))}
        </ul>
      </Modal>
    </div>
  );
}
