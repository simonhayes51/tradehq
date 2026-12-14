import { setMarketPlatform, useMarketPlatform } from "../hooks/useMarketPlatform";
import "./MarketSwitch.css";

export default function MarketSwitch() {
  const platform = useMarketPlatform();
  return (
    <div className="pricing-market">
      <span>Price platform</span>
      <div role="group" aria-label="Price platform" data-market={platform}>
        {["console", "pc"].map((value) => (
          <button type="button" key={value} aria-pressed={platform === value}
            onClick={() => setMarketPlatform(value)}>
            {value === "pc" ? "PC" : "Console"}
          </button>
        ))}
      </div>
    </div>
  );
}
