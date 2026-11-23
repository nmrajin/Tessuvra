import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Building2,
  ClipboardList,
  Boxes,
  Ruler,
  Users,
  ChevronDown,
  LayoutDashboard,
  Layers3,
  LogOut,
  PanelLeft,
  Settings2,
  ShieldCheck,
  SquareStack,
} from "lucide-react";
import {
  Navigate,
  NavLink,
  Link,
  Outlet,
  useNavigate,
  useParams,
} from "react-router";
import { useState, useEffect, useRef } from "react";
import {
  CompanyContext,
  ErrorNotice,
  Loading,
  useSession,
} from "../components";
import { companyTheme } from "../lib/theme";
import { bootstrapKey, companyPath, request, type Bootstrap } from "../lib/api";

export default function CompanyLayout() {
  const { tenantId = "", companyId = "" } = useParams();
  const session = useSession();
  const client = useQueryClient();
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const [mobile, setMobile] = useState(false);
  const asideRef = useRef<HTMLElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const wasOpen = useRef(false);
  useEffect(() => {
    const media = window.matchMedia("(max-width: 900px)");
    const sync = () => setMobile(media.matches);
    sync();
    media.addEventListener("change", sync);
    return () => media.removeEventListener("change", sync);
  }, []);
  useEffect(() => {
    if (!mobile || !open) {
      if (wasOpen.current && mobile) toggleRef.current?.focus();
      wasOpen.current = false;
      return;
    }
    wasOpen.current = true;
    const aside = asideRef.current!;
    aside.querySelector<HTMLButtonElement>(".drawer-close")?.focus();
    const trap = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        setOpen(false);
      }
      if (event.key !== "Tab") return;
      const controls = [
        ...aside.querySelectorAll<HTMLElement>(
          "a[href],button:not([disabled]),select:not([disabled])",
        ),
      ];
      const first = controls[0],
        last = controls[controls.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last?.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first?.focus();
      }
    };
    aside.addEventListener("keydown", trap);
    return () => aside.removeEventListener("keydown", trap);
  }, [mobile, open]);
  const granted = session.data?.tenants.some(
    (account) =>
      account.id === tenantId &&
      account.companies.some((company) => company.id === companyId),
  );
  const email = session.data?.user?.email ?? "";
  const bootstrap = useQuery({
    queryKey: bootstrapKey(tenantId, companyId, email),
    queryFn: ({ signal }) =>
      request<Bootstrap>(companyPath(tenantId, companyId, "bootstrap/"), {
        signal,
      }),
    enabled: Boolean(session.data?.authenticated && granted),
    staleTime: 0,
  });
  const logout = useMutation({
    mutationFn: () => request("auth/logout/", { method: "POST" }),
    onSuccess: () => {
      client.clear();
      navigate("/login", { replace: true });
    },
  });
  if (session.data && !session.data.authenticated)
    return <Navigate to="/login" replace />;
  if (
    session.error ||
    bootstrap.error ||
    (session.data?.authenticated && !granted)
  )
    return (
      <main id="main-content" tabIndex={-1} className="error-screen">
        <h1>Workspace unavailable</h1>
        <ErrorNotice error={session.error || bootstrap.error} />
        <a href="/">Choose an available company</a>
        <p>
          <Link to="/security">Account security and MFA</Link> ·{" "}
          <Link to="/login">Sign in again</Link>
        </p>
      </main>
    );
  if (!bootstrap.data || !session.data) return <Loading />;
  const data = bootstrap.data;
  const root = `/tenants/${tenantId}/companies/${companyId}`;
  const account = session.data.tenants.find((tenant) => tenant.id === tenantId);
  const changeCompany = (id: string) => {
    client.removeQueries({
      predicate: (query) => query.queryKey[0] !== "session",
    });
    setOpen(false);
    navigate(`/tenants/${tenantId}/companies/${id}`);
  };
  return (
    <CompanyContext.Provider key={`${tenantId}:${companyId}`} value={data}>
      <div
        className={`workspace ${open ? "nav-open" : ""}`}
        style={companyTheme(data.configuration.payload.brand.accent)}
      >
        {mobile && open && (
          <div
            className="drawer-backdrop"
            aria-hidden="true"
            onClick={() => setOpen(false)}
          />
        )}
        <aside
          id="workspace-navigation"
          ref={asideRef}
          className="sidebar"
          inert={mobile && !open}
          aria-hidden={mobile && !open}
          role={mobile ? "dialog" : undefined}
          aria-modal={mobile && open ? true : undefined}
          aria-label="Workspace navigation"
        >
          {mobile && (
            <button
              className="drawer-close text-button"
              onClick={() => setOpen(false)}
            >
              Close navigation
            </button>
          )}
          <NavLink to={root} className="wordmark">
            <Layers3 size={24} /> TESSUVRA<span>ERP</span>
          </NavLink>
          <span className="scope-caption">Customer account</span>
          <div className="company-picker">
            <Building2 size={19} />
            <label className="sr-only" htmlFor="tenant">
              Customer account
            </label>
            <select
              id="tenant"
              value={tenantId}
              disabled={session.data.deployment_mode === "standalone"}
              onChange={(e) => {
                const next = session.data.tenants.find(
                  (tenant) => tenant.id === e.target.value,
                );
                if (!next?.companies[0]) return;
                client.removeQueries({
                  predicate: (query) => query.queryKey[0] !== "session",
                });
                setOpen(false);
                navigate(
                  `/tenants/${next.id}/companies/${next.companies[0].id}`,
                );
              }}
            >
              {session.data.tenants
                .filter((tenant) => tenant.companies.length)
                .map((tenant) => (
                  <option key={tenant.id} value={tenant.id}>
                    {tenant.name}
                  </option>
                ))}
            </select>
            <ChevronDown size={14} />
          </div>
          <span className="scope-caption">Company</span>
          <div className="company-picker">
            <Building2 size={19} />
            <label className="sr-only" htmlFor="company">
              Company
            </label>
            <select
              id="company"
              value={companyId}
              onChange={(e) => changeCompany(e.target.value)}
            >
              {account?.companies.map((company) => (
                <option key={company.id} value={company.id}>
                  {company.name}
                </option>
              ))}
            </select>
            <ChevronDown size={14} />
          </div>
          <span className="nav-caption">WORKSPACE</span>
          <nav aria-label="Workspace">
            <NavLink end to={root} onClick={() => setOpen(false)}>
              <LayoutDashboard size={19} />
              Overview
            </NavLink>
            {data.permissions.read_work_reference &&
              data.configuration.payload.modules.includes("projects") && (
                <NavLink
                  to={`${root}/work-references`}
                  onClick={() => setOpen(false)}
                >
                  <SquareStack size={19} />
                  {data.configuration.payload.labels.work_reference}s
                </NavLink>
              )}
            {data.permissions.read_requisitions && (
              <NavLink
                to={`${root}/requisitions`}
                onClick={() => setOpen(false)}
              >
                <ClipboardList size={19} />
                Purchase requisitions
              </NavLink>
            )}
            {data.permissions.read_requisitions && (
              <NavLink
                to={`${root}/purchase-orders`}
                onClick={() => setOpen(false)}
              >
                <ClipboardList size={19} />
                Purchase orders
              </NavLink>
            )}
            {data.permissions.read_inventory && (
              <NavLink to={`${root}/stock`} onClick={() => setOpen(false)}>
                <Boxes size={19} />
                Stock control
              </NavLink>
            )}
            {data.permissions.read_inventory && (
              <NavLink
                to={`${root}/stock-documents`}
                onClick={() => setOpen(false)}
              >
                <Boxes size={19} />
                Stock documents
              </NavLink>
            )}
            {data.permissions.read_sales && (
              <NavLink
                to={`${root}/sales-orders`}
                onClick={() => setOpen(false)}
              >
                <Boxes size={19} /> Sales orders
              </NavLink>
            )}
            {data.permissions.read_finance && (
              <NavLink to={`${root}/accounting`} onClick={() => setOpen(false)}>
                <Boxes size={19} />
                General ledger
              </NavLink>
            )}
            {data.permissions.read_finance &&
              data.permissions.read_inventory && (
                <NavLink
                  to={`${root}/valuation`}
                  onClick={() => setOpen(false)}
                >
                  <Boxes size={19} />
                  Stock valuation
                </NavLink>
              )}
            {data.permissions.read_finance &&
              data.permissions.read_payables && (
                <NavLink to={`${root}/payables`} onClick={() => setOpen(false)}>
                  <Boxes size={19} />
                  Supplier accounting
                </NavLink>
              )}
            {data.permissions.read_finance &&
              data.permissions.read_receivables && (
                <NavLink
                  to={`${root}/receivables`}
                  onClick={() => setOpen(false)}
                >
                  <Boxes size={19} />
                  Customer accounting
                </NavLink>
              )}
            {data.permissions.configure_requisitions && (
              <NavLink
                to={`${root}/requisition-policy`}
                onClick={() => setOpen(false)}
              >
                <ShieldCheck size={19} />
                Approval policy
              </NavLink>
            )}
            {data.permissions.configure_company && (
              <NavLink to={`${root}/settings`} onClick={() => setOpen(false)}>
                <Settings2 size={19} />
                Company settings
              </NavLink>
            )}
            {data.permissions.manage_access && (
              <NavLink to={`${root}/access`} onClick={() => setOpen(false)}>
                <ShieldCheck size={19} />
                Team & access
              </NavLink>
            )}
            {(data.permissions.read_catalog ||
              data.permissions.read_partners) && (
              <span className="nav-caption">MASTER DATA</span>
            )}
            {data.permissions.read_catalog && (
              <>
                <NavLink to={`${root}/items`} onClick={() => setOpen(false)}>
                  <Boxes size={19} />
                  Items
                </NavLink>
                <NavLink to={`${root}/units`} onClick={() => setOpen(false)}>
                  <Ruler size={19} />
                  Units
                </NavLink>
              </>
            )}
            {data.permissions.read_partners && (
              <NavLink to={`${root}/partners`} onClick={() => setOpen(false)}>
                <Users size={19} />
                {data.configuration.payload.labels.customer}s &amp;{" "}
                {data.configuration.payload.labels.supplier}s
              </NavLink>
            )}
            <NavLink to="/security">
              <ShieldCheck size={19} />
              Account security
            </NavLink>
          </nav>
          <div className="sidebar-bottom">
            <button
              className="user-button"
              onClick={() => logout.mutate()}
              disabled={logout.isPending}
            >
              <span className="avatar">{email.slice(0, 1).toUpperCase()}</span>
              <span>
                {session.data.user?.name || "Your account"}
                <small>
                  {data.role === "admin" ? "Company administrator" : "Member"}
                </small>
              </span>
              <LogOut size={17} />
            </button>
            {logout.error && <ErrorNotice error={logout.error} />}
          </div>
        </aside>
        <div className="workspace-main" inert={mobile && open}>
          <header className="topbar">
            <button
              className="mobile-toggle"
              ref={toggleRef}
              aria-controls="workspace-navigation"
              onClick={() => setOpen(!open)}
              aria-label="Toggle navigation"
              aria-expanded={open}
            >
              <PanelLeft size={20} />
            </button>
            <span className="breadcrumb">
              {data.tenant.name} <span>/</span> {data.company.name}
            </span>
            <span className="version-chip">
              <span />
              Configuration v{data.configuration.version}
            </span>
          </header>
          <main id="main-content" tabIndex={-1} className="page">
            <Outlet />
          </main>
          <footer className="workspace-footer">
            <span>Tessuvra ERP · Foundation preview</span>
            <span>
              {data.company.currency} · {data.company.timezone}
            </span>
          </footer>
        </div>
      </div>
    </CompanyContext.Provider>
  );
}
