import { invalidateStockAccounting } from "../lib/accounting";
import { useState, type FormEvent } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useParams } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { CompanyLookup } from "../company-lookup";
import { companyPath, request } from "../lib/api";
import type { PurchaseSchemas } from "../lib/purchasing";
type Order = PurchaseSchemas["OrderRead"];
type Receipt = PurchaseSchemas["ReceiptRead"];
export default function OrderPage() {
  const company = useCompany(),
    { orderId } = useParams(),
    client = useQueryClient(),
    [posting, setPosting] = useState(false),
    [receiptPage, setReceiptPage] = useState(1),
    [reason, setReason] = useState("");
  const [reversing, setReversing] = useState<{
    receipt: Receipt;
    orderVersion: number;
  } | null>(null);
  const path = companyPath(
      company.tenant.id,
      company.company.id,
      `purchase-orders/${orderId}/`,
    ),
    key = ["purchase-order", company.tenant.id, company.company.id, orderId];
  const data = useQuery({
    queryKey: key,
    enabled: company.permissions.read_requisitions,
    queryFn: ({ signal }) => request<Order>(path, { signal }),
  });
  const receiptHistory = useQuery({
    queryKey: [
      "purchase-receipts",
      company.tenant.id,
      company.company.id,
      orderId,
      receiptPage,
    ],
    enabled: company.permissions.read_requisitions,
    queryFn: ({ signal }) =>
      request<PurchaseSchemas["ReceiptPage"]>(
        path + `receipts/?page=${receiptPage}`,
        { signal },
      ),
  });
  const refresh = async () => {
    await invalidateStockAccounting(client);
    await client.invalidateQueries({ queryKey: key });
    await client.invalidateQueries({ queryKey: ["purchase-receipts"] });
    await client.invalidateQueries({ queryKey: ["stock"] });
    await client.invalidateQueries({ queryKey: ["purchase-orders"] });
  };
  const action = useMutation({
    mutationFn: () =>
      reversing
        ? request(
            companyPath(
              company.tenant.id,
              company.company.id,
              `purchase-receipts/${reversing.receipt.id}/reverse/`,
            ),
            {
              method: "POST",
              body: JSON.stringify({
                version: reversing.receipt.version,
                order_version: reversing.orderVersion,
                note: reason,
              }),
            },
          )
        : request(path + "cancel/", {
            method: "POST",
            body: JSON.stringify({ version: data.data!.version, note: reason }),
          }),
    onSuccess: async () => {
      await refresh();
      setReversing(null);
      setReason("");
    },
  });
  if (!company.permissions.read_requisitions)
    return (
      <section className="panel">
        <h1>Purchasing access required</h1>
      </section>
    );
  if (data.error) return <ErrorNotice error={data.error} />;
  if (!data.data) return <Loading />;
  const row = data.data;
  const activeReceipts = row.active_receipt_count > 0,
    hasOutstanding = row.lines.some(
      (line) => Number(line.outstanding_quantity) > 0,
    );
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to=".." relative="path">
            Purchase orders
          </Link>
          <h1>{row.number}</h1>
          <p>
            {row.title} · {row.status} · v{row.version}
          </p>
        </div>
        <button className="secondary" onClick={() => data.refetch()}>
          Refresh purchase order
        </button>
      </section>
      <section className="panel">
        <h2>Order details</h2>
        <p>
          Approved request:{" "}
          <Link to={`../../requisitions/${row.requisition_id}`} relative="path">
            {row.requisition_number}
          </Link>
        </p>
        <p>
          Supplier:{" "}
          {Object.values(row.supplier_snapshot as Record<string, string>)
            .filter(Boolean)
            .join(" · ")}
        </p>
        <p>
          Net amount:{" "}
          <strong>
            {row.total} {row.currency}
          </strong>
        </p>
        <p className="muted small">
          Before tax and freight. This document does not post ledger entries.
        </p>
        <p className="preserve-text">{row.note}</p>
        <div className="table-scroll">
          <table>
            <caption>Order quantities and delivery progress</caption>
            <thead>
              <tr>
                <th scope="col">Item</th>
                <th scope="col">Ordered</th>
                <th scope="col">Received</th>
                <th scope="col">Outstanding</th>
                <th scope="col">Unit price</th>
                <th scope="col">Amount</th>
              </tr>
            </thead>
            <tbody>
              {row.lines.map((line) => (
                <tr key={line.id}>
                  <td>
                    {line.snapshot.item_code} · {line.snapshot.item_name}
                  </td>
                  <td>
                    {line.quantity} {line.snapshot.unit_code}
                  </td>
                  <td>{line.received_quantity}</td>
                  <td>{line.outstanding_quantity}</td>
                  <td>{line.unit_price}</td>
                  <td>{line.amount}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {row.cancellation_reason && (
          <p>Cancellation: {row.cancellation_reason}</p>
        )}
      </section>
      {row.status === "issued" &&
        hasOutstanding &&
        company.permissions.receive_orders &&
        company.configuration.payload.modules.includes("purchasing") &&
        !posting &&
        !reversing && (
          <button className="primary" onClick={() => setPosting(true)}>
            Record receipt
          </button>
        )}
      {posting && (
        <ReceiptForm
          order={row}
          onClose={() => setPosting(false)}
          onSaved={async () => {
            setReceiptPage(1);
            await refresh();
            setPosting(false);
          }}
        />
      )}
      <section className="panel document-details">
        <h2>Receipt history</h2>
        {receiptHistory.error && <ErrorNotice error={receiptHistory.error} />}
        {receiptHistory.isPending && <Loading />}
        {receiptHistory.data?.count === 0 && <p>No receipts recorded.</p>}
        {(receiptHistory.data?.results ?? []).map((receipt) => (
          <article className="decision" key={receipt.id}>
            <h3>
              {receipt.number} · {receipt.reversed_at ? "Reversed" : "Posted"}
            </h3>
            <p>
              {receipt.warehouse_code || "Service acceptance"} ·{" "}
              {receipt.created_by}
            </p>
            <p className="preserve-text">{receipt.note}</p>
            <ul>
              {receipt.lines.map((line) => (
                <li key={line.id}>
                  {line.item_code}: {line.quantity} {line.unit_code}
                </li>
              ))}
            </ul>
            {!receipt.reversed_at &&
              receipt.warehouse_id &&
              company.permissions.return_stock &&
              company.permissions.read_inventory &&
              company.configuration.payload.modules.includes("inventory") &&
              company.configuration.payload.modules.includes("purchasing") && (
                <p>
                  <Link
                    to={`../../stock-documents/new?receipt=${receipt.id}`}
                    relative="path"
                  >
                    Return {receipt.number} to supplier
                  </Link>
                </p>
              )}
            {receipt.warehouse_id && company.permissions.read_inventory && (
              <p>
                <Link
                  to={`../../stock-documents?receipt=${receipt.id}`}
                  relative="path"
                >
                  Returns for {receipt.number}
                </Link>
              </p>
            )}
            {!receipt.reversed_at &&
              company.permissions.read_finance &&
              company.permissions.read_payables && (
                <p>
                  <Link
                    to={`../../payables?receipt=${receipt.id}`}
                    relative="path"
                  >
                    Match supplier invoice to {receipt.number}
                  </Link>
                </p>
              )}
            {receipt.reversed_at ? (
              <p>
                Reversed by {receipt.reversed_by}: {receipt.reversal_reason}
              </p>
            ) : (
              company.permissions.reverse_receipts &&
              !posting && (
                <button
                  className="secondary"
                  onClick={() => {
                    setReversing({ receipt, orderVersion: row.version });
                    setReason("");
                  }}
                >
                  Reverse {receipt.number}
                </button>
              )
            )}
          </article>
        ))}
        <div className="pagination">
          <button
            className="secondary"
            disabled={!receiptHistory.data?.previous}
            onClick={() => setReceiptPage(receiptPage - 1)}
          >
            Previous receipts
          </button>
          <span>
            Page {receiptPage} · {receiptHistory.data?.count ?? 0} receipts
          </span>
          <button
            className="secondary"
            disabled={!receiptHistory.data?.next}
            onClick={() => setReceiptPage(receiptPage + 1)}
          >
            Next receipts
          </button>
        </div>
      </section>
      {!posting &&
        (reversing ||
          (row.status === "issued" &&
            !activeReceipts &&
            company.permissions.issue_orders)) && (
          <form
            className="panel settings-form"
            onSubmit={(event) => {
              event.preventDefault();
              action.mutate();
            }}
          >
            <h2>
              {reversing
                ? `Reverse ${reversing.receipt.number}`
                : "Cancel purchase order"}
            </h2>
            <label>
              Correction reason
              <textarea
                aria-label="Correction reason"
                maxLength={1000}
                required
                value={reason}
                onChange={(e) => setReason(e.target.value)}
              />
            </label>
            {action.error && <ErrorNotice error={action.error} />}
            <div className="form-actions">
              <button
                className="secondary"
                disabled={action.isPending || !reason.trim()}
              >
                {reversing
                  ? "Confirm receipt reversal"
                  : "Cancel purchase order"}
              </button>
              {reversing && (
                <button
                  type="button"
                  className="text-button"
                  onClick={() => setReversing(null)}
                >
                  Close reversal
                </button>
              )}
            </div>
          </form>
        )}
    </>
  );
}
function ReceiptForm({
  order,
  onSaved,
  onClose,
}: {
  order: Order;
  onSaved: () => Promise<void>;
  onClose: () => void;
}) {
  const company = useCompany(),
    [version] = useState(order.version),
    [token] = useState(() => crypto.randomUUID()),
    [warehouse, setWarehouse] = useState(""),
    [warehouseName, setWarehouseName] = useState(""),
    [note, setNote] = useState("");
  const [quantities, setQuantities] = useState<Record<string, string>>({});
  const lines = order.lines.filter(
      (line) => quantities[line.id] && Number(quantities[line.id]) !== 0,
    ),
    stock = lines.some((line) => line.snapshot.kind === "stock");
  const save = useMutation({
    mutationFn: () => {
      const body: PurchaseSchemas["ReceiptInputRequest"] = {
        version,
        client_token: token,
        warehouse_id: stock ? warehouse : null,
        note,
        lines: lines.map((line) => ({
          line_id: line.id,
          quantity: quantities[line.id],
        })),
      };
      return request(
        companyPath(
          company.tenant.id,
          company.company.id,
          `purchase-orders/${order.id}/receipts/`,
        ),
        { method: "POST", body: JSON.stringify(body) },
      );
    },
    onSuccess: onSaved,
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    save.mutate();
  }
  return (
    <form className="panel settings-form document-details" onSubmit={submit}>
      <h2>Receive goods or services</h2>
      <p>
        Enter only quantities accepted in this delivery. Leave other lines
        blank.
      </p>
      {order.version !== version && (
        <p role="alert">
          This order changed. Your entries are retained; close and reopen this
          form after reviewing the latest quantities.
        </p>
      )}
      {order.lines.map((line, index) => (
        <label key={line.id}>
          Received quantity {index + 1} · {line.snapshot.item_code} (
          {line.snapshot.unit_code})
          <input
            aria-label={`Received quantity ${index + 1}`}
            type="number"
            min="0"
            step="any"
            max={line.outstanding_quantity}
            value={quantities[line.id] ?? ""}
            onChange={(e) =>
              setQuantities({ ...quantities, [line.id]: e.target.value })
            }
          />
        </label>
      ))}
      {stock && (
        <>
          <p>Stock warehouse: {warehouseName || "Not selected"}</p>
          {company.permissions.read_inventory ? (
            <CompanyLookup
              endpoint="warehouses/?active=true"
              label="Receiving warehouses"
              onSelect={(row) => {
                setWarehouse(row.id);
                setWarehouseName(`${row.code} · ${row.name}`);
              }}
            />
          ) : (
            <p>Inventory read permission is required to select a warehouse.</p>
          )}
          {!company.configuration.payload.modules.includes("inventory") && (
            <p>
              Enable Receipt stock ledger in Company settings before receiving
              stock items.
            </p>
          )}
        </>
      )}
      <label>
        Receipt note
        <textarea
          aria-label="Receipt note"
          maxLength={1000}
          value={note}
          onChange={(e) => setNote(e.target.value)}
        />
      </label>
      {save.error && <ErrorNotice error={save.error} />}
      <div className="form-actions">
        <button
          className="primary"
          disabled={
            save.isPending ||
            !lines.length ||
            (stock &&
              (!warehouse ||
                !company.permissions.read_inventory ||
                !company.configuration.payload.modules.includes("inventory")))
          }
        >
          Post receipt
        </button>
        <button className="secondary" type="button" onClick={onClose}>
          Close receipt form
        </button>
      </div>
    </form>
  );
}
