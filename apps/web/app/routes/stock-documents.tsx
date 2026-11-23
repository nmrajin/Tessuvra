import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import type { PurchaseSchemas } from "../lib/purchasing";
const stockKinds = {
  transfer: "Warehouse transfer",
  issue: "Stock issue",
  supplier_return: "Supplier return",
  customer_return: "Customer return",
  opening: "Opening stock",
  count: "Stock count adjustment",
};
export const stockKindLabel = (kind: keyof typeof stockKinds) =>
  stockKinds[kind];
export default function StockDocuments() {
  const company = useCompany(),
    [params] = useSearchParams(),
    [search, setSearch] = useState(""),
    [page, setPage] = useState(1),
    [kind, setKind] = useState("");
  const receipt = params.get("receipt") || "";
  const data = useQuery({
    queryKey: [
      "stock-documents",
      company.tenant.id,
      company.company.id,
      search,
      page,
      kind,
      receipt,
    ],
    enabled: company.permissions.read_inventory,
    queryFn: ({ signal }) =>
      request<PurchaseSchemas["StockDocumentPage"]>(
        companyPath(
          company.tenant.id,
          company.company.id,
          `stock-documents/?search=${encodeURIComponent(search)}&page=${page}${kind ? `&kind=${kind}` : ""}${receipt ? `&receipt_id=${encodeURIComponent(receipt)}` : ""}`,
        ),
        { signal },
      ),
  });
  if (!company.permissions.read_inventory)
    return (
      <section className="panel">
        <h1>Inventory read access required</h1>
      </section>
    );
  const enabled = company.configuration.payload.modules.includes("inventory");
  return (
    <>
      <section className="page-heading">
        <div>
          <span className="eyebrow">STOCK CONTROL</span>
          <h1>Stock documents</h1>
          <p>
            Transfers, issues, returns, opening stock and count adjustments.
          </p>
        </div>
        {enabled &&
          company.permissions.read_catalog &&
          (company.permissions.transfer_stock ||
            company.permissions.issue_stock ||
            company.permissions.open_stock ||
            company.permissions.count_stock) && (
            <Link className="primary" to="new">
              New stock document
            </Link>
          )}
      </section>
      <p>
        <Link to="../stock" relative="path">
          View on-hand balances
        </Link>
        {company.permissions.read_requisitions && (
          <>
            {" "}
            ·{" "}
            <Link to="../purchase-orders" relative="path">
              Return goods from purchase receipt history
            </Link>
          </>
        )}
      </p>
      {receipt && (
        <p>
          Showing documents for the selected receipt.{" "}
          <Link to="." relative="path">
            Show all stock documents
          </Link>
        </p>
      )}
      <section className="panel document-details">
        <label>
          Search stock documents
          <input
            type="search"
            value={search}
            maxLength={100}
            onChange={(e) => {
              setSearch(e.target.value);
              setPage(1);
            }}
          />
        </label>
        <label>
          Document type
          <select
            aria-label="Document type"
            value={kind}
            onChange={(e) => {
              setKind(e.target.value);
              setPage(1);
            }}
          >
            <option value="">All types</option>
            {Object.entries(stockKinds).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
        {data.error && <ErrorNotice error={data.error} />}{" "}
        {data.isPending && <Loading />}
        <div className="table-scroll">
          <table>
            <caption className="sr-only">Posted stock documents</caption>
            <thead>
              <tr>
                {["Document", "Type", "Reference", "State"].map((x) => (
                  <th key={x} scope="col">
                    {x}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {data.data?.results.map((row) => (
                <tr key={row.id}>
                  <td>
                    <Link to={row.id}>{row.number}</Link>
                  </td>
                  <td>{stockKindLabel(row.kind)}</td>
                  <td>{row.reference || row.receipt_number || "—"}</td>
                  <td>{row.reversed_at ? "Reversed" : "Posted"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {data.data?.count === 0 && <p>No matching stock documents.</p>}
        <div className="pagination">
          <button
            className="secondary"
            disabled={!data.data?.previous}
            onClick={() => setPage(page - 1)}
          >
            Previous documents
          </button>
          <span>
            Page {page} · {data.data?.count ?? 0} documents
          </span>
          <button
            className="secondary"
            disabled={!data.data?.next}
            onClick={() => setPage(page + 1)}
          >
            Next documents
          </button>
        </div>
      </section>
    </>
  );
}
