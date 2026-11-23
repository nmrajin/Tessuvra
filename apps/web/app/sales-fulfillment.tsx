import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router";
import { CompanyLookup, type Choice } from "./company-lookup";
import { ErrorNotice, Loading, useCompany } from "./components";
import { invalidateStockAccounting } from "./lib/accounting";
import { companyPath, request } from "./lib/api";
import type { components } from "./lib/generated/sales";

type S = components["schemas"];

export function SalesFulfillment({ order }: { order: S["SalesOrderRead"] }) {
  const c = useCompany();
  const cache = useQueryClient();
  const scope = [c.tenant.id, c.company.id, order.id];
  const key = ["sales-fulfillment", ...scope];
  const path = companyPath(
    c.tenant.id,
    c.company.id,
    `sales-orders/${order.id}/fulfillments/`,
  );
  const [page, setPage] = useState(1);
  const [creating, setCreating] = useState(false);
  const [reversing, setReversing] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [notice, setNotice] = useState("");
  const history = useQuery({
    queryKey: [...key, page],
    queryFn: ({ signal }) =>
      request<S["SalesFulfillmentPage"]>(`${path}?page=${page}`, { signal }),
  });
  const refreshed = async (row: S["FulfillmentRead"]) => {
    setPage(1);
    setNotice(`${row.number} · ${row.status}`);
    await Promise.all([
      cache.invalidateQueries({ queryKey: key }),
      cache.invalidateQueries({ queryKey: ["sales-order", ...scope] }),
      cache.invalidateQueries({ queryKey: ["sales-reservations", ...scope] }),
      cache.invalidateQueries({ queryKey: ["activity", ...scope.slice(0, 2)] }),
      ...(row.stock_document_id
        ? [
            cache.invalidateQueries({ queryKey: ["stock"] }),
            cache.invalidateQueries({ queryKey: ["stock-document"] }),
            cache.invalidateQueries({ queryKey: ["stock-documents"] }),
            invalidateStockAccounting(cache),
          ]
        : []),
    ]);
  };
  const reverse = useMutation({
    mutationFn: (id: string) =>
      request<S["FulfillmentRead"]>(`${path}${id}/reverse/`, {
        method: "POST",
        body: JSON.stringify({ reason }),
      }),
    onSuccess: async (row) => {
      setReversing(null);
      setReason("");
      await refreshed(row);
    },
  });
  const modules = c.configuration.payload.modules;
  const canIssueStock =
    c.permissions.read_inventory &&
    c.permissions.issue_stock &&
    c.permissions.read_catalog &&
    modules.includes("inventory");
  const available = order.lines.filter(
    (line) =>
      Number(line.remaining_quantity) > 0 &&
      (line.snapshot.kind !== "stock" || canIssueStock),
  );
  const canPost =
    order.status === "confirmed" &&
    c.permissions.fulfill_sales_orders &&
    modules.includes("sales") &&
    available.length > 0;
  const canReverse = (row: S["FulfillmentRead"]) =>
    row.status === "posted" &&
    c.permissions.reverse_sales_fulfillment &&
    (!row.stock_document_id ||
      (c.permissions.reverse_stock && c.permissions.read_inventory));

  return (
    <section className="panel document-details" aria-label="Order fulfillment">
      <h2>Fulfillment</h2>
      {notice && <p role="status">{notice}</p>}
      {canPost &&
        (creating ? (
          <DeliveryForm
            order={order}
            lines={available}
            path={path}
            onCancel={() => setCreating(false)}
            onSaved={async (row) => {
              setCreating(false);
              await refreshed(row);
            }}
          />
        ) : (
          <button className="primary" onClick={() => setCreating(true)}>
            Record fulfillment
          </button>
        ))}
      {history.error && <ErrorNotice error={history.error} />}
      {history.isPending && <Loading />}
      {history.data?.count === 0 && <p>No fulfillment recorded.</p>}
      {history.data?.results.map((row) => (
        <details key={row.id} className="panel">
          <summary>
            {row.number} · {row.status === "posted" ? "Posted" : "Reversed"}
            {row.warehouse_code && ` · ${row.warehouse_code}`}
          </summary>
          <p>Posted by {row.created_by}</p>
          {row.note && <p className="preserve-text">{row.note}</p>}
          {row.stock_document_id && c.permissions.read_inventory && (
            <Link
              to={`../stock-documents/${row.stock_document_id}`}
              relative="path"
            >
              Stock issue {row.stock_document_number}
            </Link>
          )}
          {row.status === "posted" &&
            c.permissions.read_finance &&
            c.permissions.read_receivables && (
              <p>
                <Link
                  to={`../receivables?fulfillment=${row.id}`}
                  relative="path"
                >
                  Customer invoice
                </Link>
              </p>
            )}
          <ul>
            {row.lines.map((line) => (
              <li key={line.order_line_id}>
                {line.snapshot.item_code} · {line.quantity}{" "}
                {line.snapshot.unit_code}
                {Number(line.reserved_quantity) > 0 &&
                  ` · ${line.reserved_quantity} from reservation`}
              </li>
            ))}
          </ul>
          {row.reversed_at && (
            <p className="preserve-text">
              Reversed by {row.reversed_by} · {row.reversal_reason}
            </p>
          )}
          {canReverse(row) &&
            (reversing === row.id ? (
              <form
                className="settings-form"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (!reverse.isPending) reverse.mutate(row.id);
                }}
              >
                <label>
                  Fulfillment reversal reason
                  <textarea
                    required
                    maxLength={1000}
                    value={reason}
                    onChange={(event) => setReason(event.target.value)}
                  />
                </label>
                {reverse.error && <ErrorNotice error={reverse.error} />}
                <div className="form-actions">
                  <button className="primary" disabled={reverse.isPending}>
                    Confirm fulfillment reversal
                  </button>
                  <button
                    type="button"
                    className="secondary"
                    disabled={reverse.isPending}
                    onClick={() => setReversing(null)}
                  >
                    Keep fulfillment
                  </button>
                </div>
              </form>
            ) : (
              <button
                className="secondary"
                disabled={reverse.isPending}
                onClick={() => {
                  reverse.reset();
                  setReason("");
                  setReversing(row.id);
                }}
              >
                Reverse fulfillment
              </button>
            ))}
        </details>
      ))}
      {history.data && (page > 1 || history.data.next) && (
        <div className="pagination">
          <button
            className="secondary"
            disabled={!history.data.previous}
            onClick={() => setPage(page - 1)}
          >
            Previous fulfillment
          </button>
          <span>Page {page}</span>
          <button
            className="secondary"
            disabled={!history.data.next}
            onClick={() => setPage(page + 1)}
          >
            Next fulfillment
          </button>
        </div>
      )}
    </section>
  );
}

function DeliveryForm({
  order,
  lines,
  path,
  onSaved,
  onCancel,
}: {
  order: S["SalesOrderRead"];
  lines: S["SalesLineRead"][];
  path: string;
  onSaved: (row: S["FulfillmentRead"]) => Promise<void>;
  onCancel: () => void;
}) {
  const [version] = useState(order.version);
  const [token] = useState(() => crypto.randomUUID());
  const [quantities, setQuantities] = useState<Record<string, string>>({});
  const [warehouse, setWarehouse] = useState<Choice>();
  const [note, setNote] = useState("");
  const selected = lines.filter((line) => quantities[line.id]?.trim());
  const needsWarehouse = selected.some(
    (line) => line.snapshot.kind === "stock",
  );
  const save = useMutation({
    mutationFn: () => {
      const input: S["FulfillmentInputRequest"] = {
        version,
        client_token: token,
        warehouse_id: needsWarehouse ? warehouse?.id : null,
        note,
        lines: selected.map((line) => ({
          order_line_id: line.id,
          quantity: quantities[line.id].trim(),
        })),
      };
      return request<S["FulfillmentRead"]>(path, {
        method: "POST",
        body: JSON.stringify(input),
      });
    },
    onSuccess: onSaved,
  });
  const ready = selected.length > 0 && (!needsWarehouse || warehouse);
  return (
    <form
      className="settings-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (ready && !save.isPending) save.mutate();
      }}
    >
      <p>Enter a quantity for each line delivered in this fulfillment.</p>
      {lines.map((line) => (
        <label key={line.id}>
          Quantity delivered for {line.snapshot.item_code}
          <input
            inputMode="decimal"
            maxLength={19}
            value={quantities[line.id] ?? ""}
            onChange={(event) =>
              setQuantities({ ...quantities, [line.id]: event.target.value })
            }
          />
        </label>
      ))}
      {needsWarehouse && (
        <>
          <CompanyLookup
            endpoint="warehouses/?active=true"
            label="Dispatch warehouses"
            onSelect={setWarehouse}
          />
          <p role="status">
            {warehouse
              ? `Selected warehouse · ${warehouse.code}`
              : "Choose a dispatch warehouse."}
          </p>
        </>
      )}
      <label>
        Fulfillment note
        <textarea
          maxLength={1000}
          value={note}
          onChange={(event) => setNote(event.target.value)}
        />
      </label>
      {save.error && <ErrorNotice error={save.error} />}
      <div className="form-actions">
        <button className="primary" disabled={!ready || save.isPending}>
          Post fulfillment
        </button>
        <button
          type="button"
          className="secondary"
          disabled={save.isPending}
          onClick={onCancel}
        >
          Discard fulfillment
        </button>
      </div>
    </form>
  );
}
