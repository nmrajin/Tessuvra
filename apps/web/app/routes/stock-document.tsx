import { invalidateStockAccounting } from "../lib/accounting";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useParams } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import type { PurchaseSchemas } from "../lib/purchasing";
import { stockKindLabel } from "./stock-documents";
export default function StockDocument() {
  const company = useCompany(),
    { documentId } = useParams(),
    client = useQueryClient(),
    [version, setVersion] = useState<number | null>(null),
    [reason, setReason] = useState("");
  const path = companyPath(
      company.tenant.id,
      company.company.id,
      `stock-documents/${documentId}/`,
    ),
    key = ["stock-document", company.tenant.id, company.company.id, documentId];
  const data = useQuery({
    queryKey: key,
    enabled: company.permissions.read_inventory,
    queryFn: ({ signal }) =>
      request<PurchaseSchemas["StockDocumentRead"]>(path, { signal }),
  });
  const action = useMutation({
    mutationFn: () =>
      request(path + "reverse/", {
        method: "POST",
        body: JSON.stringify({ version, note: reason }),
      }),
    onSuccess: async () => {
      await Promise.all([
        invalidateStockAccounting(client),
        client.invalidateQueries({ queryKey: key }),
        client.invalidateQueries({ queryKey: ["stock"] }),
        client.invalidateQueries({ queryKey: ["stock-documents"] }),
        client.invalidateQueries({ queryKey: ["purchase-receipts"] }),
        client.invalidateQueries({ queryKey: ["return-source"] }),
      ]);
      setVersion(null);
      setReason("");
    },
  });
  if (!company.permissions.read_inventory)
    return (
      <section className="panel">
        <h1>Inventory read access required</h1>
      </section>
    );
  if (data.error) return <ErrorNotice error={data.error} />;
  if (!data.data) return <Loading />;
  const row = data.data;
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to=".." relative="path">
            Stock documents
          </Link>
          <h1>{row.number}</h1>
          <p>
            {stockKindLabel(row.kind)} ·{" "}
            {row.reversed_at ? "Reversed" : "Posted"} · v{row.version}
          </p>
        </div>
        <button className="secondary" onClick={() => data.refetch()}>
          Refresh stock document
        </button>
      </section>
      <section className="panel document-details">
        <h2>Posting details</h2>
        <p>Recorded by {row.created_by}</p>
        <p className="preserve-text">Reason: {row.reason}</p>
        <p>Reference: {row.reference || "—"}</p>
        {row.receipt_id && (
          <p>
            Original receipt:{" "}
            <Link to={`..?receipt=${row.receipt_id}`} relative="path">
              {row.receipt_number}
            </Link>
          </p>
        )}
        <div className="table-scroll">
          <table>
            <caption>Warehouse quantity entries</caption>
            <thead>
              <tr>
                {[
                  "Warehouse",
                  "Item",
                  "Direction",
                  "Quantity",
                  ...(row.kind === "opening" || row.kind === "count"
                    ? ["On hand before", "Counted"]
                    : []),
                  "Unit",
                ].map((x) => (
                  <th key={x} scope="col">
                    {x}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {row.entries.map((entry) => (
                <tr key={entry.id}>
                  <td>{entry.warehouse_code}</td>
                  <td>
                    {entry.snapshot.item_code} · {entry.snapshot.item_name}
                  </td>
                  <td>{entry.direction === "out" ? "Out" : "In"}</td>
                  <td>{entry.quantity}</td>
                  {(row.kind === "opening" || row.kind === "count") && (
                    <>
                      <td>{entry.on_hand_before}</td>
                      <td>{entry.counted_quantity}</td>
                    </>
                  )}
                  <td>{entry.snapshot.unit_code}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {row.reversed_at && (
          <p className="preserve-text">
            Reversed by {row.reversed_by}: {row.reversal_reason}
          </p>
        )}
        {!row.reversed_at && row.kind === "customer_return" && (
          <p>Correct this return through its customer credit note.</p>
        )}
        {!row.reversed_at &&
          row.kind !== "customer_return" &&
          company.permissions.reverse_stock &&
          (row.kind !== "supplier_return" ||
            company.permissions.read_requisitions) &&
          version === null && (
            <button
              className="secondary"
              onClick={() => {
                setVersion(row.version);
                action.reset();
              }}
            >
              Reverse stock document
            </button>
          )}
      </section>
      {version !== null && (
        <form
          className="panel settings-form"
          onSubmit={(e) => {
            e.preventDefault();
            action.mutate();
          }}
        >
          <h2>Reverse {row.number}</h2>
          <p>
            The original entries stay visible. Restoration requires available
            stock and active receiving warehouses.
          </p>
          {version !== row.version && (
            <p role="alert">
              This document changed. Cancel this form and refresh before
              continuing.
            </p>
          )}
          <label>
            Stock reversal reason
            <textarea
              aria-label="Stock reversal reason"
              required
              maxLength={1000}
              value={reason}
              onChange={(e) => setReason(e.target.value)}
            />
          </label>
          {action.error && <ErrorNotice error={action.error} />}
          <div className="form-actions">
            <button
              className="primary"
              disabled={action.isPending || version !== row.version}
            >
              Confirm stock reversal
            </button>
            <button
              className="secondary"
              type="button"
              disabled={action.isPending}
              onClick={() => {
                setVersion(null);
                setReason("");
              }}
            >
              Cancel reversal
            </button>
          </div>
        </form>
      )}
    </>
  );
}
