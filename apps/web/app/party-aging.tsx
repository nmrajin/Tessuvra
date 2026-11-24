import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import { ErrorNotice, Loading, useCompany } from "./components";
import { moneyText, type FinanceSchemas as S } from "./lib/accounting";
import { companyPath, request } from "./lib/api";

const buckets = [
  ["current", "Current"],
  ["overdue_1_30", "1–30 overdue"],
  ["overdue_31_60", "31–60 overdue"],
  ["overdue_61_90", "61–90 overdue"],
  ["overdue_91_plus", "91+ overdue"],
] as const;

type AgingReport = S["SupplierAgingRead"] | S["CustomerAgingRead"];
type AgingAmounts = AgingReport["totals"];

function amounts(row: AgingAmounts) {
  const credits =
    "supplier_credits" in row ? row.supplier_credits : row.customer_credits;
  return [...buckets.map(([key]) => row[key]), credits, row.net];
}

export function PartyAging({ party }: { party: "Supplier" | "Customer" }) {
  const company = useCompany();
  const [draft, setDraft] = useState<string | null>(null);
  const [selected, setSelected] = useState("");
  const [page, setPage] = useState(1);
  const supplier = party === "Supplier";
  const section = supplier ? "payables" : "receivables";
  const setupPath = supplier ? "payable-setup/" : "receivable-setup/";
  const setupKey = supplier
    ? ["payables", company.tenant.id, company.company.id, "setup"]
    : ["receivable-setup", company.tenant.id, company.company.id];
  const accounting = `../${section}`;
  const headers = [
    ...buckets.map(([, label]) => label),
    `${party} credits`,
    "Net balance",
  ];
  const allowed =
    company.permissions.read_finance &&
    (supplier
      ? company.permissions.read_payables
      : company.permissions.read_receivables);
  const path = (suffix: string) =>
    companyPath(company.tenant.id, company.company.id, suffix);
  const ledger = useQuery({
    queryKey: ["finance-setup", company.tenant.id, company.company.id],
    enabled: allowed,
    queryFn: ({ signal }) =>
      request<S["SetupEnvelope"]>(path("ledger/"), { signal }),
  });
  const setup = useQuery({
    queryKey: setupKey,
    enabled: allowed,
    queryFn: ({ signal }) =>
      request<S["PayableSetupEnvelope"] | S["ReceivableSetupEnvelope"]>(
        path(setupPath),
        { signal },
      ),
  });
  const asOf = selected || ledger.data?.company_date || "";
  const aging = useQuery({
    queryKey: [
      section,
      company.tenant.id,
      company.company.id,
      "aging",
      asOf,
      page,
    ],
    enabled: allowed && !!asOf && !!setup.data?.setup,
    queryFn: ({ signal }) =>
      request<AgingReport>(
        path(
          `${section}/aging/?as_of=${encodeURIComponent(asOf)}&page=${page}`,
        ),
        { signal },
      ),
  });
  if (!allowed)
    return (
      <section className="panel">
        <h1>{party} accounting read access required</h1>
      </section>
    );
  if (setup.error) return <ErrorNotice error={setup.error} />;
  if (setup.isPending) return <Loading />;
  if (!setup.data?.setup)
    return (
      <section className="panel">
        <h1>{party} accounting setup required</h1>
        <Link to={accounting} relative="path">
          Open {party.toLowerCase()} accounting
        </Link>
      </section>
    );
  const report = aging.data;
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to={accounting} relative="path">
            {party} accounting
          </Link>
          <h1>{party} aging</h1>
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
          Run {party.toLowerCase()} aging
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
              ? `${party} balances reconcile`
              : `Reconciliation difference ${moneyText(report.difference, report.decimal_places)} ${report.currency}`}
          </p>
          <p>
            Each invoice is aged by its due date. {party} credits are shown
            separately and reduce the net balance.
          </p>
          <div className="table-scroll">
            <table>
              <caption>{party} balances by days overdue</caption>
              <thead>
                <tr>
                  <th scope="col">{party}</th>
                  {headers.map((label) => (
                    <th key={label} scope="col">
                      {label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {report.results.map((row) => {
                  const identity =
                    "supplier_id" in row
                      ? {
                          id: row.supplier_id,
                          code: row.supplier_code,
                          name: row.supplier_name,
                        }
                      : {
                          id: row.customer_id,
                          code: row.customer_code,
                          name: row.customer_name,
                        };
                  return (
                    <tr key={identity.id}>
                      <th scope="row">
                        {identity.code} · {identity.name}
                      </th>
                      {amounts(row).map((value, index) => (
                        <td key={headers[index]}>
                          {moneyText(value, report.decimal_places)}
                        </td>
                      ))}
                    </tr>
                  );
                })}
              </tbody>
              <tfoot>
                <tr>
                  <th scope="row">All {party.toLowerCase()}s</th>
                  {amounts(report.totals).map((value, index) => (
                    <td key={headers[index]}>
                      {moneyText(value, report.decimal_places)}
                    </td>
                  ))}
                </tr>
              </tfoot>
            </table>
          </div>
          {report.count === 0 && (
            <p>No outstanding {party.toLowerCase()} balances on this date.</p>
          )}
          <div className="pagination">
            <button
              className="secondary"
              disabled={!report.previous}
              onClick={() => setPage(page - 1)}
            >
              Previous {party.toLowerCase()}s
            </button>
            <span>Page {page}</span>
            <button
              className="secondary"
              disabled={!report.next}
              onClick={() => setPage(page + 1)}
            >
              Next {party.toLowerCase()}s
            </button>
          </div>
        </section>
      )}
    </>
  );
}
