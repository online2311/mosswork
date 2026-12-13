import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { Alert, Button, Drawer, Input, Modal, Table, Tag, Tooltip } from "antd";
import { Wallet } from "lucide-react";
import { request } from "../api/request";
import { apiErrorMessage } from "../utils/apiError";
import { message } from "../utils/antdMessage";
import { useServerTimezone } from "../hooks/useServerTimezone";
import { CREDITS_CHANGED_EVENT } from "../utils/creditEvents";
import { formatServerDateTime } from "../utils/formatMessageTime";
import styles from "./CreditBadge.module.less";

type Grant = {
  id: number;
  remaining_cny: string;
  expires_at: number;
};

type Summary = {
  billing_enabled: boolean;
  available_cny: string;
  available_micro_cny: number;
  pending_vouchers: {
    voucher_code: string;
    amount_cny: string;
    campaign_name: string;
  }[];
  active_grants: Grant[];
};

type LedgerItem = {
  id: number;
  kind: string;
  delta_cny: string;
  created_at: number;
  model_ref?: string | null;
};

type Ledger = {
  items: LedgerItem[];
  total: number;
  page: number;
  page_size: number;
};

const WEEK_SECONDS = 7 * 24 * 60 * 60;

function kindColor(kind: string): string {
  if (kind === "redeem") return "success";
  if (kind === "consume") return "processing";
  if (kind === "adjust") return "warning";
  if (kind === "expire") return "error";
  return "default";
}

export default function CreditBadge({
  compact = false,
}: {
  compact?: boolean;
}) {
  const { t } = useTranslation();
  const timeZone = useServerTimezone();
  const [summary, setSummary] = useState<Summary | null>(null);
  const [open, setOpen] = useState(false);
  const [ledger, setLedger] = useState<LedgerItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [code, setCode] = useState("");
  const [redeeming, setRedeeming] = useState(false);

  const reload = useCallback(() => {
    void request<Summary>("/credits/summary")
      .then((payload) => {
        setSummary(payload);
        const pending = payload.pending_vouchers[0];
        if (
          pending &&
          sessionStorage.getItem("mosswork:credit-activate") !== "1"
        ) {
          sessionStorage.setItem("mosswork:credit-activate", "1");
          Modal.confirm({
            centered: true,
            title: t("credits.activateTitle", { amount: pending.amount_cny }),
            content: pending.campaign_name,
            okText: t("credits.activateOk"),
            cancelText: t("common.cancel"),
            onOk: () =>
              request("/credits/redeem", {
                method: "POST",
                body: JSON.stringify({ voucher_code: pending.voucher_code }),
              })
                .then(() => {
                  message.success(t("credits.redeemOk"));
                  reload();
                })
                .catch((exc: unknown) => {
                  message.error(
                    apiErrorMessage(exc, t("credits.redeemFailed"), t),
                  );
                  return Promise.reject(exc);
                }),
          });
        }
      })
      .catch(() => setSummary(null));
  }, [t]);

  function loadLedger(nextPage: number) {
    void request<Ledger>(`/credits/ledger?page=${nextPage}&page_size=20`).then(
      (payload) => {
        setLedger(payload.items);
        setTotal(payload.total);
        setPage(payload.page);
      },
    );
  }

  useEffect(() => {
    reload();
    const onChange = () => reload();
    window.addEventListener(CREDITS_CHANGED_EVENT, onChange);
    return () => window.removeEventListener(CREDITS_CHANGED_EVENT, onChange);
  }, [reload]);

  if (!summary?.billing_enabled) return null;

  const soon = summary.active_grants.find(
    (grant) =>
      grant.expires_at > 0 &&
      grant.expires_at - Math.floor(Date.now() / 1000) < WEEK_SECONDS,
  );
  const kindLabel = (kind: string) => {
    if (kind === "redeem") return t("credits.kindRedeem");
    if (kind === "consume") return t("credits.kindConsume");
    if (kind === "adjust") return t("credits.kindAdjust");
    if (kind === "expire") return t("credits.kindExpire");
    return kind;
  };

  const button = (
    <button
      type="button"
      className={`${styles.badge} ${compact ? styles.badgeCompact : ""}`}
      aria-label={t("credits.badgeLabel", { amount: summary.available_cny })}
      onClick={() => {
        setOpen(true);
        loadLedger(1);
      }}
    >
      <Wallet size={15} />
      {compact ? null : (
        <span className={styles.amount}>¥{summary.available_cny}</span>
      )}
    </button>
  );

  return (
    <div className={styles.wrap}>
      {compact ? (
        <Tooltip title={`¥${summary.available_cny}`} placement="right">
          {button}
        </Tooltip>
      ) : (
        button
      )}
      <Drawer
        title={t("credits.ledger")}
        open={open}
        onClose={() => setOpen(false)}
        width={420}
        destroyOnClose
      >
        <div className={styles.section}>
          <p className={styles.balance}>
            <span className={styles.balanceUnit}>¥</span>
            {summary.available_cny}
          </p>
          <Link to="/wallet">{t("credits.openWallet", "钱包")}</Link>
          {summary.available_micro_cny <= 0 ? (
            <Alert
              type="warning"
              showIcon
              message={t("credits.exhausted")}
              description={t("credits.exhaustedHint")}
            />
          ) : null}
          {soon ? (
            <Alert
              type="info"
              showIcon
              message={t("credits.expiring")}
              description={t("credits.expiringHint", {
                amount: soon.remaining_cny,
                date: formatServerDateTime(soon.expires_at, timeZone),
              })}
            />
          ) : null}
          <form
            className={styles.redeemRow}
            onSubmit={(event) => {
              event.preventDefault();
              const voucher = code.trim();
              if (!voucher) return;
              setRedeeming(true);
              void request("/credits/redeem", {
                method: "POST",
                body: JSON.stringify({ voucher_code: voucher }),
              })
                .then(() => {
                  setCode("");
                  message.success(t("credits.redeemOk"));
                  reload();
                  loadLedger(1);
                })
                .catch((exc: unknown) => {
                  message.error(
                    apiErrorMessage(exc, t("credits.redeemFailed"), t),
                  );
                })
                .finally(() => setRedeeming(false));
            }}
          >
            <Input
              value={code}
              placeholder={t("credits.redeemPlaceholder")}
              onChange={(event) => setCode(event.target.value)}
            />
            <Button htmlType="submit" type="primary" loading={redeeming}>
              {t("credits.redeem")}
            </Button>
          </form>
          <Table
            size="small"
            rowKey="id"
            dataSource={ledger}
            pagination={{
              current: page,
              pageSize: 20,
              total,
              showSizeChanger: false,
              onChange: (next) => loadLedger(next),
            }}
            locale={{ emptyText: t("credits.emptyLedger") }}
            columns={[
              {
                title: t("promos.colKind"),
                dataIndex: "kind",
                render: (kind: string) => (
                  <Tag color={kindColor(kind)}>{kindLabel(kind)}</Tag>
                ),
              },
              {
                title: t("promos.colDelta"),
                dataIndex: "delta_cny",
                render: (value: string) => (
                  <span className={styles.ledgerAmount}>
                    {value.startsWith("-") ? value : `+${value}`}
                  </span>
                ),
              },
              {
                title: t("promos.colTime"),
                dataIndex: "created_at",
                render: (value: number) =>
                  formatServerDateTime(value, timeZone),
              },
            ]}
          />
        </div>
      </Drawer>
    </div>
  );
}
