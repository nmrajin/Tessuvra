import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router";
import { CompanyLookup, type Choice } from "../company-lookup";
import { ErrorNotice, Loading, useCompany } from "../components";
import { moneyText, type FinanceSchemas as S } from "../lib/accounting";
import { companyPath, request } from "../lib/api";

const statusText = {
  open: "Open",
  closed: "Reconciled",
  void: "Voided",
} as const;
const decimalPattern = /^-?\d{1,20}(\.\d{1,4})?$/;
const pathQuery = (page: number, search = "") =>
  new URLSearchParams({ page: String(page), search });
const post = (body: unknown) => ({
  method: "POST",
  body: JSON.stringify(body),
});

function useBankScope() {
  const company = useCompany();
  const scope = ["bank-reconciliation", company.tenant.id, company.company.id];
  const path = (suffix: string) =>
    companyPath(company.tenant.id, company.company.id, suffix);
  return { company, scope, path };
}

export default function BankReconciliation() {
  const { company, scope, path } = useBankScope();
  const [params, setParams] = useSearchParams();
  const [page, setPage] = useState(1);
  const [search, setSearch] = useState("");
  const cache = useQueryClient();
  const selected = params.get("statement");
  const importing = params.get("import") === "1";
  const allowed = company.permissions.read_finance;
  const canEdit =
    company.permissions.reconcile_bank &&
    company.configuration.payload.modules.includes("finance");
  const ledger = useQuery({
    queryKey: ["finance-setup", company.tenant.id, company.company.id],
    enabled: allowed,
    queryFn: ({ signal }) =>
      request<S["SetupEnvelope"]>(path("ledger/"), { signal }),
  });
  const statements = useQuery({
    queryKey: [...scope, "list", page, search],
    enabled: allowed && !!ledger.data?.ledger,
    queryFn: ({ signal }) =>
      request<S["BankStatementPage"]>(
        path(`bank-statements/?${pathQuery(page, search)}`),
        { signal },
      ),
  });
  if (!allowed)
    return (
      <section className="panel">
        <h1>Finance read access required</h1>
      </section>
    );
  return (
    <>
      <section className="page-heading">
        <div>
          <h1>Bank reconciliation</h1>
          <p>Match bank statement transactions to posted ledger lines.</p>
        </div>
        <Link to="../accounting" relative="path">
          General ledger
        </Link>
      </section>
      {ledger.error && <ErrorNotice error={ledger.error} />}
      {ledger.isPending && <Loading />}
      {ledger.data && !ledger.data.ledger && (
        <p>Set up the general ledger to import bank statements.</p>
      )}
      {canEdit && ledger.data?.ledger && (
        <button
          className="secondary"
          aria-expanded={importing}
          onClick={() => setParams(importing ? {} : { import: "1" })}
        >
          Import bank statement
        </button>
      )}
      {importing && canEdit && ledger.data?.ledger && (
        <ImportForm
          date={ledger.data.company_date}
          currency={ledger.data.ledger.currency}
          precision={ledger.data.ledger.decimal_places}
          onSaved={async (row) => {
            await cache.invalidateQueries({ queryKey: scope });
            setPage(1);
            setSearch("");
            setParams({ statement: row.id });
          }}
        />
      )}
      {selected && (
        <StatementPanel key={selected} id={selected} canEdit={canEdit} />
      )}
      {ledger.data?.ledger && (
        <section className="panel document-details">
          <h2>Bank statements</h2>
          <label>
            Search bank statements
            <input
              type="search"
              maxLength={100}
              value={search}
              onChange={(event) => {
                setSearch(event.target.value);
                setPage(1);
              }}
            />
          </label>
          {statements.isPending && <Loading />}
          {statements.error && <ErrorNotice error={statements.error} />}
          {statements.data?.count === 0 && <p>No bank statements found.</p>}
          {!!statements.data?.results.length && (
            <div className="table-scroll">
              <table>
                <caption className="sr-only">Bank statement history</caption>
                <thead>
                  <tr>
                    <th scope="col">Statement</th>
                    <th scope="col">Account</th>
                    <th scope="col">Through</th>
                    <th scope="col">Status</th>
                  </tr>
                </thead>
                <tbody>
                  {statements.data.results.map((row) => (
                    <tr key={row.id}>
                      <td>
                        <Link to={`?statement=${row.id}`}>{row.reference}</Link>
                      </td>
                      <td>
                        {row.account.code} · {row.account.name}
                      </td>
                      <td>{row.ends_on}</td>
                      <td>{statusText[row.status]}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <Pagination
            page={page}
            data={statements.data}
            onPage={setPage}
            label="statements"
          />
        </section>
      )}
    </>
  );
}

function Pagination({
  page,
  data,
  onPage,
  label,
}: {
  page: number;
  data?: { previous: string | null; next: string | null };
  onPage: (page: number) => void;
  label: string;
}) {
  if (!data?.previous && !data?.next) return null;
  return (
    <div className="pagination">
      <button
        className="secondary"
        type="button"
        disabled={!data.previous}
        onClick={() => onPage(page - 1)}
      >
        Previous {label}
      </button>
      <span>Page {page}</span>
      <button
        className="secondary"
        type="button"
        disabled={!data.next}
        onClick={() => onPage(page + 1)}
      >
        Next {label}
      </button>
    </div>
  );
}

function statementLines(value: string): S["BankMovementInputRequest"][] {
  const rows = value.split(/\r?\n/).filter((line) => line.trim());
  if (rows.length > 500)
    throw new Error("Use up to 500 statement transactions.");
  return rows.map((line, index) => {
    const [entry_date, reference, amount, ...extra] = line
      .split("\t")
      .map((part) => part.trim());
    if (
      !/^\d{4}-\d{2}-\d{2}$/.test(entry_date) ||
      !reference ||
      !decimalPattern.test(amount ?? "") ||
      extra.length
    ) {
      throw new Error(
        `Check the three tab-separated fields on row ${index + 1}.`,
      );
    }
    return { entry_date, reference, amount };
  });
}

function ImportForm({
  date,
  currency,
  precision,
  onSaved,
}: {
  date: string;
  currency: string;
  precision: number;
  onSaved: (row: S["BankStatementRead"]) => Promise<void>;
}) {
  const { path } = useBankScope();
  const [account, setAccount] = useState<Choice>();
  const [token] = useState(() => crypto.randomUUID());
  const [source, setSource] = useState<"paste" | "csv">("paste");
  const [startsOn, setStartsOn] = useState("");
  const [endsOn, setEndsOn] = useState(date);
  const [pastedLines, setPastedLines] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const csvPath = path("bank-statements/csv/");
  const preview = useMutation({
    mutationFn: (file: File) => {
      const body = new FormData();
      body.set("file", file);
      body.set("starts_on", startsOn);
      body.set("ends_on", endsOn);
      return request<S["BankCsvPreview"]>(csvPath, { method: "POST", body });
    },
  });
  const reviewed = preview.data?.issues.length === 0 ? preview.data : undefined;
  const save = useMutation({
    mutationFn: (fields: FormData) => {
      const lines =
        source === "csv" ? reviewed!.lines : statementLines(pastedLines);
      const body: S["BankStatementInputRequest"] = {
        account_id: account!.id,
        client_token: token,
        reference: String(fields.get("reference")),
        starts_on: startsOn,
        ends_on: endsOn,
        opening_balance: String(fields.get("opening_balance")),
        closing_balance: String(fields.get("closing_balance")),
        lines,
      };
      return request<S["BankStatementRead"]>(
        path("bank-statements/"),
        post(body),
      );
    },
    onSuccess: onSaved,
  });
  const waiting = preview.isPending || save.isPending;
  const canSave = !!account && !waiting && (source === "paste" || !!reviewed);
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (canSave) save.mutate(new FormData(event.currentTarget));
  }
  return (
    <section className="panel document-details">
      <h2>Import a bank statement</h2>
      <form className="settings-form" onSubmit={submit}>
        <CompanyLookup
          endpoint="accounts/?active=true&kind=asset"
          label="Bank ledger accounts"
          onSelect={setAccount}
        />
        {account && (
          <p>
            Selected account{" "}
            <strong>
              {account.code} · {account.name}
            </strong>
          </p>
        )}
        <label>
          Statement reference
          <input name="reference" required maxLength={100} />
        </label>
        <label>
          Statement start date
          <input
            type="date"
            required
            max={date}
            value={startsOn}
            disabled={waiting}
            onChange={(event) => {
              setStartsOn(event.target.value);
              preview.reset();
            }}
          />
        </label>
        <label>
          Statement end date
          <input
            type="date"
            required
            min={startsOn || undefined}
            max={date}
            value={endsOn}
            disabled={waiting}
            onChange={(event) => {
              setEndsOn(event.target.value);
              preview.reset();
            }}
          />
        </label>
        <label>
          Opening bank balance ({currency})
          <input
            name="opening_balance"
            required
            inputMode="decimal"
            maxLength={26}
          />
        </label>
        <label>
          Closing bank balance ({currency})
          <input
            name="closing_balance"
            required
            inputMode="decimal"
            maxLength={26}
          />
        </label>
        <label>
          Transaction source
          <select
            value={source}
            disabled={waiting}
            onChange={(event) => {
              setSource(event.target.value === "csv" ? "csv" : "paste");
              setFile(null);
              preview.reset();
            }}
          >
            <option value="paste">Paste spreadsheet rows</option>
            <option value="csv">Upload CSV</option>
          </select>
        </label>
        {source === "paste" ? (
          <>
            <label>
              Statement transactions
              <textarea
                rows={6}
                maxLength={120000}
                aria-describedby="bank-import-format"
                value={pastedLines}
                onChange={(event) => setPastedLines(event.target.value)}
              />
            </label>
            <p id="bank-import-format">
              Paste tab-separated rows in date (YYYY-MM-DD), reference and
              signed amount order. Use positive amounts for deposits and
              negative amounts for withdrawals. Start with the first
              transaction.
            </p>
          </>
        ) : (
          <>
            <a
              className="text-button"
              href={`/api/v1/${csvPath}`}
              download="tessuvra-bank-statement-template.csv"
            >
              Download bank CSV template
            </a>
            <label>
              Bank statement CSV file
              <input
                type="file"
                accept=".csv,text/csv"
                disabled={waiting}
                aria-describedby="bank-csv-help"
                onChange={(event) => {
                  setFile(event.target.files?.[0] ?? null);
                  preview.reset();
                }}
              />
            </label>
            <p id="bank-csv-help">
              Enter the statement dates and choose a UTF-8 CSV file with up to
              500 transactions. Use signed amounts for deposits and withdrawals.
            </p>
            <button
              type="button"
              className="secondary"
              disabled={
                !file || !startsOn || !endsOn || startsOn > endsOn || waiting
              }
              onClick={() => file && preview.mutate(file)}
            >
              Preview bank CSV
            </button>
            {preview.error && <ErrorNotice error={preview.error} />}
            {!!preview.data?.issues.length && (
              <div className="error-notice" role="alert">
                <p>Correct the CSV and preview the updated file.</p>
                <ul>
                  {preview.data.issues.map(({ line, message }) => (
                    <li key={`${line}-${message}`}>
                      <strong>Line {line}</strong> {message}
                    </li>
                  ))}
                </ul>
              </div>
            )}
            <p role="status">
              {preview.isPending && "Checking bank CSV…"}
              {reviewed &&
                reviewed.net_movement !== null &&
                `${reviewed.rows} ${reviewed.rows === 1 ? "transaction" : "transactions"} ready. Net movement ${moneyText(reviewed.net_movement, precision)} ${currency}.`}
            </p>
          </>
        )}
        {save.error && <ErrorNotice error={save.error} />}
        <button className="primary" disabled={!canSave}>
          Save bank statement
        </button>
      </form>
    </section>
  );
}

function StatementPanel({ id, canEdit }: { id: string; canEdit: boolean }) {
  const { scope, path } = useBankScope();
  const base = `bank-statements/${encodeURIComponent(id)}/`;
  const cache = useQueryClient();
  const [page, setPage] = useState(1);
  const [activeLine, setActiveLine] = useState<string>();
  const [voiding, setVoiding] = useState(false);
  const refresh = () => cache.invalidateQueries({ queryKey: scope });
  const detail = useQuery({
    queryKey: [...scope, "detail", id],
    queryFn: ({ signal }) =>
      request<S["BankStatementDetailRead"]>(path(base), { signal }),
  });
  const lines = useQuery({
    queryKey: [...scope, "lines", id, page],
    enabled: !!detail.data,
    queryFn: ({ signal }) =>
      request<S["BankLinePage"]>(path(`${base}lines/?${pathQuery(page)}`), {
        signal,
      }),
  });
  const match = useMutation({
    mutationFn: ({
      line,
      target,
    }: {
      line: S["BankLineRead"];
      target: string | null;
    }) =>
      request<S["BankLineRead"]>(
        path(`${base}lines/${line.id}/`),
        post({
          expected_version: line.version,
          journal_line_id: target,
        }),
      ),
    onSuccess: async () => {
      setActiveLine(undefined);
      exact.reset();
      await refresh();
    },
  });
  const exact = useMutation({
    mutationFn: () =>
      request<S["BankExactMatchRead"]>(path(`${base}match-exact/`), {
        method: "POST",
      }),
    onSuccess: async () => {
      setActiveLine(undefined);
      await refresh();
    },
  });
  const resolve = useMutation({
    mutationFn: (body: S["BankResolveInputRequest"]) =>
      request<S["BankStatementRead"]>(path(`${base}resolve/`), post(body)),
    onSuccess: async () => {
      setVoiding(false);
      await refresh();
    },
  });
  if (detail.error) return <ErrorNotice error={detail.error} />;
  if (!detail.data) return <Loading />;
  const { statement, currency, decimal_places: precision } = detail.data;
  const money = (value: string) => `${moneyText(value, precision)} ${currency}`;
  const editable = canEdit && statement.status === "open";
  const busy = match.isPending || exact.isPending || resolve.isPending;
  const hasUnmatched = statement.matched_count < statement.line_count;
  const selected = lines.data?.results.find((row) => row.id === activeLine);
  return (
    <section className="panel document-details">
      <h2>{statement.reference}</h2>
      <p>
        {statement.account.code} · {statement.account.name} ·{" "}
        {statement.starts_on} to {statement.ends_on}
      </p>
      <p role="status">
        {statusText[statement.status]} · {statement.matched_count} of{" "}
        {statement.line_count} transactions matched
      </p>
      {statement.void_reason && (
        <p className="preserve-text">{statement.void_reason}</p>
      )}
      <dl>
        <div>
          <dt>Statement closing balance</dt>
          <dd>{money(statement.closing_balance)}</dd>
        </div>
        {detail.data.book_balance != null && (
          <div>
            <dt>Ledger balance</dt>
            <dd>{money(detail.data.book_balance)}</dd>
          </div>
        )}
        {detail.data.outstanding != null && (
          <div>
            <dt>Outstanding ledger movements</dt>
            <dd>{money(detail.data.outstanding)}</dd>
          </div>
        )}
        {detail.data.difference != null && (
          <div>
            <dt>Difference after outstanding movements</dt>
            <dd>{money(detail.data.difference)}</dd>
          </div>
        )}
      </dl>
      {editable && hasUnmatched && (
        <>
          <button
            type="button"
            className="secondary"
            disabled={busy}
            aria-describedby="exact-bank-match-help"
            onClick={() => exact.mutate()}
          >
            Match exact transactions
          </button>
          <p id="exact-bank-match-help">
            Matches one bank transaction to one ledger line with the same date,
            journal reference and signed amount.
          </p>
        </>
      )}
      {exact.error && <ErrorNotice error={exact.error} />}
      {exact.data && (
        <p role="status">
          {exact.data.matched > 0
            ? `Matched ${exact.data.matched} ${exact.data.matched === 1 ? "transaction" : "transactions"}. ${exact.data.remaining} still unmatched.`
            : "No unique exact matches found."}
        </p>
      )}
      {lines.error && <ErrorNotice error={lines.error} />}
      {lines.isPending && <Loading />}
      {!!lines.data?.results.length && (
        <div className="table-scroll">
          <table>
            <caption>Statement transactions</caption>
            <thead>
              <tr>
                <th scope="col">Date</th>
                <th scope="col">Reference</th>
                <th scope="col">Amount</th>
                <th scope="col">Ledger match</th>
              </tr>
            </thead>
            <tbody>
              {lines.data.results.map((line) => (
                <tr key={line.id}>
                  <td>{line.entry_date}</td>
                  <td>{line.reference}</td>
                  <td>{money(line.amount)}</td>
                  <td>
                    {line.journal_id && (
                      <Link
                        to={`../journals/${line.journal_id}`}
                        relative="path"
                      >
                        {line.journal_number}
                      </Link>
                    )}
                    {line.match_kind === "group" && (
                      <span>
                        Grouped match · {line.group_matches.length} ledger lines
                        {" ("}
                        {line.group_matches
                          .map(
                            (row) =>
                              `${row.journal_number} ${money(row.amount)}`,
                          )
                          .join(", ")}
                        {")"}
                      </span>
                    )}
                    {line.match_kind === "split" && line.split_match && (
                      <span>
                        Split match · part of {line.split_match.line_count} bank
                        lines for {line.split_match.journal_number}{" "}
                        {money(line.split_match.amount)}
                      </span>
                    )}
                    {editable &&
                      line.match_kind !== "group" &&
                      line.match_kind !== "split" &&
                      (line.journal_line_id ? (
                        <button
                          type="button"
                          className="text-button"
                          disabled={busy}
                          onClick={() => match.mutate({ line, target: null })}
                          aria-label={`Clear match for ${line.reference} (line ${line.position})`}
                        >
                          Clear match
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="text-button"
                          disabled={busy}
                          onClick={() => setActiveLine(line.id)}
                          aria-label={`Find match for ${line.reference} (line ${line.position})`}
                        >
                          Find match
                        </button>
                      ))}
                    {line.match_kind === "none" && !editable && "Unmatched"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <Pagination
        page={page}
        data={lines.data}
        onPage={(next) => {
          setActiveLine(undefined);
          setPage(next);
        }}
        label="transactions"
      />
      {selected && editable && selected.match_kind === "none" && (
        <CandidatePanel
          key={selected.id}
          base={base}
          line={selected}
          disabled={busy}
          choose={(target) => match.mutate({ line: selected, target })}
        />
      )}
      {match.error && <ErrorNotice error={match.error} />}
      {resolve.error && <ErrorNotice error={resolve.error} />}
      {editable && (
        <div className="form-actions">
          <button
            className="primary"
            disabled={
              busy || hasUnmatched || detail.data.difference !== "0.0000"
            }
            onClick={() => resolve.mutate({ action: "close", reason: "" })}
          >
            Close reconciliation
          </button>
          <button
            className="secondary"
            disabled={busy}
            onClick={() => setVoiding(!voiding)}
          >
            Void open statement
          </button>
        </div>
      )}
      {editable && voiding && (
        <form
          className="settings-form"
          onSubmit={(event) => {
            event.preventDefault();
            if (!busy)
              resolve.mutate({
                action: "void",
                reason: String(new FormData(event.currentTarget).get("reason")),
              });
          }}
        >
          <label>
            Reason for voiding
            <textarea name="reason" required maxLength={1000} />
          </label>
          <button className="secondary" disabled={busy}>
            Confirm void
          </button>
        </form>
      )}
    </section>
  );
}

function CandidatePanel({
  base,
  line,
  disabled,
  choose,
}: {
  base: string;
  line: S["BankLineRead"];
  disabled: boolean;
  choose: (id: string) => void;
}) {
  const { scope, path } = useBankScope();
  const [page, setPage] = useState(1);
  const [search, setSearch] = useState("");
  const rows = useQuery({
    queryKey: [...scope, "candidates", base, line.id, page, search],
    queryFn: ({ signal }) =>
      request<S["BankCandidatePage"]>(
        path(`${base}lines/${line.id}/?${pathQuery(page, search)}`),
        { signal },
      ),
  });
  return (
    <fieldset className="lookup">
      <legend>Ledger matches for {line.reference}</legend>
      <label>
        Search matching journals
        <input
          type="search"
          value={search}
          maxLength={100}
          onChange={(event) => {
            setSearch(event.target.value);
            setPage(1);
          }}
        />
      </label>
      {rows.isPending && <Loading />}
      {rows.error && <ErrorNotice error={rows.error} />}
      {rows.data?.count === 0 && (
        <p>No eligible posted ledger lines have the same amount.</p>
      )}
      <ul className="lookup-results">
        {rows.data?.results.map((row) => (
          <li key={row.id}>
            <span>
              {row.number} · {row.entry_date} ·{" "}
              {row.memo || row.reference || row.description}
            </span>
            <button
              type="button"
              className="text-button"
              disabled={disabled}
              onClick={() => choose(row.id)}
            >
              Match {row.number}, line {row.position}
            </button>
          </li>
        ))}
      </ul>
      <Pagination
        page={page}
        data={rows.data}
        onPage={setPage}
        label="matches"
      />
    </fieldset>
  );
}
