import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useParams } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import { statusLabel, type Requisition } from "../lib/purchasing";
import { RequisitionEditor } from "../requisition-editor";

export default function RequisitionPage() {
  const company = useCompany();
  const { requisitionId } = useParams();
  const client = useQueryClient();
  const [editing, setEditing] = useState<Requisition | null>(null),
    [note, setNote] = useState("");
  const key = [
    "requisition",
    company.tenant.id,
    company.company.id,
    requisitionId,
  ];
  const path = companyPath(
    company.tenant.id,
    company.company.id,
    `requisitions/${requisitionId}/`,
  );
  const detail = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => request<Requisition>(path, { signal }),
    enabled: company.permissions.read_requisitions,
  });
  const refresh = async () => {
    await client.invalidateQueries({ queryKey: key });
    await client.invalidateQueries({ queryKey: ["requisitions"] });
    await client.invalidateQueries({ queryKey: ["activity"] });
  };
  const command = useMutation({
    mutationFn: (action: "submit" | "approve" | "reject" | "cancel") =>
      request<Requisition>(
        path +
          (action === "approve" || action === "reject" ? "decide" : action) +
          "/",
        {
          method: "POST",
          body: JSON.stringify({
            version: detail.data!.version,
            ...(action !== "submit" ? { note } : {}),
            ...(action === "approve" || action === "reject"
              ? { approved: action === "approve" }
              : {}),
          }),
        },
      ),
    onSuccess: async () => {
      setNote("");
      await refresh();
    },
  });
  if (!company.permissions.read_requisitions)
    return (
      <section className="panel">
        <h1>Requisition access required</h1>
      </section>
    );
  if (detail.error) return <ErrorNotice error={detail.error} />;
  if (!detail.data) return <Loading />;
  const row = detail.data;
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to=".." relative="path">
            Purchase requisitions
          </Link>
          <h1>{row.number || "Draft requisition"}</h1>
          <p>{row.title}</p>
        </div>
        <span className="pill">
          {statusLabel(row.status)} · v{row.version}
        </span>
      </section>
      <div className="master-heading-actions">
        <button className="secondary" onClick={() => detail.refetch()}>
          Refresh document
        </button>
        {row.can_edit && company.permissions.read_catalog && (
          <button
            className="secondary"
            onClick={() => setEditing(editing ? null : row)}
          >
            Edit draft
          </button>
        )}
      </div>
      {editing && row.version !== editing.version && (
        <div className="panel" role="alert">
          <p>
            This document changed. Your unsaved draft edits are retained below.
          </p>
          {row.can_edit ? (
            <button className="secondary" onClick={() => setEditing(row)}>
              Discard edits and load current draft
            </button>
          ) : (
            <p>
              The document can no longer be edited. Close the editor when you
              have finished reviewing your unsaved text.
            </p>
          )}
        </div>
      )}
      {editing && (
        <RequisitionEditor
          key={`${editing.id}:${editing.version}`}
          record={editing}
          canSave={row.can_edit}
          onClose={() => setEditing(null)}
          onSaved={async () => {
            await refresh();
            setEditing(null);
          }}
        />
      )}
      {row.purchase_order_id && (
        <Link
          className="secondary"
          to={`/tenants/${company.tenant.id}/companies/${company.company.id}/purchase-orders/${row.purchase_order_id}`}
        >
          View purchase order
        </Link>
      )}
      {!row.purchase_order_id &&
        row.status === "approved" &&
        company.permissions.issue_orders &&
        company.permissions.read_partners &&
        company.configuration.payload.modules.includes("purchasing") && (
          <Link
            className="primary"
            to={`/tenants/${company.tenant.id}/companies/${company.company.id}/purchase-orders/new?requisition=${row.id}`}
          >
            Create purchase order
          </Link>
        )}
      <section className="panel document-details">
        <h2>Request details</h2>
        <dl>
          <dt>Requested by</dt>
          <dd>{row.created_by}</dd>
          <dt>Needed by</dt>
          <dd>{row.needed_by || "Not specified"}</dd>
          <dt>Purpose</dt>
          <dd className="preserve-text">{row.purpose || "Not specified"}</dd>
          <dt>Submitted by</dt>
          <dd>{row.submitted_by || "Not submitted"}</dd>
        </dl>
        <div className="table-scroll">
          <table>
            <caption>Requested items</caption>
            <thead>
              <tr>
                <th scope="col">Item</th>
                <th scope="col">Quantity</th>
                <th scope="col">Unit</th>
                <th scope="col">Note</th>
              </tr>
            </thead>
            <tbody>
              {row.lines.map((line) => (
                <tr key={line.id}>
                  <td>
                    {line.item_code} · {line.item_name}
                  </td>
                  <td>{line.quantity}</td>
                  <td>{line.unit_code}</td>
                  <td>{line.note || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {row.supplier_id && (
          <p>
            Supplier:{" "}
            {Object.values(
              row.supplier_snapshot as Record<string, string>,
            ).join(" · ") || "Selected on draft"}
          </p>
        )}
        {row.work_reference_id && (
          <p>
            Work reference:{" "}
            {Object.values(row.work_snapshot as Record<string, string>).join(
              " · ",
            ) || "Selected on draft"}
          </p>
        )}
        {row.status !== "draft" && (
          <p className="muted small">
            Submitted item details and approval rules are saved with this
            document.
          </p>
        )}
      </section>
      {!editing && (row.can_submit || row.can_cancel || row.can_decide) && (
        <section className="panel settings-form">
          <h2>Document actions</h2>
          {(row.can_cancel || row.can_decide) && (
            <label>
              Decision or cancellation reason
              <textarea
                aria-label="Decision or cancellation reason"
                maxLength={1000}
                value={note}
                onChange={(e) => setNote(e.target.value)}
              />
              <span className="muted small">
                Required for rejection or cancellation. Optional when approving.
              </span>
            </label>
          )}
          {command.error && <ErrorNotice error={command.error} />}
          <div className="form-actions">
            {row.can_submit && (
              <button
                className="primary"
                disabled={command.isPending}
                onClick={() => command.mutate("submit")}
              >
                Submit for approval
              </button>
            )}
            {row.can_decide && (
              <>
                <button
                  className="primary"
                  disabled={command.isPending}
                  onClick={() => command.mutate("approve")}
                >
                  Approve requisition
                </button>
                <button
                  className="secondary"
                  disabled={command.isPending || !note.trim()}
                  onClick={() => command.mutate("reject")}
                >
                  Reject requisition
                </button>
              </>
            )}
            {row.can_cancel && (
              <button
                className="secondary"
                disabled={command.isPending || !note.trim()}
                onClick={() => command.mutate("cancel")}
              >
                Cancel requisition
              </button>
            )}
          </div>
        </section>
      )}
      {row.cancellation_reason && (
        <p className="panel preserve-text">
          Cancellation reason: {row.cancellation_reason}
        </p>
      )}
      <section className="panel">
        <h2>Approval history</h2>
        {row.decisions.length === 0 && <p>No decisions recorded.</p>}
        {row.decisions.map((decision) => (
          <article key={decision.id} className="decision">
            <strong>
              {decision.actor} · {decision.approved ? "Approved" : "Rejected"}
            </strong>
            <p className="preserve-text">{decision.note || "No note"}</p>
            <time dateTime={decision.created_at}>
              {new Date(decision.created_at).toLocaleString()}
            </time>
          </article>
        ))}
      </section>
    </>
  );
}
