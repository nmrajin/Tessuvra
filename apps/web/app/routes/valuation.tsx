import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router";
import { CompanyLookup, type Choice } from "../company-lookup";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import { moneyText, type FinanceSchemas as S } from "../lib/accounting";
const mappings = [
  ["inventory_account", "Inventory asset", "asset"],
  ["clearing_account", "Goods received, not invoiced", "liability"],
  ["issue_account", "Stock consumption expense", "expense"],
  ["variance_account", "Supplier return variance", "expense"],
] as const;
export default function Valuation() {
  const c = useCompany(),
    cache = useQueryClient(),
    [search, setSearch] = useSearchParams(),
    [draftDate, setDraftDate] = useState<string | null>(null),
    [appliedDate, setAppliedDate] = useState(""),
    [page, setPage] = useState(1),
    [postingPage, setPostingPage] = useState(1);
  const allowed = c.permissions.read_finance && c.permissions.read_inventory;
  const path = (suffix: string) =>
    companyPath(c.tenant.id, c.company.id, suffix);
  const setup = useQuery({
    queryKey: ["stock-valuation", c.tenant.id, c.company.id],
    enabled: allowed,
    queryFn: ({ signal }) =>
      request<S["ValuationEnvelope"]>(path("stock-valuation/"), { signal }),
  });
  const ledger = useQuery({
    queryKey: ["finance-setup", c.tenant.id, c.company.id],
    enabled: allowed,
    queryFn: ({ signal }) =>
      request<S["SetupEnvelope"]>(path("ledger/"), { signal }),
  });
  const date = appliedDate || ledger.data?.company_date || "";
  const report = useQuery({
    queryKey: ["stock-values", c.tenant.id, c.company.id, date, page],
    enabled: allowed && !!setup.data?.setup && !!date,
    queryFn: ({ signal }) =>
      request<S["ValueReportRead"]>(
        path(`stock-values/?as_of=${date}&page=${page}`),
        { signal },
      ),
  });
  const source = new URLSearchParams();
  for (const key of ["receipt_id", "document_id"])
    if (search.get(key)) source.set(key, search.get(key)!);
  source.set("page", String(postingPage));
  const postings = useQuery({
    queryKey: ["stock-postings", c.tenant.id, c.company.id, source.toString()],
    enabled: allowed && !!setup.data?.setup,
    queryFn: ({ signal }) =>
      request<S["StockPostingPage"]>(path(`stock-postings/?${source}`), {
        signal,
      }),
  });
  const selected = search.get("posting");
  const detail = useQuery({
    queryKey: ["stock-posting", c.tenant.id, c.company.id, selected],
    enabled: allowed && !!selected,
    queryFn: ({ signal }) =>
      request<S["PostingRead"]>(path(`stock-postings/${selected}/`), {
        signal,
      }),
  });
  if (!allowed)
    return (
      <section className="panel">
        <h1>Finance and inventory read access required</h1>
      </section>
    );
  if (setup.error) return <ErrorNotice error={setup.error} />;
  if (!setup.data) return <Loading />;
  const config = setup.data.setup,
    rows = report.data;
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to="../accounting" relative="path">
            General ledger
          </Link>
          <h1>Stock valuation</h1>
          <p>
            Moving weighted-average cost per warehouse, with linked accounting
            entries.
          </p>
        </div>
      </section>
      <section className="panel document-details">
        <h2>Valuation policy</h2>
        {config ? (
          <>
            <p>
              {config.currency} · {config.decimal_places} decimal places ·
              Active since {new Date(config.created_at).toLocaleDateString()}
            </p>
            {config.cutover_date && (
              <p>Historical cutover date · {config.cutover_date}</p>
            )}
            <dl>
              {mappings.map(([key, label]) => (
                <div key={key}>
                  <dt>{label}</dt>
                  <dd>
                    {config[key].code} · {config[key].name}
                  </dd>
                </div>
              ))}
            </dl>
            <p className="muted small">
              Account mappings are fixed. Receipts use purchase prices before
              tax; freight, tax adjustments, invoice matching and write-downs
              require separate workflows. All stock posting dates use the
              company’s current local date.
            </p>
          </>
        ) : (
          <>
            <p>
              Activation sets permanent account mappings. Every subsequent stock
              transaction and its valuation post together.
            </p>
            {!ledger.data?.ledger ? (
              <p>
                <Link to="../accounting" relative="path">
                  Set up the general ledger and posting accounts first.
                </Link>
              </p>
            ) : c.permissions.configure_finance &&
              c.permissions.manage_inventory ? (
              <Activate
                historical={setup.data.has_stock_history}
                onSaved={async () => {
                  await cache.invalidateQueries({
                    queryKey: ["stock-valuation"],
                  });
                }}
              />
            ) : (
              <p>
                A finance configurator with warehouse management access must
                activate valuation.
              </p>
            )}
          </>
        )}
      </section>
      {config && (
        <>
          <form
            className="panel settings-form"
            onSubmit={(e) => {
              e.preventDefault();
              setAppliedDate(draftDate ?? date);
              setPage(1);
            }}
          >
            <h2>Inventory value and reconciliation</h2>
            <label>
              Valuation as of
              <input
                type="date"
                min={config.cutover_date ?? undefined}
                required
                value={draftDate ?? date}
                onChange={(e) => setDraftDate(e.target.value)}
              />
            </label>
            <button className="primary">Run valuation</button>
          </form>
          {ledger.error && <ErrorNotice error={ledger.error} />}
          {report.error && <ErrorNotice error={report.error} />}
          {report.isPending && <Loading />}
          {rows && (
            <section className="panel document-details">
              <h2>
                As of {rows.as_of} · {rows.currency}
              </h2>
              <p>
                Inventory cost:{" "}
                <strong>
                  {moneyText(rows.total_value, rows.decimal_places)}
                </strong>{" "}
                · Ledger control account:{" "}
                <strong>
                  {moneyText(rows.ledger_value, rows.decimal_places)}
                </strong>
              </p>
              <p role="status">
                {rows.difference === "0.0000"
                  ? "Inventory and ledger reconcile"
                  : `Reconciliation difference: ${moneyText(rows.difference, rows.decimal_places)}`}
              </p>
              <p className="muted small">
                Totals include all pages. Manual journals against the inventory
                account can create a difference.
              </p>
              <div className="table-scroll">
                <table>
                  <caption>Warehouse inventory values</caption>
                  <thead>
                    <tr>
                      {["Warehouse", "Item", "Quantity", "Unit", "Value"].map(
                        (x) => (
                          <th key={x} scope="col">
                            {x}
                          </th>
                        ),
                      )}
                    </tr>
                  </thead>
                  <tbody>
                    {rows.results.map((row) => (
                      <tr key={row.id}>
                        <td>{row.warehouse_code}</td>
                        <td>
                          {row.item_code} · {row.item_name}
                        </td>
                        <td>{row.quantity_after}</td>
                        <td>{row.unit_code}</td>
                        <td>
                          {moneyText(row.value_after, rows.decimal_places)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {rows.count === 0 && <p>No valued stock on this date.</p>}
              <div className="pagination">
                <button
                  className="secondary"
                  disabled={!rows.previous}
                  onClick={() => setPage(page - 1)}
                >
                  Previous values
                </button>
                <span>Page {page}</span>
                <button
                  className="secondary"
                  disabled={!rows.next}
                  onClick={() => setPage(page + 1)}
                >
                  Next values
                </button>
              </div>
            </section>
          )}
          <section className="panel document-details">
            <h2>Stock accounting trail</h2>
            {(search.has("receipt_id") || search.has("document_id")) && (
              <button
                className="text-button"
                onClick={() => {
                  setSearch({});
                  setPostingPage(1);
                }}
              >
                Show all stock postings
              </button>
            )}
            {postings.error && <ErrorNotice error={postings.error} />}
            {postings.isPending && <Loading />}
            {postings.data && (
              <>
                <div className="table-scroll">
                  <table>
                    <caption>Stock postings</caption>
                    <thead>
                      <tr>
                        {[
                          "Source",
                          "Date",
                          "Operation",
                          "Inventory change",
                          "Journal",
                        ].map((x) => (
                          <th key={x} scope="col">
                            {x}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {postings.data.results.map((row) => (
                        <tr key={row.id}>
                          <td>
                            <button
                              className="text-button"
                              onClick={() => {
                                const next = new URLSearchParams(search);
                                next.set("posting", String(row.id));
                                setSearch(next);
                              }}
                            >
                              {row.source_number}
                              {row.is_reversal ? " · Reversal" : ""}
                            </button>
                          </td>
                          <td>{row.posting_date}</td>
                          <td>{row.kind.replaceAll("_", " ")}</td>
                          <td>
                            {moneyText(
                              row.inventory_delta,
                              config.decimal_places,
                            )}
                          </td>
                          <td>
                            {row.journal_id ? (
                              <Link
                                to={`../journals/${row.journal_id}`}
                                relative="path"
                              >
                                {row.journal_number}
                              </Link>
                            ) : (
                              "No journal adjustment"
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                {postings.data.count === 0 && (
                  <p>No stock accounting postings yet.</p>
                )}
                <div className="pagination">
                  <button
                    className="secondary"
                    disabled={!postings.data.previous}
                    onClick={() => setPostingPage(postingPage - 1)}
                  >
                    Previous postings
                  </button>
                  <span>Page {postingPage}</span>
                  <button
                    className="secondary"
                    disabled={!postings.data.next}
                    onClick={() => setPostingPage(postingPage + 1)}
                  >
                    Next postings
                  </button>
                </div>
              </>
            )}
          </section>
        </>
      )}
      {selected && (
        <section
          className="panel document-details"
          aria-label="Selected stock posting"
        >
          <h2>Cost movement detail</h2>
          {detail.error && <ErrorNotice error={detail.error} />}
          {detail.isPending && <Loading />}
          {detail.data && (
            <>
              <p>
                {detail.data.source_number} · {detail.data.posting_date}
                {detail.data.is_reversal ? " · Exact reversal" : ""}
              </p>
              <p>
                {detail.data.receipt_id ? (
                  <Link
                    to={`../valuation?receipt_id=${detail.data.receipt_id}`}
                    relative="path"
                  >
                    All receipt postings
                  </Link>
                ) : detail.data.document_id ? (
                  <Link
                    to={`../stock-documents/${detail.data.document_id}`}
                    relative="path"
                  >
                    Open stock document
                  </Link>
                ) : (
                  "Verified balances carried into valuation on the cutover date."
                )}
              </p>
              <div className="table-scroll">
                <table>
                  <caption>
                    Valued movements for {detail.data.source_number}
                  </caption>
                  <thead>
                    <tr>
                      {[
                        "Warehouse",
                        "Item",
                        "Quantity change",
                        "Value change",
                        "Quantity after",
                        "Value after",
                      ].map((x) => (
                        <th key={x} scope="col">
                          {x}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {detail.data.entries.map((row) => (
                      <tr key={row.id}>
                        <td>{row.warehouse_code}</td>
                        <td>{row.item_code}</td>
                        <td>
                          {row.quantity ?? "—"} {row.unit_code}
                        </td>
                        <td>
                          {moneyText(
                            row.value_delta,
                            config?.decimal_places ?? 4,
                          )}
                        </td>
                        <td>{row.quantity_after}</td>
                        <td>
                          {moneyText(
                            row.value_after,
                            config?.decimal_places ?? 4,
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </section>
      )}
    </>
  );
}
function parseCutover(text: string, buckets: S["CutoverBucketRead"][]) {
  const expected = new Map(
    buckets.map((row) => [`${row.warehouse_code},${row.item_code}`, row]),
  );
  const rows: S["CutoverBucketInputRequest"][] = [];
  for (const [index, line] of text.trim().split(/\r?\n/).entries()) {
    if (
      !line.trim() ||
      (index === 0 &&
        line.trim().toLowerCase() === "warehouse,item,total_value")
    )
      continue;
    const [warehouse, item, value, ...extra] = line
      .split(",")
      .map((field) => field.trim());
    const key = `${warehouse},${item}`;
    const row = expected.get(key);
    if (extra.length || !row || !value || !/^\d+(?:\.\d{1,4})?$/.test(value)) {
      return {
        rows,
        error: `Check the warehouse, item and decimal value on line ${index + 1}.`,
      };
    }
    expected.delete(key);
    rows.push({
      warehouse_id: row.warehouse_id,
      item_id: row.item_id,
      total_value: value,
    });
  }
  return {
    rows,
    error: expected.size
      ? `Enter values for ${expected.size} more warehouse items.`
      : "",
  };
}

function Activate({
  historical,
  onSaved,
}: {
  historical: boolean;
  onSaved: () => Promise<void>;
}) {
  const company = useCompany();
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const [confirmed, setConfirmed] = useState(false);
  const [reference, setReference] = useState("");
  const [offset, setOffset] = useState<Choice>();
  const [costs, setCosts] = useState("");
  const base = companyPath(
    company.tenant.id,
    company.company.id,
    "stock-valuation/",
  );
  const preview = useQuery({
    queryKey: ["stock-cutover", company.tenant.id, company.company.id],
    enabled: historical,
    queryFn: ({ signal }) =>
      request<S["CutoverPreviewRead"]>(base + "cutover/", { signal }),
    staleTime: Infinity,
  });
  const data = preview.data;
  const template = data?.buckets
    .map((row) => `${row.warehouse_code},${row.item_code},`)
    .join("\n");
  const amounts = parseCutover(costs, data?.buckets ?? []);
  const save = useMutation({
    mutationFn: () => {
      const accounts = Object.fromEntries(
        mappings.map(([key]) => [`${key}_id`, choices[key]?.id]),
      );
      const body = historical
        ? {
            accounts,
            last_movement_id: data!.last_movement_id,
            reference,
            offset_id: offset!.id,
            buckets: amounts.rows,
          }
        : accounts;
      return request<S["ValuationSetupRead"]>(
        historical ? base + "cutover/" : base,
        {
          method: "POST",
          body: JSON.stringify(body),
        },
      );
    },
    onSuccess: onSaved,
  });
  const ready =
    !save.isPending &&
    confirmed &&
    mappings.every(([key]) => !!choices[key]) &&
    (!historical ||
      (!!offset &&
        !!data &&
        !preview.isFetching &&
        !!reference.trim() &&
        !amounts.error));
  return (
    <form
      className="settings-form"
      onSubmit={(e) => {
        e.preventDefault();
        if (ready) save.mutate();
      }}
    >
      <h3>
        {historical
          ? "Migrate existing stock into valuation"
          : "Activate stock valuation"}
      </h3>
      {mappings.map(([key, label, kind]) => (
        <div key={key}>
          <CompanyLookup
            endpoint={`accounts/?active=true&kind=${kind}`}
            label={label}
            onSelect={(row) => setChoices({ ...choices, [key]: row })}
          />
          <p role="status">
            Selected {label.toLowerCase()}:{" "}
            {choices[key]
              ? `${choices[key].code} · ${choices[key].name}`
              : "None"}
          </p>
        </div>
      ))}
      {historical && (
        <>
          <p>
            Use the verified total cost of the current quantity in each
            warehouse item. The cutover keeps existing movements and quantities
            and posts only the difference from the inventory control account in
            the ledger.
          </p>
          <CompanyLookup
            endpoint="accounts/?active=true&kind=equity"
            label="Cutover equity account"
            onSelect={setOffset}
          />
          <p role="status">
            Selected equity account · {offset?.code ?? "None"}
          </p>
          <label>
            Cutover reference
            <input
              required
              maxLength={160}
              value={reference}
              onChange={(e) => setReference(e.target.value)}
            />
          </label>
          {preview.isPending && <Loading />}
          {preview.error && <ErrorNotice error={preview.error} />}
          {data && (
            <>
              <p>
                {data.buckets.length} warehouse items with stock ·{" "}
                {data.currency}
              </p>
              {data.buckets.length > 0 && (
                <>
                  <details>
                    <summary>Review recorded quantities</summary>
                    <div className="table-scroll">
                      <table>
                        <caption>Cutover quantity snapshot</caption>
                        <thead>
                          <tr>
                            {["Warehouse", "Item", "On hand", "Unit"].map(
                              (label) => (
                                <th key={label} scope="col">
                                  {label}
                                </th>
                              ),
                            )}
                          </tr>
                        </thead>
                        <tbody>
                          {data.buckets.map((row) => (
                            <tr key={`${row.warehouse_id}:${row.item_id}`}>
                              <td>{row.warehouse_code}</td>
                              <td>{row.item_code}</td>
                              <td>{row.quantity}</td>
                              <td>{row.unit_code}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </details>
                  <a
                    className="secondary"
                    href={`data:text/csv;charset=utf-8,${encodeURIComponent("warehouse,item,total_value\n" + template)}`}
                    download="valuation-cutover.csv"
                  >
                    Download value template
                  </a>
                  <label>
                    Warehouse item values (CSV)
                    <textarea
                      required
                      maxLength={1_000_000}
                      rows={5}
                      value={costs}
                      onChange={(e) => setCosts(e.target.value)}
                    />
                  </label>
                  {costs && amounts.error && (
                    <p role="status">{amounts.error}</p>
                  )}
                </>
              )}
              <button
                type="button"
                className="secondary"
                disabled={save.isPending || preview.isFetching}
                onClick={async () => {
                  const refreshed = await preview.refetch();
                  if (refreshed.isSuccess) {
                    setCosts("");
                    setConfirmed(false);
                    save.reset();
                  }
                }}
              >
                Reload stock snapshot and clear values
              </button>
            </>
          )}
        </>
      )}
      <label className="checkbox-label">
        <input
          type="checkbox"
          checked={confirmed}
          onChange={(e) => setConfirmed(e.target.checked)}
        />
        {historical
          ? "I have verified the quantities, costs and permanent account mappings."
          : "I have reviewed these permanent account mappings."}
      </label>
      {save.error && <ErrorNotice error={save.error} />}
      <button className="primary" disabled={!ready}>
        {save.isPending
          ? "Activating…"
          : historical
            ? "Post valuation cutover"
            : "Activate valuation"}
      </button>
    </form>
  );
}
