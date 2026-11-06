import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import { moneyText, type FinanceSchemas as S } from "../lib/accounting";
export default function Journals() {
  const company = useCompany(),
    [search, setSearch] = useState(""),
    [status, setStatus] = useState(""),
    [page, setPage] = useState(1);
  const rows = useQuery({
    queryKey: [
      "finance-journals",
      company.tenant.id,
      company.company.id,
      search,
      status,
      page,
    ],
    enabled: company.permissions.read_finance,
    queryFn: ({ signal }) =>
      request<S["JournalPage"]>(
        companyPath(
          company.tenant.id,
          company.company.id,
          `journals/?search=${encodeURIComponent(search)}&page=${page}${status ? `&status=${status}` : ""}`,
        ),
        { signal },
      ),
  });
  if (!company.permissions.read_finance)
    return (
      <section className="panel">
        <h1>Finance read access required</h1>
      </section>
    );
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to="../accounting" relative="path">
            General ledger
          </Link>
          <h1>Journal entries</h1>
          <p>
            Prepare, independently post and correct balanced manual journals.
          </p>
        </div>
        {company.permissions.draft_journals &&
          company.configuration.payload.modules.includes("finance") && (
            <Link className="primary" to="new">
              New journal
            </Link>
          )}
      </section>
      <p>
        <Link to="../trial-balance" relative="path">
          Trial balance
        </Link>
      </p>
      <section className="panel document-details">
        <label>
          Search journals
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
          Journal state
          <select
            aria-label="Journal state"
            value={status}
            onChange={(e) => {
              setStatus(e.target.value);
              setPage(1);
            }}
          >
            <option value="">All states</option>
            {["draft", "posted", "cancelled"].map((x) => (
              <option key={x} value={x}>
                {x}
              </option>
            ))}
          </select>
        </label>
        {rows.error && <ErrorNotice error={rows.error} />}{" "}
        {rows.isPending && <Loading />}
        <div className="table-scroll">
          <table>
            <caption className="sr-only">Company journals</caption>
            <thead>
              <tr>
                {[
                  "Journal",
                  "Date",
                  "Description",
                  "Debits",
                  "Credits",
                  "State",
                ].map((x) => (
                  <th key={x} scope="col">
                    {x}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.data?.results.map((row) => (
                <tr key={row.id}>
                  <td>
                    <Link to={row.id}>{row.number || "Draft"}</Link>
                  </td>
                  <td>{row.entry_date}</td>
                  <td>{row.description}</td>
                  <td>
                    {moneyText(row.total_debit, row.decimal_places)}{" "}
                    {row.currency}
                  </td>
                  <td>{moneyText(row.total_credit, row.decimal_places)}</td>
                  <td>
                    {row.status}
                    {row.reversal_id ? " · Reversed" : ""}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {rows.data?.count === 0 && <p>No journals yet.</p>}
        <div className="pagination">
          <button
            className="secondary"
            disabled={!rows.data?.previous}
            onClick={() => setPage(page - 1)}
          >
            Previous journals
          </button>
          <span>
            Page {page} · {rows.data?.count ?? 0} journals
          </span>
          <button
            className="secondary"
            disabled={!rows.data?.next}
            onClick={() => setPage(page + 1)}
          >
            Next journals
          </button>
        </div>
      </section>
    </>
  );
}
