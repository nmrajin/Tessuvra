import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import { CompanyLookup, type Choice } from "../company-lookup";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import { moneyText, type FinanceSchemas as S } from "../lib/accounting";

const categories = {
  operating: "Operating",
  investing: "Investing",
  financing: "Financing",
} as const;
const groups = { ...categories, unclassified: "Unclassified" } as const;
const accountUses = { cash: "Cash or bank", ...categories } as const;
type AccountUse = keyof typeof accountUses;
type Selection = Choice & { use: AccountUse };
type Dates = Pick<S["CashFlowInputRequest"], "starts_on" | "ends_on">;

export default function CashFlow() {
  const { tenant, company, permissions } = useCompany();
  const setup = useQuery({
    queryKey: ["finance-setup", tenant.id, company.id],
    enabled: permissions.read_finance,
    queryFn: ({ signal }) =>
      request<S["SetupEnvelope"]>(
        companyPath(tenant.id, company.id, "ledger/"),
        {
          signal,
        },
      ),
  });

  if (!permissions.read_finance) {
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
    <CashFlowForm
      key={`${tenant.id}:${company.id}`}
      today={setup.data.company_date}
      endpoint={companyPath(
        tenant.id,
        company.id,
        "financial-statements/cash-flow/",
      )}
    />
  );
}

function CashFlowForm({
  today,
  endpoint,
}: {
  today: string;
  endpoint: string;
}) {
  const [dates, setDates] = useState<Dates>({
    starts_on: `${today.slice(0, 4)}-01-01`,
    ends_on: today,
  });
  const [use, setUse] = useState<AccountUse>("cash");
  const [selection, setSelection] = useState<Selection[]>([]);
  const cash = selection.filter((account) => account.use === "cash");
  const report = useMutation({
    mutationFn: (payload: S["CashFlowInputRequest"]) =>
      request<S["CashFlowRead"]>(endpoint, {
        method: "POST",
        body: JSON.stringify(payload),
      }),
  });

  return (
    <>
      <section className="page-heading">
        <div>
          <Link to="../accounting" relative="path">
            General ledger
          </Link>{" "}
          ·{" "}
          <Link to="../financial-statements" relative="path">
            Financial statements
          </Link>
          <h1>Cash flow</h1>
          <p>
            Reconcile cash movement with opening and closing ledger balances.
          </p>
        </div>
      </section>
      <form
        className="panel settings-form"
        onSubmit={(event) => {
          event.preventDefault();
          if (cash.length === 0 || report.isPending) return;
          report.mutate({
            ...dates,
            cash_account_ids: cash.map((account) => account.id),
            classifications: selection.flatMap((account) =>
              account.use === "cash"
                ? []
                : [{ account_id: account.id, category: account.use }],
            ),
          });
        }}
      >
        <label>
          Cash flow start date
          <input
            type="date"
            required
            disabled={report.isPending}
            value={dates.starts_on}
            max={dates.ends_on}
            onChange={(event) => {
              setDates({ ...dates, starts_on: event.target.value });
              report.reset();
            }}
          />
        </label>
        <label>
          Cash flow end date
          <input
            type="date"
            required
            disabled={report.isPending}
            value={dates.ends_on}
            min={dates.starts_on}
            onChange={(event) => {
              setDates({ ...dates, ends_on: event.target.value });
              report.reset();
            }}
          />
        </label>
        <fieldset disabled={report.isPending}>
          <legend>Report accounts</legend>
          <p>
            Include the cash and bank accounts you want to reconcile. Assign
            counterpart accounts to an activity to classify their cash
            movements. These selections apply to this report only.
          </p>
          <label>
            Account use
            <select
              value={use}
              onChange={(event) => setUse(event.target.value as AccountUse)}
            >
              {Object.entries(accountUses).map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <CompanyLookup
            key={use}
            endpoint={use === "cash" ? "accounts/?kind=asset" : "accounts/"}
            label="Ledger accounts"
            onSelect={(row) => {
              setSelection([
                ...selection.filter((account) => account.id !== row.id),
                { ...row, use },
              ]);
              report.reset();
            }}
          />
          {selection.length > 0 && (
            <ul
              className="lookup-results"
              aria-label="Selected report accounts"
            >
              {selection.map((account) => (
                <li key={account.id}>
                  <span>
                    {account.code} · {account.name} · {accountUses[account.use]}
                  </span>
                  <button
                    type="button"
                    className="text-button"
                    aria-label={`Remove ${account.code}`}
                    onClick={() => {
                      setSelection(
                        selection.filter((row) => row.id !== account.id),
                      );
                      report.reset();
                    }}
                  >
                    Remove
                  </button>
                </li>
              ))}
            </ul>
          )}
        </fieldset>
        {cash.length === 0 && <p>Select at least one cash or bank account.</p>}
        <button
          className="primary"
          disabled={cash.length === 0 || report.isPending}
        >
          Run cash flow report
        </button>
      </form>
      {report.error && <ErrorNotice error={report.error} />}
      {report.isPending && <Loading />}
      {report.data && <CashFlowResults data={report.data} />}
    </>
  );
}

function CashFlowResults({ data }: { data: S["CashFlowRead"] }) {
  const format = (amount: string) => moneyText(amount, data.decimal_places);
  const unclassified = data.unclassified.journal_count;
  return (
    <section
      className="panel document-details"
      aria-labelledby="cash-flow-results"
    >
      <h2 id="cash-flow-results">Cash flow results</h2>
      <p>
        {data.starts_on} to {data.ends_on} · {data.currency}
      </p>
      <dl>
        <div>
          <dt>Opening cash</dt>
          <dd>{format(data.opening)}</dd>
        </div>
        <div>
          <dt>Net cash change</dt>
          <dd>{format(data.net_change)}</dd>
        </div>
        <div>
          <dt>Closing cash</dt>
          <dd>{format(data.closing)}</dd>
        </div>
      </dl>
      <p role="status">
        {data.difference === "0.0000"
          ? "Cash change reconciles to the ledger"
          : `Cash reconciliation difference ${format(data.difference)}`}
        {unclassified > 0 &&
          ` · ${unclassified} unclassified ${unclassified === 1 ? "journal" : "journals"}`}
      </p>
      <p>
        Receipts and payments use the net movement per posted journal. Transfers
        between selected cash accounts cancel out.
      </p>
      <div className="table-scroll">
        <table>
          <caption>Cash movement by activity</caption>
          <thead>
            <tr>
              <th scope="col">Activity</th>
              <th scope="col">Receipts</th>
              <th scope="col">Payments</th>
              <th scope="col">Net</th>
            </tr>
          </thead>
          <tbody>
            {(Object.keys(groups) as (keyof typeof groups)[]).map(
              (category) => (
                <tr key={category}>
                  <th scope="row">{groups[category]}</th>
                  <td>{format(data[category].receipts)}</td>
                  <td>{format(data[category].payments)}</td>
                  <td>{format(data[category].net)}</td>
                </tr>
              ),
            )}
          </tbody>
        </table>
      </div>
      {unclassified > 0 && (
        <>
          <h3>Review unclassified journals</h3>
          <p>
            Journals with missing or mixed activity assignments remain in
            Unclassified. Showing {data.unclassified_journals.length} of{" "}
            {unclassified} from the selected dates.
          </p>
          <div className="table-scroll">
            <table aria-label="Unclassified cash movements">
              <thead>
                <tr>
                  <th scope="col">Journal</th>
                  <th scope="col">Date</th>
                  <th scope="col">Net cash movement</th>
                </tr>
              </thead>
              <tbody>
                {data.unclassified_journals.map((journal) => (
                  <tr key={journal.id}>
                    <th scope="row">
                      <Link to={`../journals/${journal.id}`} relative="path">
                        {journal.number}
                      </Link>
                    </th>
                    <td>{journal.entry_date}</td>
                    <td>{format(journal.amount)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </section>
  );
}
