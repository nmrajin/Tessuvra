import { useQuery } from "@tanstack/react-query";
import {
  ArrowDownLeft,
  ArrowUpRight,
  Check,
  CheckCircle2,
  Clock3,
  Settings2,
  SquareStack,
} from "lucide-react";
import { Link } from "react-router";
import { ErrorNotice, useCompany } from "../components";
import {
  companyPath,
  request,
  type Activity,
  type Page,
  type WorkReference,
} from "../lib/api";

export default function Overview() {
  const company = useCompany();
  const id = company.company.id;
  const tenantId = company.tenant.id;
  const work = useQuery({
    queryKey: ["work", tenantId, id, "", 1],
    enabled: company.permissions.read_work_reference,
    queryFn: () =>
      request<Page<WorkReference>>(
        companyPath(tenantId, id, "work-references/"),
      ),
  });
  const activity = useQuery({
    queryKey: ["activity", tenantId, id],
    queryFn: () =>
      request<Page<Activity>>(companyPath(tenantId, id, "activity/")),
    enabled: company.permissions.read_activity,
  });
  const label = company.configuration.payload.labels.work_reference;
  return (
    <>
      <section className="page-heading">
        <div>
          <span className="eyebrow">YOUR COMPANY, CONNECTED</span>
          <h1>{company.configuration.payload.brand.display_name}</h1>
          <p className="muted">
            A clear starting point for your team and the work ahead.
          </p>
        </div>
        {company.permissions.configure_company && (
          <Link className="secondary" to="settings">
            <Settings2 size={17} />
            Configure workspace
          </Link>
        )}
      </section>
      <section className="hero-card">
        <div>
          <span className="pill light">
            <CheckCircle2 size={14} /> YOUR WORKSPACE
          </span>
          <h2>
            Keep work moving.
            <br />
            Make every decision visible.
          </h2>
          <p>
            Manage shared records, raise purchase requests and follow decisions
            across your company.
          </p>
          {company.permissions.read_requisitions ? (
            <Link to="requisitions" className="hero-link">
              Open purchase requisitions <ArrowUpRight size={18} />
            </Link>
          ) : company.permissions.read_work_reference ? (
            <Link to="work-references" className="hero-link">
              Open {label.toLowerCase()}s <ArrowUpRight size={18} />
            </Link>
          ) : company.permissions.read_catalog ? (
            <Link to="items" className="hero-link">
              Browse items <ArrowUpRight size={18} />
            </Link>
          ) : null}
        </div>
        <div className="foundation-visual" aria-hidden="true">
          <div className="visual-orbit" />
          <div className="visual-tile tile-one">
            <SquareStack size={23} />
            <span>Shared work</span>
          </div>
          <div className="visual-tile tile-two">
            <Check size={23} />
            <span>Scoped access</span>
          </div>
          <div className="visual-tile tile-three">
            <Settings2 size={23} />
            <span>Company settings</span>
          </div>
        </div>
      </section>
      <section className="metrics">
        <article className="metric">
          <span>{label}s</span>
          <strong>
            {!company.permissions.read_work_reference
              ? "—"
              : work.isPending
                ? "…"
                : (work.data?.count ?? "—")}
          </strong>
          <small>
            {company.permissions.read_work_reference
              ? "Saved in this company"
              : "Work-reference access is not assigned"}
          </small>
        </article>
        <article className="metric">
          <span>Published configuration</span>
          <strong>v{company.configuration.version}</strong>
          <small>Updated through company administration</small>
        </article>
        <article className="metric">
          <span>Your access</span>
          <strong className="metric-text">
            {company.role === "admin" ? "Administrator" : "Member"}
          </strong>
          <small>Your company role</small>
        </article>
      </section>
      {work.error && <ErrorNotice error={work.error} />}
      <section className="overview-grid">
        <article className="panel">
          <div className="section-heading">
            <h2>Recent work</h2>
            {company.permissions.read_work_reference && (
              <Link to="work-references">
                View all <ArrowUpRight size={15} />
              </Link>
            )}
          </div>
          {work.data?.results.length ? (
            work.data.results.slice(0, 4).map((row) => (
              <div className="work-row" key={row.id}>
                <span className="work-icon">
                  <ArrowDownLeft size={18} />
                </span>
                <div>
                  <strong>{row.title}</strong>
                  <small>{row.code}</small>
                </div>
                <span className="status">Registered</span>
              </div>
            ))
          ) : (
            <p className="empty">
              {company.permissions.read_work_reference
                ? "No work references registered yet."
                : "Your role does not include work references. Use the navigation to open your available tools."}
            </p>
          )}
        </article>
        <article className="panel">
          <div className="section-heading">
            <h2>
              {company.permissions.read_activity
                ? "Company activity"
                : "What comes next"}
            </h2>
            <Clock3 size={17} />
          </div>
          {activity.error && <ErrorNotice error={activity.error} />}
          {activity.data?.results.slice(0, 4).map((row) => (
            <div className="activity-row" key={row.id}>
              <span className="activity-dot" />
              <div>
                <strong>
                  {row.action.replaceAll(".", " ").replaceAll("_", " ")}
                </strong>
                <small>
                  {new Date(row.occurred_at).toLocaleString(undefined, {
                    timeZone: company.company.timezone,
                  })}
                </small>
              </div>
            </div>
          ))}
          {!company.permissions.read_activity && (
            <p className="empty">
              Your available tools appear in the navigation. Ask an
              administrator if you need access to another company workflow.
            </p>
          )}
        </article>
      </section>
      <section className="roadmap">
        <div>
          <span className="eyebrow">NEXT IN DEVELOPMENT</span>
          <h2>Complete workflows, one step at a time.</h2>
        </div>
        <div className="roadmap-tags">
          {Object.entries(company.module_registry)
            .filter(([, value]) => !value.available)
            .map(([key, value]) => (
              <span key={key}>
                {value.label}
                <small>Planned</small>
              </span>
            ))}
        </div>
      </section>
    </>
  );
}
