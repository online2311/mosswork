import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../../api/request", () => ({
  request: vi.fn(() => Promise.resolve({ items: [] })),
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
    expect(await screen.findByLabelText("面值")).toBeInTheDocument();
  });
});
