import { useSyncExternalStore } from "react";

const key = "eafc.marketPlatform";
const listeners = new Set();

function readPreference() {
  try {
    return localStorage.getItem(key) === "pc" ? "pc" : "console";
  } catch {
    return "console";
  }
}

let current = readPreference();

function subscribe(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function useMarketPlatform() {
  return useSyncExternalStore(subscribe, () => current, () => "console");
}

export function setMarketPlatform(value) {
  if (value !== "pc" && value !== "console") return;
  current = value;
  try {
    localStorage.setItem(key, value);
  } catch {
    // The selected market still works when storage is disabled.
  }
  listeners.forEach((listener) => listener());
}
