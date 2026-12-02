import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router";
import { CompanyLookup, type Choice } from "../company-lookup";
import { ErrorNotice, Loading, useCompany } from "../components";
import {
  invalidateStockAccounting,
  moneyText,
  type FinanceSchemas as S,
} from "../lib/accounting";
import { companyPath, request } from "../lib/api";

const accountFields = [
  ["receivable_account", "Receivables control account", "asset"],
  ["revenue_account", "Sales revenue account", "income"],
  ["bank_account", "Collection bank or cash account", "asset"],
] as const;

type Entry = S["ReceivableRead"];
type Mode = "invoice" | "collection" | "refund" | "apply_credit" | "reverse";

const documentLabels = {
  invoice: "Invoice",
  collection: "Collection",
  credit: "Credit note",
  refund: "Refund",
  apply_credit: "Credit application",
  service_credit: "Service credit",
} satisfies Record<Entry["kind"], string>;

const postingLabels: Record<Mode, string> = {
  invoice: "Post customer invoice",
  collection: "Post collection",
  refund: "Post refund",
  apply_credit: "Apply credit",
  reverse: "Confirm customer reversal",
};

function amount(
  value: string,
  data: { decimal_places: number; currency: string },
) {
  return `${moneyText(value, data.decimal_places)} ${data.currency}`;
}

export default function CustomerAccounting() {
  const company = useCompany();
  const cache = useQueryClient();
  const [params, setParams] = useSearchParams();
  const page = Math.max(1, Number.parseInt(params.get("page") ?? "", 10) || 1);
  const search = params.get("search")?.slice(0, 100) ?? "";
  const openOnly = params.get("open") === "1";
  const creditOnly = params.get("credits") === "1";
  const entry = params.get("entry");
  const fulfillment = params.get("fulfillment");
  const invoice = params.get("invoice");
  const create = params.has("new");
  const scope = [company.tenant.id, company.company.id];
  const path = (route: string) =>
    companyPath(company.tenant.id, company.company.id, route);
  const allowed =
    company.permissions.read_finance && company.permissions.read_receivables;
  const finance = company.configuration.payload.modules.includes("finance");
  const listMode = !entry && !fulfillment && !create;
  const updateList = (filters: Record<string, string>) => {
    const next = new URLSearchParams(params);
    for (const [name, value] of Object.entries(filters)) {
      if (value) next.set(name, value);
      else next.delete(name);
    }
    setParams(next, { replace: true });
  };
  const setup = useQuery({
    queryKey: ["receivable-setup", ...scope],
    queryFn: ({ signal }) =>
      request<S["ReceivableSetupEnvelope"]>(path("receivable-setup/"), {
        signal,
      }),
    enabled: allowed,
  });
  const summary = useQuery({
    queryKey: ["receivable-summary", ...scope],
    queryFn: ({ signal }) =>
      request<S["ReceivableSummaryRead"]>(path("receivables/summary/"), {
        signal,
      }),
    enabled: allowed && listMode && !invoice && !!setup.data?.setup,
  });
  const filters = new URLSearchParams({ search, page: String(page) });
  if (invoice) filters.set("invoice_id", invoice);
  else if (creditOnly) filters.set("credit_only", "true");
  else if (openOnly) filters.set("open_only", "true");
  const history = useQuery({
    queryKey: ["receivables", ...scope, filters.toString()],
    queryFn: ({ signal }) =>
      request<S["ReceivablePage"]>(path(`receivables/?${filters}`), { signal }),
    enabled: allowed && listMode && !!setup.data?.setup,
  });
  const detail = useQuery({
    queryKey: ["receivable", ...scope, entry],
    queryFn: ({ signal }) =>
      request<S["ReceivableDetailRead"]>(
        path(`receivables/${encodeURIComponent(entry!)}/`),
        { signal },
      ),
    enabled: allowed && !!entry,
  });
  const previewPath = path(
    `receivables/fulfillments/${encodeURIComponent(fulfillment ?? "")}/`,
  );
  const preview = useQuery({
    queryKey: ["receivable-preview", ...scope, fulfillment],
    queryFn: ({ signal }) =>
      request<S["InvoicePreviewRead"]>(previewPath, { signal }),
    enabled: allowed && !!fulfillment && !!setup.data?.setup,
  });
  const saved = async (row: Entry) => {
    setParams({ entry: row.id }, { replace: true });
    await Promise.all([
      ...[
        "receivable",
        "receivables",
        "receivable-summary",
        "receivable-credit-targets",
        "receivable-preview",
        "customer-return-source",
        "lookup",
        "finance-journals",
        "finance-journal",
        "finance-trial",
        "activity",
      ].map((key) => cache.invalidateQueries({ queryKey: [key, ...scope] })),
      ...(row.kind === "credit"
        ? [
            invalidateStockAccounting(cache),
            ...["stock", "stock-documents", "stock-document"].map((key) =>
              cache.invalidateQueries({ queryKey: [key, ...scope] }),
            ),
          ]
        : []),
    ]);
  };

  if (!allowed) {
    return (
      <section className="panel">
        <h1>Customer accounting access required</h1>
      </section>
    );
  }
  if (setup.error) return <ErrorNotice error={setup.error} />;
  if (!setup.data) return <Loading />;
  if (!setup.data.setup) {
    return (
      <section className="panel document-details">
        <h1>Customer accounting</h1>
        <p>
          Configure a receivables control account, a revenue account and a bank
          or cash account.
        </p>
        <p>
          <Link to="../accounting" relative="path">
            Open general ledger setup
          </Link>
        </p>
        {finance && company.permissions.configure_finance && (
          <SetupForm
            path={path("receivable-setup/")}
            onSaved={() =>
              cache.invalidateQueries({
                queryKey: ["receivable-setup", ...scope],
              })
            }
          />
        )}
      </section>
    );
  }
  const canInvoice = finance && company.permissions.invoice_customers;
  if (detail.error || preview.error) {
    return (
      <>
        <p>
          <Link to="?">Customer accounting</Link>
        </p>
        <ErrorNotice error={detail.error || preview.error} />
      </>
    );
  }
  if (entry) {
    if (!detail.data) return <Loading />;
    return (
      <EntryDetail
        key={entry}
        row={detail.data}
        path={path}
        finance={finance}
        onSaved={saved}
      />
    );
  }
  if (fulfillment || create) {
    return (
      <section className="panel document-details">
        <p>
          <Link to="?">Customer accounting</Link>
        </p>
        <h1>Customer invoice</h1>
        {preview.data ? (
          <>
            <p>
              {preview.data.source.customer_name} · {preview.data.source.number}
            </p>
            <InvoiceAmounts lines={preview.data.lines} totals={preview.data} />
            {preview.data.invoice_id ? (
              <p>
                <Link to={`?entry=${preview.data.invoice_id}`}>
                  Open the posted invoice
                </Link>
              </p>
            ) : canInvoice && Number(preview.data.amount) > 0 ? (
              <PostingForm
                key={fulfillment}
                mode="invoice"
                path={previewPath}
                postingDate={setup.data.posting_date}
                onSaved={saved}
              />
            ) : (
              <p>
                {Number(preview.data.amount) === 0
                  ? "This fulfillment has a zero invoice amount."
                  : "Invoice posting is unavailable for your current access."}
              </p>
            )}
          </>
        ) : fulfillment ? (
          <Loading />
        ) : canInvoice ? (
          <CompanyLookup
            endpoint="receivables/fulfillments/"
            label="Delivered orders"
            onSelect={(row) => setParams({ fulfillment: row.id })}
          />
        ) : (
          <p>Invoice posting is unavailable for your current access.</p>
        )}
      </section>
    );
  }

  return (
    <>
      <section className="page-heading">
        <div>
          <h1>{invoice ? "Invoice activity" : "Customer accounting"}</h1>
          {!invoice && (
            <Link to="../receivables-aging" relative="path">
              Customer aging report
            </Link>
          )}
          {invoice && (
            <Link to={`?entry=${encodeURIComponent(invoice)}`}>
              Back to invoice
            </Link>
          )}
        </div>
        {canInvoice && !invoice && (
          <Link className="primary" to="?new">
            New customer invoice
          </Link>
        )}
      </section>
      {summary.error && <ErrorNotice error={summary.error} />}
      {summary.data && !invoice && (
        <section className="panel document-details">
          <h2>Receivables balance</h2>
          <dl>
            <dt>Net receivables</dt>
            <dd>{amount(summary.data.total, summary.data)}</dd>
            <dt>Overdue</dt>
            <dd>{amount(summary.data.overdue, summary.data)}</dd>
            <dt>Customer credits</dt>
            <dd>{amount(summary.data.customer_credits, summary.data)}</dd>
            <dt>Receivables control account</dt>
            <dd>{amount(summary.data.ledger_total, summary.data)}</dd>
            <dt>Reconciliation difference</dt>
            <dd>{amount(summary.data.difference, summary.data)}</dd>
          </dl>
        </section>
      )}
      <section className="panel document-details">
        <label>
          Search customer documents
          <input
            type="search"
            value={search}
            maxLength={100}
            onChange={(event) => {
              updateList({ search: event.target.value, page: "" });
            }}
          />
        </label>
        {!invoice && (
          <div className="form-actions">
            <label className="inline-check">
              <input
                type="checkbox"
                checked={openOnly && !creditOnly}
                onChange={(event) =>
                  updateList({
                    open: event.target.checked ? "1" : "",
                    credits: "",
                    page: "",
                  })
                }
              />
              Open invoices only
            </label>
            <label className="inline-check">
              <input
                type="checkbox"
                checked={creditOnly}
                onChange={(event) =>
                  updateList({
                    credits: event.target.checked ? "1" : "",
                    open: "",
                    page: "",
                  })
                }
              />
              Customer credits only
            </label>
          </div>
        )}
        {history.error && <ErrorNotice error={history.error} />}
        {history.isPending && <Loading />}
        {history.data && (
          <>
            <div className="table-scroll">
              <table>
                <caption>Customer transactions</caption>
                <thead>
                  <tr>
                    {[
                      "Reference",
                      "Customer",
                      "Type",
                      "Amount",
                      "Outstanding",
                    ].map((label) => (
                      <th key={label} scope="col">
                        {label}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {history.data.results.map((row) => (
                    <tr key={row.id}>
                      <th scope="row">
                        <Link to={`?entry=${row.id}`}>{row.reference}</Link>
                      </th>
                      <td>{row.customer_name}</td>
                      <td>
                        {documentLabels[row.kind]}
                        {row.reverses_id ? " reversal" : ""}
                      </td>
                      <td>{amount(row.amount, row)}</td>
                      <td>
                        {row.outstanding === null
                          ? "—"
                          : amount(row.outstanding, row)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {history.data.count === 0 && (
              <p>No matching customer transactions.</p>
            )}
            <div className="pagination">
              <button
                className="secondary"
                disabled={!history.data.previous}
                onClick={() => updateList({ page: String(page - 1) })}
              >
                Previous transactions
              </button>
              <span>Page {page}</span>
              <button
                className="secondary"
                disabled={!history.data.next}
                onClick={() => updateList({ page: String(page + 1) })}
              >
                Next transactions
              </button>
            </div>
          </>
        )}
      </section>
    </>
  );
}

function SetupForm({
  path,
  onSaved,
}: {
  path: string;
  onSaved: () => Promise<void>;
}) {
  const [accounts, setAccounts] = useState<
    Partial<Record<(typeof accountFields)[number][0], Choice>>
  >({});
  const save = useMutation({
    mutationFn: () =>
      request<S["ReceivableSetupRead"]>(path, {
        method: "POST",
        body: JSON.stringify(
          Object.fromEntries(
            accountFields.map(([field]) => [
              `${field}_id`,
              accounts[field]?.id,
            ]),
          ),
        ),
      }),
    onSuccess: onSaved,
  });
  return (
    <form
      className="settings-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (!save.isPending) save.mutate();
      }}
    >
      {accountFields.map(([field, label, kind]) => (
        <div key={field}>
          <CompanyLookup
            endpoint={`accounts/?active=true&kind=${kind}`}
            label={label}
            onSelect={(row) =>
              setAccounts((current) => ({ ...current, [field]: row }))
            }
          />
          <p role="status">
            {label} · {accounts[field]?.code ?? "Choose an account"}
          </p>
        </div>
      ))}
      {save.error && <ErrorNotice error={save.error} />}
      <button
        className="primary"
        disabled={
          save.isPending || accountFields.some(([field]) => !accounts[field])
        }
      >
        Configure customer accounts
      </button>
    </form>
  );
}

function InvoiceAmounts({
  lines,
  totals,
}: Pick<S["InvoicePreviewRead"], "lines"> & {
  totals: {
    amount: string;
    currency: string;
    decimal_places: number;
  };
}) {
  return (
    <div className="table-scroll">
      <table>
        <caption>Invoiced quantities and prices</caption>
        <thead>
          <tr>
            {["Item", "Quantity", "Unit price", "Amount"].map((label) => (
              <th key={label} scope="col">
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {lines.map((line) => (
            <tr key={line.item}>
              <th scope="row">{line.item}</th>
              <td>
                {line.quantity} {line.unit}
              </td>
              <td>{line.unit_price}</td>
              <td>{amount(line.amount, totals)}</td>
            </tr>
          ))}
        </tbody>
        <tfoot>
          <tr>
            <th colSpan={3} scope="row">
              Total before tax
            </th>
            <td>{amount(totals.amount, totals)}</td>
          </tr>
        </tfoot>
      </table>
    </div>
  );
}

function EntryDetail({
  row,
  path,
  finance,
  onSaved,
}: {
  row: S["ReceivableDetailRead"];
  path: (route: string) => string;
  finance: boolean;
  onSaved: (entry: Entry) => Promise<void>;
}) {
  const company = useCompany();
  const [mode, setMode] = useState<Mode | "return" | null>(null);
  const isInvoice = row.kind === "invoice";
  const active = !row.reverses_id && !row.reversal_id;
  const hasCredit =
    active && finance && isInvoice && Number(row.outstanding) < 0;
  const actionRoutes = {
    invoice: "",
    collection: "collections",
    refund: "refunds",
    apply_credit: "credit-applications",
    reverse: "reverse",
  } satisfies Record<Mode, string>;
  return (
    <section className="panel document-details">
      <p>
        <Link to="?">Customer accounting</Link>
      </p>
      <h1>
        {documentLabels[row.kind]} {row.reference}
        {row.reverses_id ? " reversal" : ""}
      </h1>
      <p>
        {row.customer_name} · {row.fulfillment_number ?? "Opening balance"}
      </p>
      {row.customer_address && (
        <p className="preserve-text">{row.customer_address}</p>
      )}
      <dl>
        <dt>Posted</dt>
        <dd>{row.entry_date}</dd>
        {row.due_date && (
          <>
            <dt>Due date</dt>
            <dd>{row.due_date}</dd>
          </>
        )}
        <dt>Amount</dt>
        <dd>{amount(row.amount, row)}</dd>
        {row.outstanding !== null && (
          <>
            <dt>
              {Number(row.outstanding) < 0 ? "Available credit" : "Outstanding"}
            </dt>
            <dd>{amount(row.outstanding.replace(/^-/, ""), row)}</dd>
          </>
        )}
      </dl>
      {row.lines.length > 0 && (
        <InvoiceAmounts lines={row.lines} totals={row} />
      )}
      {!!row.returned_lines?.length && (
        <ul aria-label="Returned stock">
          {row.returned_lines.map((line) => (
            <li key={line.item}>
              {line.item} · {line.quantity} {line.unit}
            </li>
          ))}
        </ul>
      )}
      {row.stock_return_id && company.permissions.read_inventory && (
        <p>
          <Link
            to={`../stock-documents/${row.stock_return_id}`}
            relative="path"
          >
            Open stock return {row.stock_return_number}
          </Link>
        </p>
      )}
      {row.note && <p className="preserve-text">{row.note}</p>}
      <p>
        <Link to={`../journals/${row.journal_id}`} relative="path">
          Open journal
        </Link>
      </p>
      {company.permissions.read_sales && row.order_id && (
        <p>
          <Link to={`../sales-orders?order=${row.order_id}`} relative="path">
            Open sales order {row.order_number}
          </Link>
        </p>
      )}
      {row.invoice_id && (
        <p>
          <Link to={`?entry=${row.invoice_id}`}>Open related invoice</Link>
        </p>
      )}
      {row.target_invoice_id && (
        <p>
          <Link to={`?entry=${row.target_invoice_id}`}>
            Open destination invoice
          </Link>
        </p>
      )}
      {row.reversal_id && (
        <p>
          <Link to={`?entry=${row.reversal_id}`}>Open reversal</Link>
        </p>
      )}
      {row.reverses_id && (
        <p>
          <Link to={`?entry=${row.reverses_id}`}>Open original document</Link>
        </p>
      )}
      {isInvoice && !row.reverses_id && (
        <p>
          <Link to={`?invoice=${row.id}`}>View invoice activity</Link>
        </p>
      )}
      <div className="form-actions">
        {active &&
          finance &&
          isInvoice &&
          company.permissions.collect_receivables &&
          Number(row.outstanding) > 0 && (
            <button className="primary" onClick={() => setMode("collection")}>
              Record collection
            </button>
          )}
        {hasCredit && company.permissions.refund_customers && (
          <button className="secondary" onClick={() => setMode("refund")}>
            Record refund
          </button>
        )}
        {hasCredit && company.permissions.apply_customer_credit && (
          <button className="secondary" onClick={() => setMode("apply_credit")}>
            Apply credit to another invoice
          </button>
        )}
        {active &&
          isInvoice &&
          row.has_dispatch &&
          finance &&
          company.configuration.payload.modules.includes("inventory") &&
          company.permissions.return_customers &&
          company.permissions.read_inventory && (
            <button className="secondary" onClick={() => setMode("return")}>
              Record customer return
            </button>
          )}
        {active &&
          company.permissions.reverse_receivables &&
          (!row.stock_return_id ||
            (company.permissions.reverse_stock &&
              company.permissions.read_inventory)) && (
            <button className="secondary" onClick={() => setMode("reverse")}>
              Reverse customer transaction
            </button>
          )}
      </div>
      {mode === "return" ? (
        <CustomerReturnForm
          path={path(`receivables/${row.id}/returns/`)}
          invoice={row.id}
          onSaved={onSaved}
          onCancel={() => setMode(null)}
        />
      ) : (
        mode && (
          <PostingForm
            key={mode}
            mode={mode}
            path={path(`receivables/${row.id}/${actionRoutes[mode]}/`)}
            onSaved={onSaved}
            onCancel={() => setMode(null)}
          />
        )
      )}
    </section>
  );
}

function CustomerReturnForm({
  path,
  invoice,
  onSaved,
  onCancel,
}: {
  path: string;
  invoice: string;
  onSaved: (row: Entry) => Promise<void>;
  onCancel: () => void;
}) {
  const company = useCompany();
  const [token] = useState(() => crypto.randomUUID());
  const [quantities, setQuantities] = useState<Record<string, string>>({});
  const [note, setNote] = useState("");
  const source = useQuery({
    queryKey: [
      "customer-return-source",
      company.tenant.id,
      company.company.id,
      invoice,
    ],
    queryFn: ({ signal }) =>
      request<S["CustomerReturnSource"]>(path, { signal }),
  });
  const lines =
    source.data?.lines.filter((line) => Number(line.returnable) > 0) ?? [];
  const selected = lines.filter((line) => quantities[line.id]?.trim());
  const save = useMutation({
    mutationFn: () =>
      request<Entry>(path, {
        method: "POST",
        body: JSON.stringify({
          client_token: token,
          note,
          lines: selected.map((line) => ({
            dispatch_line_id: line.id,
            quantity: quantities[line.id].trim(),
          })),
        }),
      }),
    onSuccess: onSaved,
  });
  if (source.error) return <ErrorNotice error={source.error} />;
  if (!source.data) return <Loading />;
  if (lines.length === 0)
    return <p>All dispatched quantities on this invoice have been returned.</p>;
  return (
    <form
      className="settings-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (selected.length && !save.isPending) save.mutate();
      }}
    >
      <p>Restock saleable goods in warehouse {source.data.warehouse}.</p>
      {lines.map((line) => (
        <label key={line.id}>
          Return quantity for {line.item}
          <input
            inputMode="decimal"
            maxLength={19}
            value={quantities[line.id] ?? ""}
            onChange={(event) =>
              setQuantities({ ...quantities, [line.id]: event.target.value })
            }
            aria-describedby={`remaining-${line.id}`}
          />
          <span id={`remaining-${line.id}`}>
            {line.returnable} {line.unit} remaining
          </span>
        </label>
      ))}
      <label>
        Return reason
        <textarea
          required
          maxLength={1000}
          value={note}
          onChange={(event) => setNote(event.target.value)}
        />
      </label>
      {save.error && <ErrorNotice error={save.error} />}
      <div className="form-actions">
        <button
          className="primary"
          disabled={selected.length === 0 || save.isPending}
        >
          Post return and credit note
        </button>
        <button
          type="button"
          className="secondary"
          onClick={onCancel}
          disabled={save.isPending}
        >
          Discard return
        </button>
      </div>
    </form>
  );
}

function PostingForm({
  mode,
  path,
  postingDate,
  onSaved,
  onCancel,
}: {
  mode: Mode;
  path: string;
  postingDate?: string;
  onSaved: (row: Entry) => Promise<void>;
  onCancel?: () => void;
}) {
  const [token] = useState(() => crypto.randomUUID());
  const save = useMutation({
    mutationFn: (fields: FormData) =>
      request<Entry>(path, {
        method: "POST",
        body: JSON.stringify({
          ...Object.fromEntries(fields),
          client_token: token,
        }),
      }),
    onSuccess: onSaved,
  });
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!save.isPending) save.mutate(new FormData(event.currentTarget));
  };
  return (
    <form className="settings-form" onSubmit={submit}>
      {mode === "invoice" && (
        <label>
          Customer invoice due date
          <input
            type="date"
            name="due_date"
            min={postingDate}
            defaultValue={postingDate}
            required
          />
        </label>
      )}
      {(mode === "collection" || mode === "refund") && (
        <label>
          {mode === "refund"
            ? "Refund payment reference"
            : "Collection reference"}
          <input name="reference" maxLength={100} required />
        </label>
      )}
      {mode === "refund" && (
        <p>Use the reference from the settled bank or cash payment.</p>
      )}
      {mode === "apply_credit" && <CreditTargetField path={path} />}
      {(mode === "collection" ||
        mode === "refund" ||
        mode === "apply_credit") && (
        <label>
          {mode === "collection"
            ? "Amount collected"
            : mode === "refund"
              ? "Amount refunded"
              : "Credit to apply"}
          <input name="amount" inputMode="decimal" maxLength={25} required />
        </label>
      )}
      <label>
        {mode === "reverse" ? "Customer reversal reason" : "Note"}
        <textarea name="note" maxLength={1000} required={mode === "reverse"} />
      </label>
      {save.error && <ErrorNotice error={save.error} />}
      <div className="form-actions">
        <button className="primary" disabled={save.isPending}>
          {postingLabels[mode]}
        </button>
        {onCancel && (
          <button
            type="button"
            className="secondary"
            disabled={save.isPending}
            onClick={onCancel}
          >
            Cancel
          </button>
        )}
      </div>
    </form>
  );
}

function CreditTargetField({ path }: { path: string }) {
  const company = useCompany();
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState("");
  const query = new URLSearchParams({ search, page: String(page) });
  const targets = useQuery({
    queryKey: [
      "receivable-credit-targets",
      company.tenant.id,
      company.company.id,
      path,
      search,
      page,
    ],
    queryFn: ({ signal }) =>
      request<S["CreditTargetPage"]>(`${path}?${query}`, { signal }),
  });
  const move = (next: number) => {
    setPage(next);
    setSelected("");
  };
  return (
    <>
      <label>
        Search destination invoices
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
        <p>No matching outstanding invoices for this customer.</p>
      )}
      <label>
        Destination invoice
        <select
          name="target_id"
          value={selected}
          required
          onChange={(event) => setSelected(event.target.value)}
        >
          <option value="">Select an invoice</option>
          {targets.data?.results.map((row) => (
            <option value={row.id} key={row.id}>
              {row.reference} · {amount(row.outstanding ?? "0", row)}{" "}
              outstanding
            </option>
          ))}
        </select>
      </label>
      {(targets.data?.previous || targets.data?.next) && (
        <div className="form-actions">
          <button
            type="button"
            className="secondary"
            disabled={!targets.data.previous}
            onClick={() => move(page - 1)}
          >
            Previous invoices
          </button>
          <button
            type="button"
            className="secondary"
            disabled={!targets.data.next}
            onClick={() => move(page + 1)}
          >
            Next invoices
          </button>
        </div>
      )}
    </>
  );
}
