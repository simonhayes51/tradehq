import { useEffect, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { Check, Loader2, Shield } from "lucide-react";
import api from "../axios";
import { useAuth } from "../context/AuthContext";
import { useEntitlements } from "../context/EntitlementsContext";
import { EVENTS, track } from "../lib/analytics";
import { headlinePrice, useBillingPlans } from "../v2/hooks/useBillingPlans";
import "./signup.css";

const CLAIM = "/season-pass/claim";
const opts = { __skipAuthRedirect: true, __noRetry: true };
let openingCheckout = null;

function openCheckout() {
  // React StrictMode and repeated mounts can share the in-flight request;
  // the backend also reuses the Checkout Session associated with the cookie.
  if (!openingCheckout) {
    track(EVENTS.CHECKOUT_STARTED, { plan: "fc27_pass" });
    openingCheckout = api.post("/api/billing/fc27-pass/guest-checkout", {}, opts)
      .then(({ data }) => data)
      .finally(() => { openingCheckout = null; });
  }
  return openingCheckout;
}

function Card({ children }) {
  return <main className="signup-page">
    <div className="signup-card">
      <Link to="/" className="signup-brand">EAFC<b>.Live</b></Link>
      {children}
    </div>
  </main>;
}

function Support() {
  return <p className="signup-signin">
    Need help? <a href="mailto:support@eafc.live">Contact support</a> with your Stripe receipt.
  </p>;
}

function safeError(err, fallback) {
  const detail = err?.response?.data?.detail;
  return typeof detail === "string" && detail.length < 220 ? detail : fallback;
}

export function SeasonPassCheckout() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const cancelled = searchParams.get("cancelled") === "1";
  const { data: plans } = useBillingPlans();
  const price = headlinePrice(plans);
  const [busy, setBusy] = useState(!cancelled);
  const [error, setError] = useState("");

  async function start(isLive = () => true) {
    setBusy(true);
    setError("");
    try {
      const result = await openCheckout();
      if (!isLive()) return;
      if (result?.claimRequired) {
        navigate(CLAIM, { replace: true });
        return;
      }
      if (!result?.checkoutUrl) throw new Error("Checkout did not open");
      // The URL is produced by the backend's verified Stripe Checkout API.
      // Replace the intermediary route, so the Back button does not reopen checkout.
      window.location.replace(result.checkoutUrl);
    } catch (err) {
      if (isLive()) {
        setError(safeError(err, "Couldn't open secure checkout. Please try again."));
        setBusy(false);
      }
    }
  }

  useEffect(() => {
    if (cancelled) return undefined;
    let live = true;
    start(() => live);
    return () => { live = false; };
    // The route is the explicit purchase CTA. Do not make a second request
    // on every plan-query/auth render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cancelled]);

  return <Card>
    <h1>FC27 Season Pass{price ? ` — ${price}` : ""}</h1>
    <p className="signup-lede">
      Full Elite access through 31 August 2027. One payment, no subscription or automatic renewal.
      Link your Discord account after paying.
    </p>
    {cancelled && <p className="signup-lede">Checkout was closed. If you haven't paid, you can resume below.</p>}
    {error && <p className="signup-error" role="alert">{error}</p>}
    <button className="signup-cta" type="button" disabled={busy} onClick={() => start()}>
      {busy ? <><Loader2 size={17} className="spin" /> Opening secure Stripe checkout…</> : "Continue to Stripe checkout"}
    </button>
    <p className="signup-reassure"><Shield size={14} style={{ display: "inline", verticalAlign: "middle" }} /> Secure one-time payment via Stripe.</p>
    <p className="signup-signin">Already paid? <Link to={CLAIM}>Activate or recover your pass</Link></p>
    <p className="signup-signin">Already an Elite member? <Link to="/billing">Manage your account</Link></p>
    <p className="signup-legal">By purchasing access, you agree to our <Link to="/terms">Terms</Link> and <Link to="/privacy">Privacy Policy</Link>.</p>
  </Card>;
}

export function SeasonPassClaim() {
  const { isAuthenticated, isLoading, user, login, checkAuthStatus } = useAuth();
  const { refreshEntitlements } = useEntitlements();
  const [searchParams] = useSearchParams();
  const [state, setState] = useState("loading");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [retry, setRetry] = useState(0);
  const returned = searchParams.get("payment") === "success";
  const linkingError = searchParams.has("error");

  useEffect(() => {
    if (isLoading) return undefined;
    let live = true;
    let timer;
    let attempts = 0;
    async function load() {
      try {
        const { data } = await api.get("/api/billing/fc27-pass/guest-status", opts);
        if (!live) return;
        setState(data?.state || "none");
        setError("");
        // Stripe might redirect before the signed webhook lands. Poll for
        // a limited time, but never interpret the return URL as paid.
        if ((data?.state === "pending" || (returned && data?.state === "none")) && ++attempts < 20) {
          timer = window.setTimeout(load, 2000);
        }
      } catch (err) {
        if (!live) return;
        setState("unavailable");
        setError(safeError(err, "Couldn't check your purchase yet. Please try again."));
      }
    }
    load();
    return () => { live = false; window.clearTimeout(timer); };
  }, [isAuthenticated, isLoading, returned, retry]);

  async function activate() {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const { data } = await api.post("/api/billing/fc27-pass/guest-claim", {}, opts);
      setState(data?.state || "none");
      if (data?.state === "claimed") {
        await refreshEntitlements({ force: true });
        await checkAuthStatus();
      }
    } catch (err) {
      setError(safeError(err, "Couldn't link your pass. Your payment has not been used up; try again."));
    } finally {
      setBusy(false);
    }
  }

  function linkDiscord(recover = false) {
    // The backend binds the OAuth state to this browser and only asks for
    // the email scope when the buyer explicitly chooses receipt recovery.
    login(CLAIM + (recover ? "?recover=1" : ""));
  }

  if (state === "claimed" && isAuthenticated) {
    return <Card>
      <h1><Check size={27} style={{ display: "inline", color: "#39ff8a" }} /> Elite is active!</h1>
      <p className="signup-lede">Your FC27 Season Pass is linked to {user?.global_name || user?.username || "your account"}. Full access through 31 August 2027.</p>
      <Link className="signup-cta" to="/welcome?from=%2Fopportunities">Start trading</Link>
      <p className="signup-signin"><Link to="/billing">View your membership</Link></p>
    </Card>;
  }

  return <Card>
    <h1>{state === "paid" ? "Payment confirmed!" : state === "linked" ? "Pass already linked" : state === "failed" ? "Payment not completed" : "Activate your FC27 Season Pass"}</h1>
    {linkingError && <p className="signup-error" role="alert">Discord linking didn't finish. You can safely try again without paying again.</p>}
    {error && <p className="signup-error" role="alert">{error}</p>}
    {state === "paid" ? <>
      <p className="signup-lede">Your payment is saved. {isAuthenticated ? "Activate Elite on the account below." : "Link Discord to create or connect your EAFC.Live account and unlock Elite — no further payment."}</p>
      {isAuthenticated ? <>
        <button className="signup-cta" disabled={busy} onClick={activate}>
          {busy ? "Activating…" : `Activate Elite for ${user?.global_name || user?.username || "your account"}`}
        </button>
        <p className="signup-signin">Wrong account? <button type="button" className="season-pass-text-button" onClick={() => linkDiscord()}>Link a different Discord account</button></p>
      </> : <button className="signup-cta" type="button" onClick={() => linkDiscord()}>Link Discord &amp; activate Elite</button>}
      <p className="signup-reassure">Your pass can be linked only once. You can return to this page in the same browser.</p>
    </> : state === "loading" ? (
      <p className="signup-lede" role="status">Checking your purchase…</p>
    ) : state === "linked" ? (
      <>
        <p className="signup-lede">This purchase has already been linked. Sign in with the Discord account you used to activate it.</p>
        <Link className="signup-cta" to="/billing">View membership or sign in</Link>
      </>
    ) : state === "failed" ? (
      <>
        <p className="signup-lede">Stripe has reported a payment failure. You can open a new checkout if you still want the pass.</p>
        <Link className="signup-cta" to="/season-pass?cancelled=1">Try payment again</Link>
      </>
    ) : (
      <>
        <p className="signup-lede">{state === "pending"
          ? "We're waiting for Stripe to confirm your payment. Some payment methods take longer. If you have paid, please don't make another payment."
          : "We couldn't find a confirmed purchase in this browser yet. If you've paid, use the Discord account whose verified email matches the email you entered at Stripe."}</p>
        <button className="signup-cta" type="button" onClick={() => setRetry(n => n + 1)}>Check payment again</button>
        <p className="signup-signin"><button type="button" className="season-pass-text-button" onClick={() => linkDiscord(true)}>Recover using my Discord email</button></p>
        {state === "pending" && <p className="signup-signin"><Link to="/season-pass?cancelled=1">Resume unfinished checkout</Link></p>}
      </>
    )}
    <Support />
    <p className="signup-legal">By linking your account, you agree to our <Link to="/terms">Terms</Link> and <Link to="/privacy">Privacy Policy</Link>.</p>
  </Card>;
}
