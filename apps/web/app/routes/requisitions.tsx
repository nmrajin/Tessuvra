import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import { statusLabel, type RequisitionPage } from "../lib/purchasing";
import { RequisitionEditor } from "../requisition-editor";

export default function RequisitionsPage() {
  const company = useCompany();
  if (!company.permissions.read_requisitions)
    return (
      <section className="panel">
        <h1>Requisition access required</h1>
        <p>Ask an administrator for requisition read permission.</p>
      </section>
    );
  return <RequisitionList />;
}
function RequisitionList() {
  const company = useCompany(),
    navigate = useNavigate();
  const [search, setSearch] = useState(""),
    [status, setStatus] = useState(""),
    [page, setPage] = useState(1),
    [creating, setCreating] = useState(false);
  const params = new URLSearchParams({ search, page: String(page) });
  if (status) params.set("status", status);
  const list = useQuery({
    queryKey: [
      "requisitions",
      company.tenant.id,
      company.company.id,
      search,
      status,
      page,
    ],
    queryFn: ({ signal }) =>
      request<RequisitionPage>(
        companyPath(
          company.tenant.id,
          company.company.id,
          `requisitions/?${params}`,
        ),
        { signal },
      ),
  });
  const enabled = company.configuration.payload.modules.includes("purchasing");
  return (
    <>
      <section className="page-heading">
        <div>
          <span className="eyebrow">PURCHASING</span>
          <h1>Purchase requisitions</h1>
          <p className="muted">
            Request goods or services, with a recorded independent approval.
          </p>
        </div>
        <div className="master-heading-actions">
          <button className="secondary" onClick={() => list.refetch()}>
            Refresh requisitions
          </button>
          {enabled &&
            company.permissions.create_requisitions &&
            company.permissions.read_catalog && (
              <button className="primary" onClick={() => setCreating(true)}>
                New requisition
              </button>
            )}
        </div>
      </section>
      {!enabled && (
        <p role="status" className="panel">
          New requisitions are disabled. Existing documents and pending
          decisions remain available.
        </p>
      )}
      {!company.permissions.read_catalog &&
        company.permissions.create_requisitions && (
          <p className="panel">
            Catalog read permission is required to select requisition items.
          </p>
        )}
      {creating && (
        <RequisitionEditor
          onClose={() => setCreating(false)}
          onSaved={(row) => navigate(`${row.id}`)}
        />
      )}
      <section className="panel">
        <div className="master-filters">
          <label>
            Search requisitions
            <input
              type="search"
              maxLength={100}
              value={search}
              onChange={(e) => {
                setSearch(e.target.value);
                setPage(1);
              }}
            />
          </label>
          <label>
            Status
            <select
              value={status}
              onChange={(e) => {
                setStatus(e.target.value);
                setPage(1);
              }}
            >
              <option value="">All statuses</option>
              {["draft", "submitted", "approved", "rejected", "cancelled"].map(
                (value) => (
                  <option key={value} value={value}>
                    {statusLabel(value)}
                  </option>
                ),
              )}
            </select>
          </label>
        </div>
        {list.error && <ErrorNotice error={list.error} />}
        {list.isPending && <Loading />}
        <div className="table-scroll">
          <table>
            <caption className="sr-only">Company purchase requisitions</caption>
            <thead>
              <tr>
                <th scope="col">Document</th>
                <th scope="col">Status</th>
                <th scope="col">Requester</th>
                <th scope="col">Needed by</th>
              </tr>
            </thead>
            <tbody>
              {list.data?.results.map((row) => (
                <tr key={row.id}>
                  <td>
                    <Link to={row.id}>
                      {row.number || "Draft"} · {row.title}
                    </Link>
                  </td>
                  <td>
                    <span className="pill">{statusLabel(row.status)}</span>
                  </td>
                  <td>{row.created_by}</td>
                  <td>{row.needed_by || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {list.data?.count === 0 && (
          <p>No requisitions found. Create a draft to get started.</p>
        )}
        <div className="pagination">
          <button
            className="secondary"
            disabled={!list.data?.previous}
            onClick={() => setPage(page - 1)}
          >
            Previous page
          </button>
          <span>
            Page {page} · {list.data?.count ?? 0} documents
          </span>
          <button
            className="secondary"
            disabled={!list.data?.next}
            onClick={() => setPage(page + 1)}
          >
            Next page
          </button>
        </div>
      </section>
    </>
  );
}
