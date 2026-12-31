import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter, Routes, Route } from "react-router-dom";

const mocks = vi.hoisted(() => ({
  api: { get: vi.fn(), post: vi.fn() },
  auth: { isAuthenticated: false, isLoading: false, user: null, login: vi.fn(), checkAuthStatus: vi.fn() },
  refresh: vi.fn(),
}));
vi.mock("../axios", () => ({ default: mocks.api }));
vi.mock("../context/AuthContext", () => ({ useAuth: () => mocks.auth }));
vi.mock("../context/EntitlementsContext", () => ({ useEntitlements: () => ({ refreshEntitlements: mocks.refresh }) }));
vi.mock("../v2/hooks/useBillingPlans", () => ({ useBillingPlans: () => ({ data: {} }), headlinePrice: () => "£3" }));
vi.mock("../lib/analytics", () => ({ EVENTS: { CHECKOUT_STARTED: "checkout_started" }, track: vi.fn() }));

import { SeasonPassCheckout, SeasonPassClaim } from "./SeasonPass";

function renderJourney(path) {
  return render(<MemoryRouter initialEntries={[path]}>
    <Routes>
      <Route path="/season-pass" element={<SeasonPassCheckout />} />
      <Route path="/season-pass/claim" element={<SeasonPassClaim />} />
    </Routes>
  </MemoryRouter>);
}

beforeEach(() => {
  vi.clearAllMocks();
  Object.assign(mocks.auth, { isAuthenticated: false, isLoading: false, user: null });
  mocks.api.get.mockResolvedValue({ data: { state: "none" } });
  mocks.api.post.mockResolvedValue({ data: { claimRequired: true } });
});

describe("Season Pass payment-first journey", () => {
  it("opens Checkout without requiring an account and resumes a paid guest pass", async () => {
    mocks.api.get.mockResolvedValue({ data: { state: "paid" } });
    renderJourney("/season-pass");
    await screen.findByRole("heading", { name: "Payment confirmed!" });
    expect(mocks.api.post).toHaveBeenCalledWith("/api/billing/fc27-pass/guest-checkout", {}, expect.any(Object));
    expect(screen.queryByText("Create free account")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Link Discord & activate Elite" }));
    expect(mocks.auth.login).toHaveBeenCalledWith("/season-pass/claim");
  });

  it("does not trust the Stripe return URL when the webhook has not confirmed payment", async () => {
    mocks.api.get.mockResolvedValue({ data: { state: "pending" } });
    renderJourney("/season-pass/claim?payment=success");
    await screen.findByText(/waiting for Stripe to confirm/i);
    expect(screen.queryByText("Payment confirmed!")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /activate elite/i })).not.toBeInTheDocument();
    expect(mocks.api.post).not.toHaveBeenCalled();
  });

  it("lets a signed-in buyer link the paid pass and refresh entitlements", async () => {
    Object.assign(mocks.auth, { isAuthenticated: true, user: { username: "buyer" } });
    mocks.api.get.mockResolvedValue({ data: { state: "paid" } });
    mocks.api.post.mockResolvedValue({ data: { state: "claimed" } });
    renderJourney("/season-pass/claim");
    fireEvent.click(await screen.findByRole("button", { name: "Activate Elite for buyer" }));
    await screen.findByText("Elite is active!");
    expect(mocks.api.post).toHaveBeenCalledWith("/api/billing/fc27-pass/guest-claim", {}, expect.any(Object));
    expect(mocks.refresh).toHaveBeenCalledWith({ force: true });
  });

  it("offers verified-email recovery if there is no purchase in the browser", async () => {
    renderJourney("/season-pass/claim");
    fireEvent.click(await screen.findByRole("button", { name: "Recover using my Discord email" }));
    expect(mocks.auth.login).toHaveBeenCalledWith("/season-pass/claim?recover=1");
  });

  it("does not automatically reopen checkout when the customer cancels", async () => {
    renderJourney("/season-pass?cancelled=1");
    expect(screen.getByRole("button", { name: "Continue to Stripe checkout" })).toBeInTheDocument();
    await waitFor(() => expect(mocks.api.post).not.toHaveBeenCalled());
  });
});
