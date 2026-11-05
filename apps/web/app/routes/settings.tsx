import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, ExternalLink, Save, Send } from "lucide-react";
import { useState, type FormEvent } from "react";
import { ErrorNotice, useCompany } from "../components";
import {
  companyPath,
  request,
  type Configuration,
  type Revision,
} from "../lib/api";

export default function SettingsPage() {
  const company = useCompany();
  if (!company.permissions.configure_company)
    return (
      <section className="panel">
        <h1>Administrator access required</h1>
        <p>
          This account can read company work but cannot change configuration.
        </p>
      </section>
    );
  return (
    <ConfigurationForm
      key={`${company.company.id}:${company.configuration.version}`}
    />
  );
}

function ConfigurationForm() {
  const company = useCompany();
  const id = company.company.id;
  const tenantId = company.tenant.id;
  const client = useQueryClient();
  const [payload, setPayload] = useState<Configuration>(() =>
    structuredClone(company.configuration.payload),
  );
  const [saved, setSaved] = useState<Revision | null>(null);
  const [published, setPublished] = useState(false);
  const history = useQuery({
    queryKey: ["configuration", tenantId, id],
    queryFn: () =>
      request<{ revisions: Revision[] }>(
        companyPath(tenantId, id, "configuration/"),
      ),
  });
  const draft = useMutation({
    mutationFn: () =>
      request<Revision>(companyPath(tenantId, id, "configuration/"), {
        method: "POST",
        body: JSON.stringify({
          base_version: company.configuration.version,
          payload,
        }),
      }),
    onSuccess: async (revision) => {
      setSaved(revision);
      setPublished(false);
      await client.invalidateQueries({
        queryKey: ["configuration", tenantId, id],
      });
    },
  });
  const publish = useMutation({
    mutationFn: (revision: Revision) =>
      request<Revision>(
        companyPath(tenantId, id, `configuration/${revision.id}/publish/`),
        { method: "POST" },
      ),
    onSuccess: async () => {
      setPublished(true);
      await client.invalidateQueries({ queryKey: ["bootstrap"] });
      await client.invalidateQueries({
        queryKey: ["configuration", tenantId, id],
      });
      await client.invalidateQueries({ queryKey: ["activity", tenantId, id] });
    },
  });
  function changed(next: Configuration) {
    setPayload(next);
    setSaved(null);
    setPublished(false);
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    draft.mutate();
  }
  return (
    <>
      <section className="page-heading">
        <div>
          <span className="eyebrow">COMPANY CONTROL</span>
          <h1>Company settings</h1>
          <p className="muted">
            Preview a draft, then publish it to this company’s workspace.
          </p>
        </div>
        <a
          className="secondary"
          href={`/admin/foundation/configurationrevision/?tenant=${tenantId}`}
          target="_blank"
          rel="noreferrer"
        >
          Django admin
          <ExternalLink size={16} />
        </a>
      </section>
      <div className="settings-grid">
        <form className="panel settings-form" onSubmit={submit}>
          <div className="section-heading">
            <h2>Workspace identity</h2>
            <span className="pill">Company-scoped</span>
          </div>
          <label>
            Display name
            <input
              maxLength={80}
              required
              value={payload.brand.display_name}
              onChange={(e) =>
                changed({
                  ...payload,
                  brand: { ...payload.brand, display_name: e.target.value },
                })
              }
            />
          </label>
          <label>
            Brand accent
            <div className="color-field">
              <input
                type="color"
                aria-label="Brand accent color"
                value={payload.brand.accent}
                onChange={(e) =>
                  changed({
                    ...payload,
                    brand: { ...payload.brand, accent: e.target.value },
                  })
                }
              />
              <span>{payload.brand.accent}</span>
            </div>
          </label>
          <h3>Your terminology</h3>
          <label>
            Work reference label
            <input
              maxLength={50}
              required
              value={payload.labels.work_reference}
              onChange={(e) =>
                changed({
                  ...payload,
                  labels: { ...payload.labels, work_reference: e.target.value },
                })
              }
            />
          </label>
          <div className="form-grid">
            <label>
              Customer label
              <input
                maxLength={50}
                required
                value={payload.labels.customer}
                onChange={(e) =>
                  changed({
                    ...payload,
                    labels: { ...payload.labels, customer: e.target.value },
                  })
                }
              />
            </label>
            <label>
              Supplier label
              <input
                maxLength={50}
                required
                value={payload.labels.supplier}
                onChange={(e) =>
                  changed({
                    ...payload,
                    labels: { ...payload.labels, supplier: e.target.value },
                  })
                }
              />
            </label>
          </div>
          <h3>Enabled capabilities</h3>
          {Object.entries(company.module_registry)
            .filter(([, item]) => item.available)
            .map(([key, item]) => (
              <label className="checkbox" key={key}>
                <input
                  type="checkbox"
                  checked={payload.modules.includes(key)}
                  onChange={(e) =>
                    changed({
                      ...payload,
                      modules: e.target.checked
                        ? [...payload.modules, key]
                        : payload.modules.filter((value) => value !== key),
                    })
                  }
                />
                {item.label}
              </label>
            ))}
          <p className="muted small">
            Disabling hides new entry points and blocks new records. Existing
            records remain available through authorized reads.
          </p>
          {draft.error && <ErrorNotice error={draft.error} />}
          {publish.error && <ErrorNotice error={publish.error} />}
          <div className="form-actions">
            <button
              className="secondary"
              disabled={
                draft.isPending || !company.permissions.draft_configuration
              }
            >
              <Save size={16} />
              {draft.isPending ? "Saving…" : "Save draft"}
            </button>
            <button
              type="button"
              className="primary"
              disabled={
                !saved ||
                publish.isPending ||
                !company.permissions.publish_configuration
              }
              onClick={() => saved && publish.mutate(saved)}
            >
              <Send size={16} />
              {publish.isPending ? "Publishing…" : "Publish draft"}
            </button>
          </div>
          {saved && (
            <p role="status" className="success">
              Revision {saved.version} saved. Review the preview before
              publishing.
            </p>
          )}
          {published && (
            <p role="status" className="success">
              Configuration published.
            </p>
          )}
        </form>
        <aside>
          <div className="preview-card">
            <span className="eyebrow">DRAFT PREVIEW</span>
            <div
              className="preview-accent"
              style={{ background: payload.brand.accent }}
            />
            <h2>{payload.brand.display_name}</h2>
            <p>{payload.labels.work_reference}s</p>
            <small>
              {payload.modules.length
                ? payload.modules
                    .map((key) => company.module_registry[key]?.label)
                    .join(", ")
                : "No work module enabled"}
            </small>
          </div>
          <div className="panel history-panel">
            <h2>Configuration history</h2>
            {history.error && <ErrorNotice error={history.error} />}
            {history.data?.revisions.map((revision) => (
              <div className="revision-row" key={revision.id}>
                <div>
                  <strong>Revision {revision.version}</strong>
                  <small>{revision.status}</small>
                </div>
                {revision.status === "published" ? (
                  <CheckCircle2 size={17} />
                ) : (
                  <button
                    className="text-button"
                    onClick={() => {
                      setPayload(revision.payload);
                      setSaved(revision);
                    }}
                  >
                    Review
                  </button>
                )}
              </div>
            ))}
          </div>
        </aside>
      </div>
    </>
  );
}
