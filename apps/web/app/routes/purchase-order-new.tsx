import { useState, type FormEvent } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useSearchParams } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { CompanyLookup } from "../company-lookup";
import { companyPath, request } from "../lib/api";
import type { Requisition, PurchaseSchemas } from "../lib/purchasing";
export default function NewOrder() {
  const company = useCompany(),
    [params, setParams] = useSearchParams();
  const id = params.get("requisition");
  const req = useQuery({
    queryKey: ["order-source", company.tenant.id, company.company.id, id],
    enabled:
      !!id &&
      company.permissions.issue_orders &&
      company.permissions.read_requisitions,
    queryFn: ({ signal }) =>
      request<Requisition>(
        companyPath(
          company.tenant.id,
          company.company.id,
          `requisitions/${id}/`,
        ),
        { signal },
      ),
  });
  if (
    !company.permissions.issue_orders ||
    !company.permissions.read_partners ||
    !company.permissions.read_requisitions
  )
    return (
      <section className="panel">
        <h1>Order issuing access required</h1>
        <p>
          Purchase read, supplier read and order issuing permissions are
          required.
        </p>
      </section>
    );
  if (!company.configuration.payload.modules.includes("purchasing"))
    return (
      <section className="panel">
        <h1>Purchasing is disabled</h1>
      </section>
    );
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to=".." relative="path">
            Purchase orders
          </Link>
          <h1>New purchase order</h1>
          <p className="muted">
            One order fulfils one approved request. Issued quantities and prices
            are fixed.
          </p>
        </div>
      </section>
      {!id ? (
        <CompanyLookup
          endpoint="requisitions/?orderable=true"
          label="Approved requisitions"
          onSelect={(row) => setParams({ requisition: row.id })}
        />
      ) : req.error ? (
        <ErrorNotice error={req.error} />
      ) : !req.data ? (
        <Loading />
      ) : req.data.status !== "approved" ? (
        <p className="panel">The request must be approved first.</p>
      ) : (
        <OrderForm key={req.data.id} requisition={req.data} />
      )}
    </>
  );
}
function OrderForm({ requisition }: { requisition: Requisition }) {
  const company = useCompany(),
    navigate = useNavigate(),
    client = useQueryClient();
  const [supplier, setSupplier] = useState(requisition.supplier_id || ""),
    [supplierName, setSupplierName] = useState(""),
    [lookup, setLookup] = useState(!supplier),
    [note, setNote] = useState("");
  const [prices, setPrices] = useState(() =>
    Object.fromEntries(requisition.lines.map((line) => [line.id, ""])),
  );
  const save = useMutation({
    mutationFn: () => {
      const body: PurchaseSchemas["OrderInputRequest"] = {
        requisition_id: requisition.id,
        version: requisition.version,
        supplier_id: supplier,
        prices: requisition.lines.map((line) => ({
          line_id: line.id,
          unit_price: prices[line.id],
        })),
        note,
      };
      return request<PurchaseSchemas["OrderRead"]>(
        companyPath(company.tenant.id, company.company.id, "purchase-orders/"),
        { method: "POST", body: JSON.stringify(body) },
      );
    },
    onSuccess: async (row) => {
      await client.invalidateQueries({ queryKey: ["purchase-orders"] });
      await client.invalidateQueries({ queryKey: ["lookup"] });
      await client.invalidateQueries({ queryKey: ["requisition"] });
      await client.invalidateQueries({ queryKey: ["order-source"] });
      navigate(`../${row.id}`, { relative: "path" });
    },
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    save.mutate();
  }
  return (
    <form className="panel settings-form" onSubmit={submit}>
      <h2>
        {requisition.number} · {requisition.title}
      </h2>
      <p>
        Currency: {company.company.currency}. Amounts exclude tax, freight and
        exchange adjustments; this order does not post accounting entries.
      </p>
      <p>
        Supplier:{" "}
        {supplierName ||
          (supplier ? "Request supplier selected" : "Choose a supplier")}
      </p>
      <button
        type="button"
        className="secondary"
        onClick={() => setLookup(!lookup)}
      >
        Choose order supplier
      </button>
      {lookup && (
        <CompanyLookup
          label="Order suppliers"
          endpoint="partners/?active=true&role=supplier"
          onSelect={(row) => {
            setSupplier(row.id);
            setSupplierName(`${row.code} · ${row.name}`);
            setLookup(false);
          }}
        />
      )}
      {requisition.lines.map((line, index) => (
        <fieldset className="requisition-line" key={line.id}>
          <legend>
            {line.item_code} · {line.item_name}
          </legend>
          <p>
            Quantity: {line.quantity} {line.unit_code}
          </p>
          <label>
            Unit price {index + 1}
            <input
              type="number"
              min="0"
              step="0.0001"
              required
              value={prices[line.id]}
              onChange={(e) =>
                setPrices({ ...prices, [line.id]: e.target.value })
              }
            />
          </label>
        </fieldset>
      ))}
      <label>
        Order note
        <textarea
          aria-label="Order note"
          maxLength={1000}
          value={note}
          onChange={(e) => setNote(e.target.value)}
        />
      </label>
      {save.error && <ErrorNotice error={save.error} />}
      <div className="form-actions">
        <button className="primary" disabled={save.isPending || !supplier}>
          {save.isPending ? "Issuing…" : "Issue purchase order"}
        </button>
        <Link className="secondary" to=".." relative="path">
          Cancel
        </Link>
      </div>
    </form>
  );
}
