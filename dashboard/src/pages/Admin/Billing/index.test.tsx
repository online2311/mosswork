import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../api/request", () => ({
  request: vi.fn((url: string) => {
    if (String(url).includes("/admin/finance/reconciliation")) {
      return Promise.resolve({
        conservation_ok: true,
        buckets: {},
        card_revenue: {
          recognized_sale_micro_cny: 1_500_000,
          deferred_sale_micro_cny: 800_000,
          unredeemed_face_micro_cny: 1_000_000,
          discount_micro_cny: 200_000,
          reversal_sale_micro_cny: 0,
          unredeemed_count: 2,
          redeemed_count: 1,
        },
      });
    }
    return Promise.resolve({ items: [] });
  }),
  getAuthToken: () => "token",
}));

vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));

import AdminBillingPage from "./index";
import WalletPage from "../../Wallet";

beforeEach(() => {
  vi.clearAllMocks();
});

describe("billing pages", () => {
  it("renders the wallet inside the page shell", () => {
    render(<WalletPage />);
    expect(screen.getByText("pageShell.wallet.title")).toBeInTheDocument();
    expect(screen.getByText("pageShell.wallet.subtitle")).toBeInTheDocument();
  });

  it("scrolls billing tabs inside the shell and opens the card modal", async () => {
    const user = userEvent.setup();
    render(<AdminBillingPage />);
    expect(
      screen.getByText("pageShell.adminBilling.title"),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("面值")).not.toBeInTheDocument();
    await user.click(
      screen.getByRole("tab", { name: "billingAdmin.tabs.cards" }),
    );
    await user.click(screen.getByRole("button", { name: /制\s*卡/ }));
    const face = await screen.findByLabelText("面值");
    expect(face).toHaveValue("");
    expect(face).toHaveAttribute("placeholder", "例如 10.00");
    expect(screen.getByLabelText("品牌码")).toHaveValue("");
    expect(screen.getByLabelText("售价")).toHaveValue("");
  });

  it("shows card revenue in yuan on the reconciliation tab", async () => {
    const user = userEvent.setup();
    render(<AdminBillingPage />);
    await user.click(
      screen.getByRole("tab", { name: "billingAdmin.tabs.reconcile" }),
    );
    expect(await screen.findByText("充值卡收入确认与递延")).toBeInTheDocument();
    expect(screen.getByText("¥1.50")).toBeInTheDocument();
    expect(screen.getByText("¥0.80")).toBeInTheDocument();
    expect(screen.getByText("¥0.00")).toBeInTheDocument();
  });
});
