import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router";
import { CompanyLookup, type Choice } from "../company-lookup";
import { ErrorNotice, Loading, useCompany } from "../components";
import { moneyText, type FinanceSchemas as S } from "../lib/accounting";
import { companyPath, request } from "../lib/api";

const mappings = [
  ["payable_account", "Accounts payable control", "liability"],
  ["service_account", "Purchased service expense", "expense"],
  ["variance_account", "Invoice and credit price variance", "expense"],
  ["bank_account", "Payment bank or cash", "asset"],
] as const;
const labels = {
  bill: "Bill",
  credit: "Credit note",
  payment: "Payment",
} as const;
type Entry = S["PayableRead"];

export default function Payables() {
  const c = useCompany(),
    cache = useQueryClient(),
    [params, setParams] = useSearchParams(),
    [search, setSearch] = useState(""),
    [page, setPage] = useState(1),
    [kind, setKind] = useState(""),
    [selectingReceipt, setSelectingReceipt] = useState(false);
  const allowed = c.permissions.read_finance && c.permissions.read_payables;
  const path = (suffix: string) =>
    companyPath(c.tenant.id, c.company.id, suffix);
  const scope = [c.tenant.id, c.company.id];
  const selected = params.get("entry");
  const receiptId = params.get("receipt");
  const setup = useQuery({
    queryKey: ["payables", ...scope, "setup"],
    enabled: allowed,
    queryFn: ({ signal }) =>
      request<S["PayableSetupEnvelope"]>(path("payable-setup/"), { signal }),
  });
  const summary = useQuery({
    queryKey: ["payables", ...scope, "summary"],
    enabled: allowed && !!setup.data?.setup,
    queryFn: ({ signal }) =>
      request<S["PayableSummaryRead"]>(path("payables/summary/"), { signal }),
  });
  const receipt = useQuery({
    queryKey: ["payables", ...scope, "receipt", receiptId],
    enabled: allowed && !!receiptId && !!setup.data?.setup,
    queryFn: ({ signal }) =>
      request<S["ReceiptMatchRead"]>(
        path(`payables/receipts/${encodeURIComponent(receiptId!)}/`),
        { signal },
      ),
  });
  const detail = useQuery({
    queryKey: ["payables", ...scope, "entry", selected],
    enabled: allowed && !!selected && !!setup.data?.setup,
    queryFn: ({ signal }) =>
      request<Entry>(path(`payables/${encodeURIComponent(selected!)}/`), {
        signal,
      }),
  });
  const query = new URLSearchParams({ page: String(page), search });
  if (kind) query.set("kind", kind);
  const history = useQuery({
    queryKey: ["payables", ...scope, "list", query.toString()],
    enabled: allowed && !!setup.data?.setup,
    queryFn: ({ signal }) =>
      request<S["PayablePage"]>(path(`payables/?${query}`), { signal }),
  });
  async function saved(row?: Entry) {
    await Promise.all(
      [
        "payables",
        "finance-journal",
        "finance-journals",
        "finance-trial",
        "finance-masters",
        "lookup",
      ].map((key) => cache.invalidateQueries({ queryKey: [key] })),
    );
    if (row) setParams({ entry: row.id });
  }
  if (!allowed)
    return (
      <section className="panel">
        <h1>Supplier accounting read access required</h1>
      </section>
    );
  const mayPost =
    c.permissions.post_payables &&
    c.configuration.payload.modules.includes("finance");
  return (
    <>
      <section className="page-heading">
        <div>
          <h1>Supplier accounting</h1>
          <p>
            Match supplier invoices to receipts, record credit notes and track
            payments.
          </p>
        </div>
      </section>
      {setup.error && <ErrorNotice error={setup.error} />}
      {setup.isPending && <Loading />}
      {setup.data && !setup.data.setup && (
        <section className="panel document-details">
          <h2>Supplier posting accounts</h2>
          {c.permissions.configure_finance ? (
            <SetupForm onSaved={saved} />
          ) : (
            <p>
              Ask a finance configurator to set up the supplier posting
              accounts.
            </p>
          )}
        </section>
      )}
      {setup.data?.setup && (
        <>
          <section className="panel document-details">
            <h2>Supplier balances</h2>
            <p>
              <Link to="../payables-aging" relative="path">
                Supplier aging report
              </Link>
            </p>
            {summary.error && <ErrorNotice error={summary.error} />}
            {summary.isPending && <Loading />}
            {summary.data && (
              <>
                <p>
                  Supplier balance{" "}
                  <strong>
                    {amountText(summary.data.total, summary.data)}
                  </strong>{" "}
                  · General ledger{" "}
                  <strong>
                    {amountText(summary.data.ledger_total, summary.data)}
                  </strong>
                </p>
                <p role="status">
                  {summary.data.difference === "0.0000"
                    ? "Supplier balances reconcile"
                    : `Reconciliation difference ${amountText(summary.data.difference, summary.data)}`}
                </p>
              </>
            )}
            <details>
              <summary>Posting accounts</summary>
              <dl>
                {mappings.map(([key, label]) => (
                  <div key={key}>
                    <dt>{label}</dt>
                    <dd>
                      {setup.data!.setup![key].code} ·{" "}
                      {setup.data!.setup![key].name}
                    </dd>
                  </div>
                ))}
              </dl>
            </details>
            {mayPost && (
              <button
                className="primary"
                onClick={() => {
                  setParams({});
                  setSelectingReceipt(!selectingReceipt);
                }}
              >
                Match a receipt
              </button>
            )}
            {selectingReceipt && mayPost && !receiptId && (
              <CompanyLookup
                endpoint="payables/receipts/"
                label="Unbilled receipts"
                onSelect={(choice) => {
                  setParams({ receipt: choice.id });
                  setSelectingReceipt(false);
                }}
              />
            )}
          </section>
          {receiptId && receipt.error && <ErrorNotice error={receipt.error} />}
          {receiptId && receipt.isPending && <Loading />}
          {receiptId && receipt.data && (
            <section className="panel document-details">
              <h2>
                {receipt.data.number} · {receipt.data.supplier_name}
              </h2>
              <ul>
                {receipt.data.lines.map((row, i) => (
                  <li key={i}>
                    {row.item} · {row.quantity} {row.unit}
                  </li>
                ))}
              </ul>
              <p>
                Stock accrual {amountText(receipt.data.accrual, receipt.data)} ·
                Accepted services{" "}
                {amountText(receipt.data.service_cost, receipt.data)}
              </p>
              {receipt.data.active_bill_id ? (
                <button
                  className="secondary"
                  onClick={() =>
                    setParams({ entry: receipt.data!.active_bill_id! })
                  }
                >
                  Open matched bill
                </button>
              ) : (
                mayPost && (
                  <PostingForm
                    key={receiptId}
                    kind="bill"
                    source={receiptId}
                    onSaved={saved}
                  />
                )
              )}
            </section>
          )}
          {selected && detail.error && <ErrorNotice error={detail.error} />}
          {selected && detail.isPending && <Loading />}
          {selected && detail.data && (
            <EntryPanel
              key={detail.data.id}
              row={detail.data}
              onSelect={(id) => setParams({ entry: id })}
              onSaved={saved}
            />
          )}
          <section className="panel document-details">
            <h2>Supplier transactions</h2>
            <label>
              Search supplier transactions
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
              Transaction type
              <select
                value={kind}
                onChange={(e) => {
                  setKind(e.target.value);
                  setPage(1);
                }}
              >
                <option value="">All</option>
                {Object.entries(labels).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            {history.error && <ErrorNotice error={history.error} />}
            {history.isPending && <Loading />}
            {history.data && (
              <>
                <div className="table-scroll">
                  <table>
                    <caption>Supplier transaction history</caption>
                    <thead>
                      <tr>
                        {[
                          "Date",
                          "Supplier",
                          "Document",
                          "Amount",
                          "Outstanding",
                        ].map((label) => (
                          <th scope="col" key={label}>
                            {label}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {history.data.results.map((row) => (
                        <tr key={row.id}>
                          <td>{row.entry_date}</td>
                          <td>{row.supplier_name}</td>
                          <td>
                            <Link to={`?entry=${row.id}`}>{row.reference}</Link>{" "}
                            · {labels[row.kind]}
                            {row.reverses_id
                              ? " reversal"
                              : row.reversal_id
                                ? " · Reversed"
                                : ""}
                          </td>
                          <td>{amountText(row.amount, row)}</td>
                          <td>
                            {row.outstanding == null
                              ? "—"
                              : amountText(row.outstanding, row)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                {history.data.count === 0 && (
                  <p>No matching supplier transactions.</p>
                )}
                <div className="pagination">
                  <button
                    className="secondary"
                    disabled={!history.data.previous}
                    onClick={() => setPage(page - 1)}
                  >
                    Previous transactions
                  </button>
                  <span>Page {page}</span>
                  <button
                    className="secondary"
                    disabled={!history.data.next}
                    onClick={() => setPage(page + 1)}
                  >
                    Next transactions
                  </button>
                </div>
              </>
            )}
          </section>
        </>
      )}
    </>
  );
}

function amountText(
  value: string,
  row: { decimal_places: number; currency: string },
) {
  return `${moneyText(value, row.decimal_places)} ${row.currency}`;
}

function SetupForm({ onSaved }: { onSaved: () => Promise<void> }) {
  const c = useCompany(),
    [choices, setChoices] = useState<Record<string, Choice>>({}),
    [confirmed, setConfirmed] = useState(false);
  const save = useMutation({
    mutationFn: () =>
      request<S["PayableSetupRead"]>(
        companyPath(c.tenant.id, c.company.id, "payable-setup/"),
        {
          method: "POST",
          body: JSON.stringify(
            Object.fromEntries(
              mappings.map(([key]) => [`${key}_id`, choices[key]?.id]),
            ),
          ),
        },
      ),
    onSuccess: () => onSaved(),
  });
  return (
    <form
      className="settings-form"
      onSubmit={(e) => {
        e.preventDefault();
        save.mutate();
      }}
    >
      {mappings.map(([key, label, kind]) => (
        <div key={key}>
          <CompanyLookup
            endpoint={`accounts/?active=true&kind=${kind}`}
            label={label}
            onSelect={(choice) => setChoices({ ...choices, [key]: choice })}
          />
          <p role="status">
            Selected {label.toLowerCase()} · {choices[key]?.code ?? "None"}
          </p>
        </div>
      ))}
      <label className="checkbox-label">
        <input
          type="checkbox"
          checked={confirmed}
          onChange={(e) => setConfirmed(e.target.checked)}
        />
        I have reviewed the fixed supplier posting accounts.
      </label>
      {save.error && <ErrorNotice error={save.error} />}
      <button
        className="primary"
        disabled={
          save.isPending ||
          !confirmed ||
          mappings.some(([key]) => !choices[key])
        }
      >
        Save supplier accounts
      </button>
    </form>
  );
}

function EntryPanel({
  row,
  onSelect,
  onSaved,
}: {
  row: Entry;
  onSelect: (id: string) => void;
  onSaved: (row: Entry) => Promise<void>;
}) {
  const c = useCompany(),
    [action, setAction] = useState<"payment" | "credit" | "reverse">(),
    [returnId, setReturnId] = useState<string>(),
    [creditPage, setCreditPage] = useState(1);
  const active = !row.reversal_id && !row.reverses_id;
  const finance = c.configuration.payload.modules.includes("finance");
  const date = row.due_date ? ` · Due ${row.due_date}` : "";
  const pending = useQuery({
    queryKey: [
      "payables",
      c.tenant.id,
      c.company.id,
      "pending-credits",
      row.id,
      creditPage,
    ],
    enabled: action === "credit" && active && row.kind === "bill",
    queryFn: ({ signal }) =>
      request<S["PendingCreditPage"]>(
        companyPath(
          c.tenant.id,
          c.company.id,
          `payables/${row.id}/pending-credits/?page=${creditPage}`,
        ),
        { signal },
      ),
  });
  return (
    <section className="panel document-details">
      <h2>
        {labels[row.kind]} {row.reference}
        {row.reverses_id ? " reversal" : ""}
      </h2>
      <p>
        {row.supplier_name} · {row.receipt_number} · {row.entry_date}
        {date}
      </p>
      <p>
        Amount <strong>{amountText(row.amount, row)}</strong>
        {row.outstanding != null && (
          <>
            {" "}
            · Outstanding <strong>{amountText(row.outstanding, row)}</strong>
          </>
        )}
      </p>
      {row.outstanding?.startsWith("-") && (
        <p>Supplier credit remaining. This bill has no payment due.</p>
      )}
      <p className="preserve-text">{row.note}</p>
      <div className="form-actions">
        <Link to={`../journals/${row.journal_id}`} relative="path">
          Open journal {row.number}
        </Link>
        {row.bill_id && (
          <button className="secondary" onClick={() => onSelect(row.bill_id!)}>
            Open supplier bill
          </button>
        )}
        {row.reversal_id && (
          <button
            className="secondary"
            onClick={() => onSelect(row.reversal_id!)}
          >
            Open reversal
          </button>
        )}
        {row.reverses_id && (
          <button
            className="secondary"
            onClick={() => onSelect(row.reverses_id!)}
          >
            Open original
          </button>
        )}
        {active && row.kind === "bill" && finance && (
          <>
            {c.permissions.pay_suppliers &&
              row.outstanding &&
              row.outstanding !== "0.0000" &&
              !row.outstanding.startsWith("-") && (
                <button
                  className="secondary"
                  onClick={() => setAction("payment")}
                >
                  Record payment
                </button>
              )}
            {c.permissions.post_payables && (
              <button className="secondary" onClick={() => setAction("credit")}>
                Record return credit
              </button>
            )}
          </>
        )}
        {active && c.permissions.reverse_payables && (
          <button className="secondary" onClick={() => setAction("reverse")}>
            Reverse transaction
          </button>
        )}
      </div>
      {action === "credit" && active && (
        <>
          {pending.error && <ErrorNotice error={pending.error} />}
          {pending.isPending && <Loading />}
          {pending.data?.count === 0 && (
            <p>No supplier returns are waiting for a credit note.</p>
          )}
          {pending.data && pending.data.count > 0 && (
            <>
              <label>
                Supplier return
                <select
                  value={returnId ?? ""}
                  onChange={(e) => setReturnId(e.target.value)}
                >
                  <option value="">Select return</option>
                  {pending.data.results.map((value) => (
                    <option key={value.id} value={value.id}>
                      {value.number}
                    </option>
                  ))}
                </select>
              </label>
              <div className="pagination">
                <button
                  className="secondary"
                  disabled={!pending.data.previous}
                  onClick={() => {
                    setReturnId(undefined);
                    setCreditPage(creditPage - 1);
                  }}
                >
                  Previous returns
                </button>
                <span>Page {creditPage}</span>
                <button
                  className="secondary"
                  disabled={!pending.data.next}
                  onClick={() => {
                    setReturnId(undefined);
                    setCreditPage(creditPage + 1);
                  }}
                >
                  Next returns
                </button>
              </div>
            </>
          )}
        </>
      )}
      {action && active && (action !== "credit" || returnId) && (
        <PostingForm
          key={`${action}:${returnId ?? row.id}`}
          kind={action}
          source={action === "credit" ? returnId! : row.id}
          onSaved={onSaved}
        />
      )}
    </section>
  );
}

function PostingForm({
  kind,
  source,
  onSaved,
}: {
  kind: Entry["kind"] | "reverse";
  source: string;
  onSaved: (row: Entry) => Promise<void>;
}) {
  const c = useCompany(),
    [token] = useState(() => crypto.randomUUID()),
    [reference, setReference] = useState(""),
    [amount, setAmount] = useState(""),
    [dueDate, setDueDate] = useState(""),
    [note, setNote] = useState("");
  const mutation = useMutation({
    mutationFn: () =>
      request<Entry>(
        companyPath(
          c.tenant.id,
          c.company.id,
          kind === "reverse" ? `payables/${source}/reverse/` : "payables/",
        ),
        {
          method: "POST",
          body: JSON.stringify(
            kind === "reverse"
              ? { client_token: token, note }
              : {
                  kind,
                  source_id: source,
                  client_token: token,
                  reference,
                  amount,
                  note,
                  ...(kind === "bill" ? { due_date: dueDate } : {}),
                },
          ),
        },
      ),
    onSuccess: onSaved,
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    mutation.mutate();
  }
  return (
    <form className="settings-form" onSubmit={submit}>
      {kind === "bill" && (
        <p>
          The bill covers every quantity on this receipt. Enter the invoice
          total before tax.
        </p>
      )}
      {kind === "payment" && (
        <p>
          Record a payment already made from the configured bank or cash
          account.
        </p>
      )}
      {kind !== "reverse" && (
        <>
          <label>
            {kind === "payment"
              ? "Payment reference"
              : "Supplier document reference"}
            <input
              required
              maxLength={100}
              value={reference}
              onChange={(e) => setReference(e.target.value)}
            />
          </label>
          <label>
            Amount
            <input
              required
              inputMode="decimal"
              maxLength={25}
              pattern="[0-9]+([.][0-9]{1,4})?"
              value={amount}
              onChange={(e) => setAmount(e.target.value)}
            />
          </label>
          {kind === "bill" && (
            <label>
              Invoice due date
              <input
                required
                type="date"
                value={dueDate}
                onChange={(e) => setDueDate(e.target.value)}
              />
            </label>
          )}
        </>
      )}
      <label>
        {kind === "reverse" ? "Reversal reason" : "Note"}
        <textarea
          required={kind === "reverse"}
          maxLength={1000}
          value={note}
          onChange={(e) => setNote(e.target.value)}
        />
      </label>
      {mutation.error && <ErrorNotice error={mutation.error} />}
      <button className="primary" disabled={mutation.isPending}>
        {kind === "reverse"
          ? "Confirm reversal"
          : `Post ${labels[kind].toLowerCase()}`}
      </button>
    </form>
  );
}
