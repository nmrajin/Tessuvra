import {
  BookOpenCheck,
  Boxes,
  Landmark,
  Receipt,
  ShieldCheck,
  ShoppingCart,
  Truck,
  type LucideIcon,
} from "lucide-react";
import { Link } from "react-router";

const areas: { icon: LucideIcon; title: string; text: string }[] = [
  {
    icon: ShoppingCart,
    title: "Purchasing",
    text: "Requisitions with independent approval, purchase orders and partial receipts.",
  },
  {
    icon: Boxes,
    title: "Stock control",
    text: "Warehouse transfers, issues, supplier and customer returns, opening stock, counts and the stock card.",
  },
  {
    icon: Truck,
    title: "Sales",
    text: "Confirmed orders, reservations with expiry, dispatch and reversal.",
  },
  {
    icon: Receipt,
    title: "Customer and supplier accounting",
    text: "Invoices, bills, split payments, credits, refunds, aging and statements.",
  },
  {
    icon: BookOpenCheck,
    title: "General ledger",
    text: "Journals with independent posting, period close, trial balance, financial statements and cash flow.",
  },
  {
    icon: Landmark,
    title: "Bank reconciliation",
    text: "CSV statements with single, grouped and split matches.",
  },
];

const controls = [
  {
    title: "Isolated by design",
    text: "Tenant and company isolation is enforced in the database with row-level security.",
  },
  {
    title: "Access you can separate",
    text: "MFA and role-based permissions, with separate grants for sensitive actions.",
  },
  {
    title: "Append-only corrections",
    text: "Posted records are reversed, never edited.",
  },
  {
    title: "Traceable imports",
    text: "An audit trail, plus CSV imports with previews and all-or-nothing posting.",
  },
];

function LogoMark() {
  return (
    <svg
      className="landing-logo"
      viewBox="0 0 32 32"
      width="32"
      height="32"
      aria-hidden="true"
      focusable="false"
    >
      <rect width="32" height="32" rx="8" fill="#113f35" />
      <g stroke="#ffffff" strokeWidth="3" strokeLinecap="round">
        <path d="M10 9.5h12" />
        <path d="M16 9.5v13" />
      </g>
      <g stroke="#b5d4a4" strokeWidth="2" strokeLinecap="round">
        <path d="M5.5 14h6" />
        <path d="M5.5 18h6" />
        <path d="M5.5 22h6" />
        <path d="M20.5 14h6" />
        <path d="M20.5 18h6" />
        <path d="M20.5 22h6" />
      </g>
    </svg>
  );
}

export function Landing() {
  const year = new Date().getFullYear();
  return (
    <div className="landing">
      <header className="landing-header">
        <div className="landing-inner landing-header-row">
          <span className="landing-brand">
            <LogoMark />
            Tessuvra
          </span>
          <Link to="/login" className="secondary">
            Sign in
          </Link>
        </div>
      </header>
      <main id="main-content" tabIndex={-1}>
        <section className="landing-hero">
          <div className="landing-inner landing-hero-body">
            <span className="eyebrow">BUSINESS OPERATIONS, ONE LEDGER</span>
            <h1>
              Purchasing, stock and accounting that{" "}
              <em>agree with each other</em>.
            </h1>
            <p>
              One codebase for hosted workspaces and dedicated installations.
              Every stock and money movement is posted under company controls.
            </p>
            <div className="landing-cta">
              <Link to="/login" className="landing-cta-primary">
                Sign in to your workspace
              </Link>
              <Link to="/forgot-password" className="landing-cta-link">
                Forgot password?
              </Link>
            </div>
          </div>
        </section>

        <section
          className="landing-section"
          aria-labelledby="landing-workspace"
        >
          <div className="landing-inner">
            <h2 id="landing-workspace">What's in the workspace</h2>
            <ul className="landing-grid">
              {areas.map(({ icon: Icon, title, text }) => (
                <li key={title} className="landing-card">
                  <Icon size={22} aria-hidden="true" />
                  <h3>{title}</h3>
                  <p>{text}</p>
                </li>
              ))}
            </ul>
          </div>
        </section>

        <section
          className="landing-section landing-section-tight"
          aria-labelledby="landing-control"
        >
          <div className="landing-inner">
            <h2 id="landing-control">
              <ShieldCheck size={22} aria-hidden="true" />
              Built for control
            </h2>
            <ul className="landing-points">
              {controls.map(({ title, text }) => (
                <li key={title}>
                  <h3>{title}</h3>
                  <p>{text}</p>
                </li>
              ))}
            </ul>
          </div>
        </section>

        <section className="landing-band" aria-labelledby="landing-hosting">
          <div className="landing-inner landing-band-body">
            <h2 id="landing-hosting">Hosted or dedicated</h2>
            <p>
              The hosted service and dedicated installations run the same
              application, API and migrations.
            </p>
          </div>
        </section>
      </main>
      <footer className="landing-footer">
        <div className="landing-inner landing-footer-row">
          <span>&copy; {year} Omilique IT</span>
          <nav aria-label="Footer">
            <Link to="/login">Sign in</Link>
          </nav>
          <span>Apache License 2.0</span>
        </div>
      </footer>
    </div>
  );
}
