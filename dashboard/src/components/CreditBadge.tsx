import { useEffect, useState } from "react";
import { request } from "../api/request";

type Summary = {
  billing_enabled: boolean;
  available_cny: string;
  pending_vouchers: { voucher_code: string; amount_cny: string }[];
};

export default function CreditBadge() {
  const [summary, setSummary] = useState<Summary | null>(null);
  const [code, setCode] = useState("");

  useEffect(() => {
    void request<Summary>("/api/credits/summary")
      .then(setSummary)
      .catch(() => setSummary(null));
  }, []);

  if (!summary?.billing_enabled) return null;

  return (
    <div style={{ padding: "8px 12px", fontSize: 13 }}>
      <strong>¥{summary.available_cny}</strong>
      {summary.pending_vouchers.length > 0 ? (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            const voucher = code || summary.pending_vouchers[0]?.voucher_code;
            if (!voucher) return;
            void request("/api/credits/redeem", {
              method: "POST",
              body: JSON.stringify({ voucher_code: voucher }),
            }).then(() => window.location.reload());
          }}
        >
          <p>有待激活优惠码</p>
          <input value={code} placeholder="优惠码" onChange={(event) => setCode(event.target.value)} />
          <button type="submit">立即激活</button>
        </form>
      ) : null}
    </div>
  );
}
