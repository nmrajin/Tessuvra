import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import { moneyText, type FinanceSchemas as S } from "../lib/accounting";

type Dates = { starts_on: string; ends_on: string };

export default function FinancialStatements() {
  const company = useCompany();
  const [edited, setEdited] = useState<Dates | null>(null);
  const [applied, setApplied] = useState<Dates | null>(null);
  const scope = [company.tenant.id, company.company.id];
  const allowed = company.permissions.read_finance;
  const setup = useQuery({
    queryKey: ["finance-setup", ...scope],
    enabled: allowed,
    queryFn: ({ signal }) =>
      request<S["SetupEnvelope"]>(
        companyPath(company.tenant.id, company.company.id, "ledger/"),
        { signal },
      ),
  });
  const today = setup.data?.company_date ?? "";
  const defaults = {
    starts_on: today ? `${today.slice(0, 4)}-01-01` : "",
    ends_on: today,
  };
  const range = applied ?? defaults;
  const fields = edited ?? range;
  const statements = useQuery({
    queryKey: ["finance-statements", ...scope, range.starts_on, range.ends_on],
    enabled: allowed && !!setup.data?.ledger && !!range.ends_on,
    queryFn: ({ signal }) =>
      request<S["FinancialStatementsRead"]>(
        companyPath(
          company.tenant.id,
          company.company.id,
          `financial-statements/?${new URLSearchParams(range)}`,
        ),
        { signal },
      ),
  });
  if (!allowed) {
    return (
      <section className="panel">
        <h1>Finance read access required</h1>
      </section>
    );
  }
  if (setup.error) return <ErrorNotice error={setup.error} />;
  if (!setup.data) return <Loading />;
  if (!setup.data.ledger) {
    return (
      <section className="panel">
        <h1>Ledger setup required</h1>
        <Link to="../accounting" relative="path">
          Configure general ledger
        </Link>
      </section>
    );
  }
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to="../accounting" relative="path">
            General ledger
          </Link>{" "}
          ·{" "}
          <Link to="../cash-flow" relative="path">
            Cash flow
          </Link>
          <h1>Financial statements</h1>
          <p>
            Review posted income, expenses and balances for a reporting range.
          </p>
        </div>
      </section>
      <form
        className="panel settings-form"
        onSubmit={(event) => {
          event.preventDefault();
          setApplied(fields);
          if (
            fields.starts_on === range.starts_on &&
            fields.ends_on === range.ends_on
          ) {
            void statements.refetch();
          }
        }}
      >
        <label>
          Statement start date
          <input
            type="date"
            required
            value={fields.starts_on}
            max={fields.ends_on}
            onChange={(event) =>
              setEdited({ ...fields, starts_on: event.target.value })
            }
          />
        </label>
        <label>
          Statement end date
          <input
            type="date"
            required
            value={fields.ends_on}
            min={fields.starts_on}
            onChange={(event) =>
              setEdited({ ...fields, ends_on: event.target.value })
            }
          />
        </label>
        <button className="primary" disabled={statements.isFetching}>
          Run financial statements
        </button>
      </form>
      {statements.error && <ErrorNotice error={statements.error} />}
      {statements.isPending && <Loading />}
      {statements.data && <StatementResults data={statements.data} />}
    </>
  );
}

function StatementResults({ data }: { data: S["FinancialStatementsRead"] }) {
  const { income_statement: income, balance_sheet: balance } = data;
  const format = (amount: string) => moneyText(amount, data.decimal_places);
  return (
    <>
      <section
        className="panel document-details"
        aria-labelledby="income-statement"
      >
        <h2 id="income-statement">Income statement</h2>
        <p>
          {data.starts_on} to {data.ends_on} · {data.currency}
        </p>
        <dl>
          <div>
            <dt>Net income</dt>
            <dd>{format(income.net_income)}</dd>
          </div>
        </dl>
        <StatementTable title="Income" group={income.income} format={format} />
        <StatementTable
          title="Expenses"
          group={income.expenses}
          format={format}
        />
      </section>
      <section
        className="panel document-details"
        aria-labelledby="balance-sheet"
      >
        <h2 id="balance-sheet">Balance sheet</h2>
        <p>
          As of {data.ends_on} · {data.currency}
        </p>
        <p role="status">
          {balance.difference === "0.0000"
            ? "Balance sheet is balanced"
            : `Balance sheet difference ${format(balance.difference)}`}
        </p>
        <StatementTable title="Assets" group={balance.assets} format={format} />
        <StatementTable
          title="Liabilities"
          group={balance.liabilities}
          format={format}
        />
        <StatementTable
          title="Posted equity"
          group={balance.equity}
          format={format}
        />
        <dl>
          <div>
            <dt>Unclosed earnings</dt>
            <dd>{format(balance.unclosed_earnings)}</dd>
          </div>
          <div>
            <dt>Total equity</dt>
            <dd>{format(balance.total_equity)}</dd>
          </div>
          <div>
            <dt>Total liabilities and equity</dt>
            <dd>{format(balance.total_liabilities_and_equity)}</dd>
          </div>
        </dl>
      </section>
    </>
  );
}

function StatementTable({
  title,
  group,
  format,
}: {
  title: string;
  group: S["StatementGroupRead"];
  format: (amount: string) => string;
}) {
  return (
    <div className="table-scroll">
      <table>
        <caption>{title}</caption>
        <thead>
          <tr>
            <th scope="col">Account</th>
            <th scope="col">Amount</th>
          </tr>
        </thead>
        <tbody>
          {group.accounts.map((account) => (
            <tr key={account.account_id}>
              <th scope="row">
                {account.code} · {account.name}
                {account.is_active ? "" : " · Archived"}
              </th>
              <td>{format(account.amount)}</td>
            </tr>
          ))}
          {group.accounts.length === 0 && (
            <tr>
              <td colSpan={2}>No balances in this group.</td>
            </tr>
          )}
        </tbody>
        <tfoot>
          <tr>
            <th scope="row">Total {title.toLowerCase()}</th>
            <td>{format(group.total)}</td>
          </tr>
        </tfoot>
      </table>
    </div>
  );
}
