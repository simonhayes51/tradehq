import { expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import MarketSwitch from "./MarketSwitch";
import { useFutggOpportunities, useFutggPlayer, useStrategyFinder } from "../hooks/useFutggMarket";
import { useDashboard } from "../hooks/useDashboard";
import { api } from "../lib/api";

vi.mock("../lib/api", () => ({ api: { get: vi.fn() } }));

function Feed() {
  const feed = useFutggOpportunities();
  const player = useFutggPlayer(7);
  const strategy = useStrategyFinder("best_overall");
  const dashboard = useDashboard();
  return <>
    <MarketSwitch />
    <output>{[feed, player, strategy, dashboard].map(q => q.data?.price).join("/")}</output>
  </>;
}

it("switches all price requests together and reuses only the matching market cache", async () => {
  api.get.mockImplementation(async (path, opts) => ({
    data: path === "/api/watchlist" ? [] : { price: opts.params.platform === "pc" ? 200 : 100 },
  }));
  const client = new QueryClient();
  render(<QueryClientProvider client={client}><Feed /></QueryClientProvider>);
  await screen.findByText("100/100/100/100");
  fireEvent.click(screen.getByText("PC"));
  expect(screen.queryByText("100/100/100/100")).toBeNull();
  await screen.findByText("200/200/200/200");
  expect(localStorage.getItem("eafc.marketPlatform")).toBe("pc");
  expect(screen.getByText("PC").getAttribute("aria-pressed")).toBe("true");
  fireEvent.click(screen.getByText("Console"));
  await screen.findByText("100/100/100/100");
  client.clear();
});
