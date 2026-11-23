import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { moneyText, type FinanceSchemas as S } from "../lib/accounting";
import { companyPath, request } from "../lib/api";

const buckets = [
  ["current", "Current"],
  ["overdue_1_30", "1–30 overdue"],
  ["overdue_31_60", "31–60 overdue"],
  ["overdue_61_90", "61–90 overdue"],
  ["overdue_91_plus", "91+ overdue"],
  ["supplier_credits", "Supplier credits"],
  ["net", "Net balance"],
] as const;

export default function PayableAging() {
  const c = useCompany(),
    [draft, setDraft] = useState<string | null>(null),
    [selected, setSelected] = useState(""),
    [page, setPage] = useState(1);
  const allowed = c.permissions.read_finance && c.permissions.read_payables;
  const path = (suffix: string) =>
    companyPath(c.tenant.id, c.company.id, suffix);
  const ledger = useQuery({
    queryKey: ["finance-setup", c.tenant.id, c.company.id],
    enabled: allowed,
    queryFn: ({ signal }) =>
      request<S["SetupEnvelope"]>(path("ledger/"), { signal }),
  });
  const setup = useQuery({
    queryKey: ["payables", c.tenant.id, c.company.id, "setup"],
    enabled: allowed,
    queryFn: ({ signal }) =>
      request<S["PayableSetupEnvelope"]>(path("payable-setup/"), { signal }),
  });
  const asOf = selected || ledger.data?.company_date || "";
  const aging = useQuery({
    queryKey: ["payables", c.tenant.id, c.company.id, "aging", asOf, page],
    enabled: allowed && !!asOf && !!setup.data?.setup,
    queryFn: ({ signal }) =>
      request<S["SupplierAgingRead"]>(
        path(`payables/aging/?as_of=${encodeURIComponent(asOf)}&page=${page}`),
        { signal },
      ),
  });
  if (!allowed)
    return (
      <section className="panel">
        <h1>Supplier accounting read access required</h1>
      </section>
    );
  if (setup.error) return <ErrorNotice error={setup.error} />;
  if (setup.isPending) return <Loading />;
  if (!setup.data?.setup)
    return (
      <section className="panel">
        <h1>Supplier accounting setup required</h1>
        <Link to="../payables" relative="path">
          Open supplier accounting
        </Link>
      </section>
    );
  const report = aging.data;
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to="../payables" relative="path">
            Supplier accounting
          </Link>
          <h1>Supplier aging</h1>
          <p>
            Review outstanding invoices and credits as of an accounting date.
          </p>
        </div>
      </section>
      <form
        className="panel settings-form"
        onSubmit={(event) => {
          event.preventDefault();
          setSelected(draft ?? asOf);
          setPage(1);
        }}
      >
        <label>
          Aging as of
          <input
            type="date"
            required
            value={draft ?? asOf}
            onChange={(event) => setDraft(event.target.value)}
          />
        </label>
        <button className="primary" disabled={!asOf}>
          Run supplier aging
        </button>
      </form>
      {ledger.error && <ErrorNotice error={ledger.error} />}
      {aging.error && <ErrorNotice error={aging.error} />}
      {aging.isPending && !ledger.error && <Loading />}
      {report && (
        <section className="panel document-details">
          <h2>
            As of {report.as_of} · {report.currency}
          </h2>
          <p role="status">
            {report.difference === "0.0000"
              ? "Supplier balances reconcile"
              : `Reconciliation difference ${moneyText(report.difference, report.decimal_places)} ${report.currency}`}
          </p>
          <p>
            Each invoice is aged by its due date. Supplier credits are shown
            separately and reduce the net balance.
          </p>
          <div className="table-scroll">
            <table>
              <caption>Supplier balances by days overdue</caption>
              <thead>
                <tr>
                  <th scope="col">Supplier</th>
                  {buckets.map(([key, label]) => (
                    <th key={key} scope="col">
                      {label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {report.results.map((row) => (
                  <tr key={row.supplier_id}>
                    <th scope="row">
                      {row.supplier_code} · {row.supplier_name}
                    </th>
                    {buckets.map(([key]) => (
                      <td key={key}>
                        {moneyText(row[key], report.decimal_places)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
              <tfoot>
                <tr>
                  <th scope="row">All suppliers</th>
                  {buckets.map(([key]) => (
                    <td key={key}>
                      {moneyText(report.totals[key], report.decimal_places)}
                    </td>
                  ))}
                </tr>
              </tfoot>
            </table>
          </div>
          {report.count === 0 && (
            <p>No outstanding supplier balances on this date.</p>
          )}
          <div className="pagination">
            <button
              className="secondary"
              disabled={!report.previous}
              onClick={() => setPage(page - 1)}
            >
              Previous suppliers
            </button>
            <span>Page {page}</span>
            <button
              className="secondary"
              disabled={!report.next}
              onClick={() => setPage(page + 1)}
            >
              Next suppliers
            </button>
          </div>
        </section>
      )}
    </>
  );
}
