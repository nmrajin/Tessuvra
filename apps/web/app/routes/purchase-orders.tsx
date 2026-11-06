import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import type { PurchaseSchemas } from "../lib/purchasing";
export default function Orders() {
  const company = useCompany(),
    [search, setSearch] = useState(""),
    [page, setPage] = useState(1);
  const rows = useQuery({
    queryKey: [
      "purchase-orders",
      company.tenant.id,
      company.company.id,
      search,
      page,
    ],
    enabled: company.permissions.read_requisitions,
    queryFn: ({ signal }) =>
      request<PurchaseSchemas["PurchaseOrderPage"]>(
        companyPath(
          company.tenant.id,
          company.company.id,
          `purchase-orders/?search=${encodeURIComponent(search)}&page=${page}`,
        ),
        { signal },
      ),
  });
  if (!company.permissions.read_requisitions)
    return (
      <section className="panel">
        <h1>Purchasing access required</h1>
      </section>
    );
  return (
    <>
      <section className="page-heading">
        <div>
          <span className="eyebrow">PROCUREMENT</span>
          <h1>Purchase orders</h1>
          <p className="muted">
            Issue orders from approved requests and track partial deliveries.
          </p>
        </div>
        {company.permissions.issue_orders &&
          company.permissions.read_partners &&
          company.configuration.payload.modules.includes("purchasing") && (
            <Link className="primary" to="new">
              New purchase order
            </Link>
          )}
      </section>
      <section className="panel">
        <label>
          Search purchase orders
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
        {rows.error && <ErrorNotice error={rows.error} />}{" "}
        {rows.isPending && <Loading />}
        <div className="table-scroll">
          <table>
            <caption className="sr-only">Purchase orders</caption>
            <thead>
              <tr>
                <th scope="col">Order</th>
                <th scope="col">Request</th>
                <th scope="col">Net amount</th>
                <th scope="col">Status</th>
              </tr>
            </thead>
            <tbody>
              {rows.data?.results.map((row) => (
                <tr key={row.id}>
                  <td>
                    <Link to={row.id}>{row.number}</Link>
                  </td>
                  <td>
                    {row.requisition_number} · {row.title}
                  </td>
                  <td>
                    {row.total} {row.currency}
                  </td>
                  <td>{row.status}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {rows.data?.count === 0 && <p>No purchase orders yet.</p>}
        <div className="pagination">
          <button
            className="secondary"
            disabled={!rows.data?.previous}
            onClick={() => setPage(page - 1)}
          >
            Previous orders
          </button>
          <span>
            Page {page} · {rows.data?.count ?? 0} orders
          </span>
          <button
            className="secondary"
            disabled={!rows.data?.next}
            onClick={() => setPage(page + 1)}
          >
            Next orders
          </button>
        </div>
      </section>
    </>
  );
}
