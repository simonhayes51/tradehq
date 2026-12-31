import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const source = readFileSync(new URL("./Billing.jsx", import.meta.url), "utf8");

describe("FC27 season pass contract", () => {
  it("offers one personal purchase with no recurring checkout or countdown", () => {
    expect(source).toContain("/api/billing/fc27-pass/checkout");
    expect(source).toContain("Full Elite access through 31 August 2027");
    expect(source).toContain("No free trial, monthly charges or automatic renewal");
    expect(source).not.toContain("/api/billing/create-checkout-session");
    expect(source).not.toContain("sales_end_utc");
    expect(source).not.toContain("seasonSaving");
    expect(source).not.toContain("billingCycle");
  });

  it("uses Elite consistently and retains legacy billing management", () => {
    expect(source).toContain("ELITE ACTIVE");
    expect(source).toContain("the Elite channel");
    expect(source).toContain("Cancel renewal");
    expect(source).toContain("/api/billing/cancel-subscription");
    expect(source).not.toContain("PREMIUM ACTIVE");
  });

  it("fails checkout closed when live Stripe pricing is unavailable", () => {
    expect(source).toContain("const checkoutAvailable = activePlan?.configured === true && Boolean(priceDisplay)");
    expect(source).toContain("disabled={loading || !checkoutAvailable");
    expect(source).toContain("if (loading || !checkoutAvailable) return");
  });
});
