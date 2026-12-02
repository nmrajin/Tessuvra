import { useId, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router";
import { CompanyLookup, type Choice } from "../company-lookup";
import { ErrorNotice, Loading, useCompany } from "../components";
import { moneyText, type FinanceSchemas as S } from "../lib/accounting";
import { companyPath, request } from "../lib/api";
import { SupplierOpeningForm } from "../supplier-opening";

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
  refund: "Supplier refund",
  apply_credit: "Credit application",
  service_credit: "Service credit",
} as const;
type Entry = S["PayableRead"];
type Match = S["MatchedLineInputRequest"];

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
  const matching = params.get("match") === "1";
  const importing = params.get("import") === "opening";
  const openingId = params.get("opening");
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
  const opening = useQuery({
    queryKey: ["payables", ...scope, "opening"],
    enabled: allowed && !!setup.data?.setup,
    queryFn: ({ signal }) =>
      request<S["PayableOpeningStatus"]>(path("payables/opening/"), { signal }),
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
      request<S["PayableDetailRead"]>(
        path(`payables/${encodeURIComponent(selected!)}/`),
        {
          signal,
        },
      ),
  });
  const query = new URLSearchParams({ page: String(page), search });
  if (kind) query.set("kind", kind);
  if (openingId) query.set("opening_id", openingId);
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
  const mayOpen =
    c.permissions.import_supplier_opening &&
    c.configuration.payload.modules.includes("finance");
  const openingBatch = opening.data?.batch;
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
            {opening.error && mayOpen && <ErrorNotice error={opening.error} />}
            {openingBatch && opening.data && (
              <div className="form-actions">
                <span>
                  Opening balances {openingBatch.reference} ·{" "}
                  {openingBatch.entry_date} ·{" "}
                  {amountText(openingBatch.control_total, opening.data)}
                </span>
                <button
                  className="secondary"
                  onClick={() => {
                    setPage(1);
                    setSearch("");
                    setKind("");
                    setParams({ opening: openingBatch.id });
                  }}
                >
                  Review opening invoices
                </button>
              </div>
            )}
            {mayOpen &&
              opening.data &&
              !openingBatch &&
              !opening.data.blocked_reason && (
                <button
                  className="secondary"
                  aria-expanded={importing}
                  onClick={() => {
                    setSelectingReceipt(false);
                    setParams(importing ? {} : { import: "opening" });
                  }}
                >
                  Import opening balances
                </button>
              )}
            {mayPost && (
              <div className="form-actions">
                <button
                  className="primary"
                  onClick={() => {
                    setSelectingReceipt(false);
                    setParams(matching ? {} : { match: "1" });
                  }}
                  aria-expanded={matching}
                >
                  Match invoice lines
                </button>
                <button
                  className="secondary"
                  onClick={() => {
                    setParams({});
                    setSelectingReceipt(!selectingReceipt);
                  }}
                  aria-expanded={selectingReceipt}
                >
                  Match a receipt
                </button>
              </div>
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
          {importing &&
            mayOpen &&
            opening.data &&
            !openingBatch &&
            (opening.data.blocked_reason ? (
              <p role="status">{opening.data.blocked_reason}</p>
            ) : (
              <SupplierOpeningForm
                status={opening.data}
                onCancel={() => setParams({})}
                onSaved={async (batch) => {
                  await saved();
                  setPage(1);
                  setSearch("");
                  setKind("");
                  setParams({ opening: batch.id });
                }}
              />
            ))}
          {receiptId && receipt.error && <ErrorNotice error={receipt.error} />}
          {receiptId && receipt.isPending && <Loading />}
          {matching && mayPost && (!receiptId || receipt.data) && (
            <MatchedBillForm
              key={receiptId ?? "new"}
              initial={receiptId ? receipt.data : undefined}
              onSaved={saved}
            />
          )}
          {!matching && receiptId && receipt.data && (
            <section className="panel document-details">
              <h2>
                {receipt.data.number} · {receipt.data.supplier_name}
              </h2>
              <ul>
                {receipt.data.lines.map((row) => (
                  <li key={row.id}>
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
              ) : receipt.data.has_matched_lines ? (
                receipt.data.lines.some(
                  (line) => Number(line.remaining_quantity) > 0,
                ) ? (
                  mayPost && (
                    <button
                      className="primary"
                      onClick={() =>
                        setParams({ match: "1", receipt: receiptId })
                      }
                    >
                      Match remaining quantities
                    </button>
                  )
                ) : (
                  <p>All quantities on this receipt are billed.</p>
                )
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
            {openingId && (
              <button
                className="secondary"
                onClick={() => {
                  setPage(1);
                  setParams({});
                }}
              >
                Show all supplier transactions
              </button>
            )}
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

function MatchedBillForm({
  initial,
  onSaved,
}: {
  initial?: S["ReceiptMatchRead"];
  onSaved: (row: Entry) => Promise<void>;
}) {
  const c = useCompany(),
    [receipts, setReceipts] = useState(() => (initial ? [initial] : [])),
    [quantities, setQuantities] = useState<Record<string, string>>({});
  const supplier = receipts[0]?.supplier_id;
  const lookup = useMutation({
    mutationFn: (id: string) =>
      request<S["ReceiptMatchRead"]>(
        companyPath(c.tenant.id, c.company.id, `payables/receipts/${id}/`),
      ),
    onSuccess: (receipt) =>
      setReceipts((current) =>
        current.some(({ id }) => id === receipt.id)
          ? current
          : [...current, receipt],
      ),
  });
  const matches = receipts.flatMap((receipt) =>
    receipt.lines.flatMap(({ id }) =>
      quantities[id] ? [{ receipt_line_id: id, quantity: quantities[id] }] : [],
    ),
  );
  const valid =
    matches.length >= 1 &&
    matches.length <= 50 &&
    receipts.every((receipt) =>
      receipt.lines.every(({ id, remaining_quantity }) => {
        const quantity = quantities[id];
        return (
          !quantity ||
          (/^[0-9]+([.][0-9]{1,6})?$/.test(quantity) &&
            Number(quantity) > 0 &&
            Number(quantity) <= Number(remaining_quantity))
        );
      }),
    );
  return (
    <section className="panel document-details">
      <h2>Match supplier invoice lines</h2>
      <p>
        Choose receipts from one supplier. Enter a quantity only for the lines
        on this invoice.
      </p>
      <CompanyLookup
        key={supplier ?? "all"}
        endpoint={
          supplier
            ? `payables/receipts/?line_matching=true&supplier_id=${supplier}`
            : "payables/receipts/?line_matching=true"
        }
        label="Unbilled receipts"
        onSelect={(choice) => {
          if (
            !lookup.isPending &&
            !receipts.some(({ id }) => id === choice.id)
          ) {
            lookup.mutate(choice.id);
          }
        }}
      />
      {lookup.isPending && <Loading />}
      {lookup.error && <ErrorNotice error={lookup.error} />}
      {receipts.map((receipt) => (
        <fieldset key={receipt.id}>
          <legend>
            {receipt.number} · {receipt.supplier_name}
          </legend>
          <button
            className="secondary"
            type="button"
            onClick={() => {
              setReceipts((current) =>
                current.filter(({ id }) => id !== receipt.id),
              );
              setQuantities((current) =>
                Object.fromEntries(
                  Object.entries(current).filter(
                    ([id]) => !receipt.lines.some((line) => line.id === id),
                  ),
                ),
              );
            }}
          >
            Remove {receipt.number}
          </button>
          {receipt.lines
            .filter((line) => Number(line.remaining_quantity) > 0)
            .map((line) => (
              <label key={line.id}>
                <span>
                  {line.item} · {line.remaining_quantity} {line.unit} unbilled
                </span>
                <input
                  aria-label={`Quantity for ${line.item} on ${receipt.number}`}
                  inputMode="decimal"
                  maxLength={19}
                  value={quantities[line.id] ?? ""}
                  onChange={(event) =>
                    setQuantities({
                      ...quantities,
                      [line.id]: event.target.value,
                    })
                  }
                />
              </label>
            ))}
          {receipt.lines.every(
            (line) => Number(line.remaining_quantity) === 0,
          ) && <p>All quantities on this receipt are billed.</p>}
        </fieldset>
      ))}
      {matches.length > 0 && !valid && (
        <p role="status">
          Use up to 50 lines with positive quantities within the unbilled
          amounts and up to six decimal places.
        </p>
      )}
      {receipts.length > 0 && (
        <PostingForm
          kind="bill"
          source=""
          matches={matches}
          ready={valid && !lookup.isPending}
          onSaved={onSaved}
        />
      )}
    </section>
  );
}

function EntryPanel({
  row,
  onSelect,
  onSaved,
}: {
  row: S["PayableDetailRead"];
  onSelect: (id: string) => void;
  onSaved: (row: Entry) => Promise<void>;
}) {
  const c = useCompany(),
    [action, setAction] = useState<
      Exclude<Entry["kind"], "bill"> | "reverse"
    >(),
    [returnId, setReturnId] = useState<string>(),
    [creditPage, setCreditPage] = useState(1);
  const active = !row.reversal_id && !row.reverses_id;
  const hasCredit = row.outstanding?.startsWith("-") ?? false;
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
        {row.supplier_name} ·{" "}
        {row.has_matches
          ? "Matched invoice · "
          : row.receipt_number
            ? `${row.receipt_number} · `
            : row.opening_id
              ? "Opening invoice · "
              : ""}
        {row.entry_date}
        {date}
      </p>
      <p>
        Amount <strong>{amountText(row.amount, row)}</strong>
        {row.outstanding != null && (
          <>
            {" "}
            · {hasCredit ? "Available credit" : "Outstanding"}{" "}
            <strong>
              {amountText(
                hasCredit ? row.outstanding.slice(1) : row.outstanding,
                row,
              )}
            </strong>
          </>
        )}
      </p>
      <p className="preserve-text">{row.note}</p>
      {row.matches.length > 0 && (
        <div className="table-scroll">
          <table>
            <caption>Matched receipt lines</caption>
            <thead>
              <tr>
                <th scope="col">Receipt</th>
                <th scope="col">Item</th>
                <th scope="col">Quantity</th>
                <th scope="col">Matched cost</th>
              </tr>
            </thead>
            <tbody>
              {row.matches.map((line) => (
                <tr key={line.receipt_line_id}>
                  <td>{line.receipt_number}</td>
                  <td>{line.item}</td>
                  <td>
                    {line.quantity} {line.unit}
                  </td>
                  <td>
                    {amountText(
                      line.accrual === "0.0000"
                        ? line.service_cost
                        : line.accrual,
                      row,
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="form-actions">
        <Link to={`../journals/${row.journal_id}`} relative="path">
          Open journal {row.number}
        </Link>
        {row.bill_id && (
          <button className="secondary" onClick={() => onSelect(row.bill_id!)}>
            {row.target_bill_id
              ? "Open credit source bill"
              : "Open supplier bill"}
          </button>
        )}
        {row.target_bill_id && (
          <button
            className="secondary"
            onClick={() => onSelect(row.target_bill_id!)}
          >
            Open destination bill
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
              !hasCredit && (
                <button
                  className="secondary"
                  onClick={() => setAction("payment")}
                >
                  Record payment
                </button>
              )}
            {row.receipt_id && c.permissions.post_payables && (
              <button className="secondary" onClick={() => setAction("credit")}>
                Record return credit
              </button>
            )}
            {hasCredit && c.permissions.apply_supplier_credit && (
              <button
                className="secondary"
                onClick={() => setAction("apply_credit")}
              >
                Apply credit to another bill
              </button>
            )}
            {hasCredit && c.permissions.refund_from_suppliers && (
              <button className="secondary" onClick={() => setAction("refund")}>
                Record supplier refund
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
  matches,
  ready = true,
  onSaved,
}: {
  kind: Entry["kind"] | "reverse";
  source: string;
  matches?: Match[];
  ready?: boolean;
  onSaved: (row: Entry) => Promise<void>;
}) {
  const c = useCompany(),
    [token] = useState(() => crypto.randomUUID()),
    [reference, setReference] = useState(""),
    [target, setTarget] = useState(""),
    [amount, setAmount] = useState(""),
    [dueDate, setDueDate] = useState(""),
    [note, setNote] = useState("");
  const settlement = kind === "apply_credit" || kind === "refund";
  const path = companyPath(
    c.tenant.id,
    c.company.id,
    kind === "reverse"
      ? `payables/${source}/reverse/`
      : settlement
        ? `payables/${source}/${kind === "refund" ? "refunds" : "credit-applications"}/`
        : matches
          ? "payables/matched-bills/"
          : "payables/",
  );
  const canSubmit = ready && (kind !== "apply_credit" || !!target);
  const mutation = useMutation({
    mutationFn: () =>
      request<Entry>(path, {
        method: "POST",
        body: JSON.stringify(
          kind === "reverse"
            ? { client_token: token, note }
            : {
                ...(!settlement &&
                  (matches ? { lines: matches } : { kind, source_id: source })),
                ...(kind === "apply_credit"
                  ? { target_id: target }
                  : { reference }),
                client_token: token,
                amount,
                note,
                ...(kind === "bill" ? { due_date: dueDate } : {}),
              },
        ),
      }),
    onSuccess: onSaved,
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    if (canSubmit && !mutation.isPending) mutation.mutate();
  }
  return (
    <form className="settings-form" onSubmit={submit}>
      {kind === "bill" && !matches && (
        <p>
          The bill covers every quantity on this receipt. Enter the invoice
          total before tax.
        </p>
      )}
      {matches && <p>Enter the invoice total before tax.</p>}
      {kind === "payment" && (
        <p>
          Record a payment already made from the configured bank or cash
          account.
        </p>
      )}
      {kind === "refund" && (
        <p>
          Record money already received in the configured bank or cash account.
        </p>
      )}
      {kind === "apply_credit" && (
        <CreditTargetField path={path} selected={target} onSelect={setTarget} />
      )}
      {kind !== "reverse" && (
        <>
          {kind !== "apply_credit" && (
            <label>
              {kind === "payment"
                ? "Payment reference"
                : kind === "refund"
                  ? "Supplier refund reference"
                  : "Supplier document reference"}
              <input
                required
                maxLength={100}
                value={reference}
                onChange={(e) => setReference(e.target.value)}
              />
            </label>
          )}
          <label>
            {kind === "apply_credit" ? "Credit to apply" : "Amount"}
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
      <button className="primary" disabled={mutation.isPending || !canSubmit}>
        {kind === "reverse"
          ? "Confirm reversal"
          : matches
            ? "Post matched bill"
            : `Post ${labels[kind].toLowerCase()}`}
      </button>
    </form>
  );
}

function CreditTargetField({
  path,
  selected,
  onSelect,
}: {
  path: string;
  selected: string;
  onSelect: (id: string) => void;
}) {
  const targetId = useId();
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const query = new URLSearchParams({ search, page: String(page) });
  const targets = useQuery({
    queryKey: ["payables", path, search, page],
    queryFn: ({ signal }) =>
      request<S["SupplierCreditTargetPage"]>(`${path}?${query}`, { signal }),
  });
  function move(next: number) {
    setPage(next);
    onSelect("");
  }
  return (
    <>
      <label>
        Search destination bills
        <input
          type="search"
          value={search}
          maxLength={100}
          onChange={(event) => {
            setSearch(event.target.value);
            move(1);
          }}
        />
      </label>
      {targets.isPending && <Loading />}
      {targets.error && <ErrorNotice error={targets.error} />}
      {targets.data?.count === 0 && (
        <p>No matching outstanding bills for this supplier.</p>
      )}
      <div>
        <label htmlFor={targetId}>Destination bill</label>
        <select
          id={targetId}
          value={selected}
          required
          onChange={(event) => onSelect(event.target.value)}
        >
          <option value="">Select a bill</option>
          {targets.data?.results.map((row) => (
            <option value={row.id} key={row.id}>
              {row.reference} · {amountText(row.outstanding!, row)} outstanding
            </option>
          ))}
        </select>
      </div>
      {(targets.data?.previous || targets.data?.next) && (
        <div className="pagination">
          <button
            type="button"
            className="secondary"
            disabled={!targets.data.previous}
            onClick={() => move(page - 1)}
          >
            Previous bills
          </button>
          <span>Page {page}</span>
          <button
            type="button"
            className="secondary"
            disabled={!targets.data.next}
            onClick={() => move(page + 1)}
          >
            Next bills
          </button>
        </div>
      )}
    </>
  );
}
