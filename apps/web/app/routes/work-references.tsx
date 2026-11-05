import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus, Search, SquareStack } from "lucide-react";
import { useState, type FormEvent } from "react";
import { ErrorNotice, Loading, useCompany } from "../components";
import {
  companyPath,
  request,
  type Page,
  type WorkReference,
} from "../lib/api";

export default function WorkReferences() {
  const company = useCompany();
  const id = company.company.id;
  const tenantId = company.tenant.id;
  const label = company.configuration.payload.labels.work_reference;
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [creating, setCreating] = useState(false);
  const [code, setCode] = useState("");
  const [title, setTitle] = useState("");
  const client = useQueryClient();
  const list = useQuery({
    queryKey: ["work", tenantId, id, search, page],
    queryFn: () =>
      request<Page<WorkReference>>(
        companyPath(
          tenantId,
          id,
          `work-references/?page=${page}&search=${encodeURIComponent(search)}`,
        ),
      ),
  });
  const create = useMutation({
    mutationFn: () =>
      request(companyPath(tenantId, id, "work-references/"), {
        method: "POST",
        body: JSON.stringify({ code, title, description: "" }),
      }),
    onSuccess: async () => {
      setCreating(false);
      setCode("");
      setTitle("");
      setPage(1);
      await client.invalidateQueries({ queryKey: ["work", tenantId, id] });
      await client.invalidateQueries({ queryKey: ["activity", tenantId, id] });
    },
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    create.mutate();
  }
  return (
    <>
      <section className="page-heading">
        <div>
          <span className="eyebrow">SHARED MASTER DATA</span>
          <h1>{label}s</h1>
          <p className="muted">
            Register the work that future requisitions and documents will
            reference.
          </p>
        </div>
        {company.permissions.create_work_reference &&
          company.configuration.payload.modules.includes("projects") && (
            <button
              className="primary"
              onClick={() => {
                create.reset();
                setCreating(!creating);
              }}
            >
              <Plus size={18} />
              New {label.toLowerCase()}
            </button>
          )}
      </section>
      {creating && (
        <form className="panel inline-form" onSubmit={submit}>
          <h2>New {label.toLowerCase()}</h2>
          <div className="form-grid">
            <label>
              Code
              <input
                maxLength={32}
                required
                value={code}
                onChange={(e) => setCode(e.target.value)}
                autoFocus
              />
            </label>
            <label>
              Title
              <input
                maxLength={160}
                required
                value={title}
                onChange={(e) => setTitle(e.target.value)}
              />
            </label>
          </div>
          {create.error && <ErrorNotice error={create.error} />}
          <div className="form-actions">
            <button
              type="button"
              className="secondary"
              onClick={() => setCreating(false)}
            >
              Cancel
            </button>
            <button className="primary" disabled={create.isPending}>
              {create.isPending ? "Saving…" : "Save reference"}
            </button>
          </div>
        </form>
      )}
      <section className="panel">
        <div className="section-heading">
          <h2>
            All {label.toLowerCase()}s{" "}
            <span className="count">{list.data?.count ?? "—"}</span>
          </h2>
          <div className="search-field">
            <Search size={17} />
            <label className="sr-only" htmlFor="work-search">
              Search work references
            </label>
            <input
              id="work-search"
              placeholder="Search code or title"
              value={search}
              onChange={(e) => {
                setSearch(e.target.value);
                setPage(1);
              }}
            />
          </div>
        </div>
        {list.isPending ? (
          <Loading />
        ) : list.error ? (
          <ErrorNotice error={list.error} />
        ) : (
          <>
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>REFERENCE</th>
                    <th>TITLE</th>
                    <th>CREATED</th>
                    <th>STATUS</th>
                  </tr>
                </thead>
                <tbody>
                  {list.data.results.map((row) => (
                    <tr key={row.id}>
                      <td>
                        <span className="code">
                          <SquareStack size={16} />
                          {row.code}
                        </span>
                      </td>
                      <td>{row.title}</td>
                      <td>
                        {new Date(row.created_at).toLocaleDateString(
                          undefined,
                          { timeZone: company.company.timezone },
                        )}
                      </td>
                      <td>
                        <span className="status">Registered</span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {!list.data.count && (
              <p className="empty">
                No matching records.{" "}
                {company.permissions.create_work_reference
                  ? "Create a reference to get started."
                  : "Ask a company administrator to register work."}
              </p>
            )}
            <div className="pagination">
              <span>
                Page {page} · {list.data.count} records
              </span>
              <div>
                <button
                  className="secondary"
                  disabled={!list.data.previous}
                  onClick={() => setPage(page - 1)}
                >
                  Previous
                </button>
                <button
                  className="secondary"
                  disabled={!list.data.next}
                  onClick={() => setPage(page + 1)}
                >
                  Next
                </button>
              </div>
            </div>
          </>
        )}
      </section>
    </>
  );
}
