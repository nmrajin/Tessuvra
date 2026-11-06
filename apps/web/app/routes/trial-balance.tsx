import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import { moneyText, type FinanceSchemas as S } from "../lib/accounting";
export default function TrialBalance() {
  const c = useCompany(),
    [draft, setDraft] = useState<string | null>(null),
    [applied, setApplied] = useState(""),
    [page, setPage] = useState(1);
  const setup = useQuery({
    queryKey: ["finance-setup", c.tenant.id, c.company.id],
    enabled: c.permissions.read_finance,
    queryFn: ({ signal }) =>
      request<S["SetupEnvelope"]>(
        companyPath(c.tenant.id, c.company.id, "ledger/"),
        { signal },
      ),
  });
  const date = applied || setup.data?.company_date || "";
  const data = useQuery({
    queryKey: ["finance-trial", c.tenant.id, c.company.id, date, page],
    enabled: c.permissions.read_finance && !!setup.data?.ledger && !!date,
    queryFn: ({ signal }) =>
      request<S["TrialRead"]>(
        companyPath(
          c.tenant.id,
          c.company.id,
          `trial-balance/?as_of=${date}&page=${page}`,
        ),
        { signal },
      ),
  });
  if (!c.permissions.read_finance)
    return (
      <section className="panel">
        <h1>Finance read access required</h1>
      </section>
    );
  if (setup.error) return <ErrorNotice error={setup.error} />;
  if (!setup.data) return <Loading />;
  if (!setup.data.ledger)
    return (
      <section className="panel">
        <h1>Ledger setup required</h1>
        <Link to="../accounting" relative="path">
          Configure general ledger
        </Link>
      </section>
    );
  const row = data.data;
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to="../accounting" relative="path">
            General ledger
          </Link>
          <h1>Trial balance</h1>
          <p>
            Posted journals through the chosen date, including archived accounts
            and reversal entries.
          </p>
        </div>
      </section>
      <form
        className="panel settings-form"
        onSubmit={(e) => {
          e.preventDefault();
          setApplied(draft ?? date);
          setPage(1);
        }}
      >
        <label>
          Trial balance as of
          <input
            type="date"
            required
            value={draft ?? date}
            onChange={(e) => setDraft(e.target.value)}
          />
        </label>
        <button className="primary">Run trial balance</button>
      </form>
      {data.error && <ErrorNotice error={data.error} />}{" "}
      {data.isPending && <Loading />}
      {row && (
        <section className="panel document-details">
          <h2>
            As of {row.as_of} · {row.currency}
          </h2>
          <p>
            All-account debit balances:{" "}
            <strong>
              {moneyText(row.total_balance_debits, row.decimal_places)}
            </strong>{" "}
            · Credit balances:{" "}
            <strong>
              {moneyText(row.total_balance_credits, row.decimal_places)}
            </strong>
          </p>
          <p role="status">
            {row.total_balance_debits === row.total_balance_credits
              ? "Trial balance is balanced"
              : "Trial balance difference detected"}
          </p>
          <p className="muted small">
            Gross posted debits:{" "}
            {moneyText(row.total_debits, row.decimal_places)} · Credits:{" "}
            {moneyText(row.total_credits, row.decimal_places)}. Totals cover all
            pages.
          </p>
          <div className="table-scroll">
            <table>
              <caption>Account balances</caption>
              <thead>
                <tr>
                  {[
                    "Account",
                    "Classification",
                    "Posted debits",
                    "Posted credits",
                    "Debit balance",
                    "Credit balance",
                  ].map((x) => (
                    <th key={x} scope="col">
                      {x}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {row.results.map((account) => (
                  <tr key={account.id}>
                    <td>
                      {account.code} · {account.name}
                      {account.is_active ? "" : " · Archived"}
                    </td>
                    <td>{account.kind}</td>
                    <td>
                      {moneyText(account.debit_total, row.decimal_places)}
                    </td>
                    <td>
                      {moneyText(account.credit_total, row.decimal_places)}
                    </td>
                    <td>
                      {moneyText(account.balance_debit, row.decimal_places)}
                    </td>
                    <td>
                      {moneyText(account.balance_credit, row.decimal_places)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="pagination">
            <button
              className="secondary"
              disabled={!row.previous}
              onClick={() => setPage(page - 1)}
            >
              Previous accounts
            </button>
            <span>
              Page {page} · {row.count} accounts
            </span>
            <button
              className="secondary"
              disabled={!row.next}
              onClick={() => setPage(page + 1)}
            >
              Next accounts
            </button>
          </div>
        </section>
      )}
    </>
  );
}
