import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import type { FinanceSchemas as S } from "../lib/accounting";
type Account = S["AccountRead"];
type Period = S["PeriodRead"];
type Setup = S["SetupRead"];
const kinds = ["asset", "liability", "equity", "income", "expense"] as const;
export default function Accounting() {
  const company = useCompany(),
    client = useQueryClient(),
    [tab, setTab] = useState<"accounts" | "periods">("accounts"),
    [search, setSearch] = useState(""),
    [page, setPage] = useState(1),
    [account, setAccount] = useState<Account | null | undefined>(),
    [period, setPeriod] = useState<Period | null | undefined>(),
    [setup, setSetup] = useState<Setup | null | undefined>(),
    [state, setState] = useState<Period | null>(null);
  const path = (suffix: string) =>
    companyPath(company.tenant.id, company.company.id, suffix);
  const ledger = useQuery({
    queryKey: ["finance-setup", company.tenant.id, company.company.id],
    enabled: company.permissions.read_finance,
    queryFn: ({ signal }) =>
      request<S["SetupEnvelope"]>(path("ledger/"), { signal }),
  });
  const rows = useQuery({
    queryKey: [
      "finance-masters",
      company.tenant.id,
      company.company.id,
      tab,
      search,
      page,
    ],
    enabled: company.permissions.read_finance,
    queryFn: ({ signal }) =>
      request<S["AccountPage"] | S["PeriodPage"]>(
        path(
          `${tab === "accounts" ? "accounts" : "accounting-periods"}/?search=${encodeURIComponent(search)}&page=${page}`,
        ),
        { signal },
      ),
  });
  const refresh = async () => {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["finance-masters"] }),
      client.invalidateQueries({ queryKey: ["finance-setup"] }),
      client.invalidateQueries({ queryKey: ["lookup"] }),
    ]);
  };
  if (!company.permissions.read_finance)
    return (
      <section className="panel">
        <h1>Finance read access required</h1>
      </section>
    );
  return (
    <>
      <section className="page-heading">
        <div>
          <span className="eyebrow">ACCOUNTING</span>
          <h1>General ledger</h1>
          <p>Maintain accounts, posting precision and accounting periods.</p>
        </div>
      </section>
      <p>
        <Link to="../journals" relative="path">
          Journal entries
        </Link>{" "}
        ·{" "}
        <Link to="../trial-balance" relative="path">
          Trial balance
        </Link>{" "}
        ·{" "}
        <Link to="../financial-statements" relative="path">
          Financial statements
        </Link>{" "}
        ·{" "}
        <Link to="../cash-flow" relative="path">
          Cash flow
        </Link>{" "}
        ·{" "}
        <Link to="../bank-reconciliation" relative="path">
          Bank reconciliation
        </Link>
      </p>
      {company.permissions.read_inventory && (
        <p>
          <Link to="../valuation" relative="path">
            Stock valuation and accounting trail
          </Link>
        </p>
      )}
      <section className="panel document-details">
        <h2>Ledger setup</h2>
        {ledger.error && <ErrorNotice error={ledger.error} />}{" "}
        {ledger.isPending && <Loading />}
        {ledger.data && (
          <>
            <p>
              {ledger.data.ledger
                ? `${ledger.data.ledger.currency} · ${ledger.data.ledger.decimal_places} decimal places · ${ledger.data.ledger.independent_posting ? "Independent posting required" : "Preparers may post with a posting grant"}`
                : "Choose posting precision before creating journals. Currency and precision are fixed at setup."}
            </p>
            <p className="muted small">
              Manual journals and trial balance are available. Tax settlement,
              bills, payments and tax settlement remain separate workflows.
            </p>
            {company.permissions.configure_finance && (
              <button
                className="secondary"
                onClick={() => setSetup(ledger.data!.ledger)}
              >
                Configure ledger
              </button>
            )}
          </>
        )}
      </section>
      {setup !== undefined && (
        <SetupEditor
          key={`${setup?.id || "new"}:${setup?.version ?? 0}`}
          initial={setup}
          onClose={() => setSetup(undefined)}
          onSaved={async () => {
            await refresh();
            setSetup(undefined);
          }}
        />
      )}
      <div
        className="form-actions"
        role="group"
        aria-label="Ledger master views"
      >
        {(["accounts", "periods"] as const).map((value) => (
          <button
            key={value}
            className={tab === value ? "primary" : "secondary"}
            aria-pressed={tab === value}
            onClick={() => {
              setTab(value);
              setSearch("");
              setPage(1);
            }}
          >
            {value === "accounts" ? "Chart of accounts" : "Accounting periods"}
          </button>
        ))}
        {tab === "accounts" && company.permissions.manage_accounts && (
          <button
            className="secondary"
            onClick={() => {
              setSearch("");
              setPage(1);
              setAccount(null);
            }}
          >
            New account
          </button>
        )}
        {tab === "periods" && company.permissions.manage_periods && (
          <button
            className="secondary"
            disabled={!ledger.data?.company_date}
            onClick={() => {
              setSearch("");
              setPage(1);
              setPeriod(null);
            }}
          >
            New period
          </button>
        )}
      </div>
      {account !== undefined && (
        <AccountEditor
          key={`${account?.id || "new"}:${account?.version ?? 0}`}
          initial={account}
          onClose={() => setAccount(undefined)}
          onSaved={async () => {
            await refresh();
            setAccount(undefined);
          }}
        />
      )}
      {period !== undefined && (
        <PeriodEditor
          key={`${period?.id || "new"}:${period?.version ?? 0}`}
          initial={period}
          today={ledger.data?.company_date || ""}
          onClose={() => setPeriod(undefined)}
          onSaved={async () => {
            await refresh();
            setPeriod(undefined);
          }}
        />
      )}
      {state && (
        <PeriodState
          key={`${state.id}:${state.version}`}
          initial={state}
          onClose={() => setState(null)}
          onSaved={async () => {
            await refresh();
            setState(null);
          }}
        />
      )}
      <section className="panel document-details">
        <label>
          Search ledger records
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
        {rows.error && <ErrorNotice error={rows.error} />}{" "}
        {rows.isPending && <Loading />}
        <div className="table-scroll">
          <table>
            <caption className="sr-only">
              {tab === "accounts" ? "Chart of accounts" : "Accounting periods"}
            </caption>
            <thead>
              <tr>
                {[
                  "Code",
                  "Name",
                  tab === "accounts" ? "Classification" : "Dates",
                  "State",
                  "Actions",
                ].map((x) => (
                  <th key={x} scope="col">
                    {x}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {tab === "accounts"
                ? (rows.data as S["AccountPage"])?.results.map((row) => (
                    <tr key={row.id}>
                      <td>{row.code}</td>
                      <td>{row.name}</td>
                      <td>{row.kind}</td>
                      <td>{row.is_active ? "Active" : "Archived"}</td>
                      <td>
                        {company.permissions.manage_accounts && (
                          <button
                            className="text-button"
                            onClick={() => setAccount(row)}
                            aria-label={`Edit account ${row.code}`}
                          >
                            Edit
                          </button>
                        )}
                      </td>
                    </tr>
                  ))
                : (rows.data as S["PeriodPage"])?.results.map((row) => (
                    <tr key={row.id}>
                      <td>{row.code}</td>
                      <td>{row.name}</td>
                      <td>
                        {row.starts_on} – {row.ends_on}
                      </td>
                      <td>{row.is_closed ? "Closed" : "Open"}</td>
                      <td>
                        {company.permissions.manage_periods && (
                          <>
                            <button
                              className="text-button"
                              onClick={() => setPeriod(row)}
                              aria-label={`Edit period ${row.code}`}
                            >
                              Edit
                            </button>
                            <button
                              className="text-button"
                              onClick={() => setState(row)}
                            >
                              {row.is_closed ? "Reopen" : "Close"} {row.code}
                            </button>
                          </>
                        )}
                      </td>
                    </tr>
                  ))}
            </tbody>
          </table>
        </div>
        {rows.data?.count === 0 && <p>No matching records.</p>}
        <div className="pagination">
          <button
            className="secondary"
            disabled={!rows.data?.previous}
            onClick={() => setPage(page - 1)}
          >
            Previous ledger records
          </button>
          <span>
            Page {page} · {rows.data?.count ?? 0} records
          </span>
          <button
            className="secondary"
            disabled={!rows.data?.next}
            onClick={() => setPage(page + 1)}
          >
            Next ledger records
          </button>
        </div>
      </section>
    </>
  );
}
type Callbacks = { onClose: () => void; onSaved: () => Promise<void> };
function SetupEditor({
  initial,
  onClose,
  onSaved,
}: { initial: Setup | null } & Callbacks) {
  const company = useCompany(),
    [places, setPlaces] = useState(initial?.decimal_places ?? 2),
    [independent, setIndependent] = useState(
      initial?.independent_posting ?? true,
    );
  const action = useMutation({
    mutationFn: () =>
      request(companyPath(company.tenant.id, company.company.id, "ledger/"), {
        method: "PUT",
        body: JSON.stringify({
          version: initial?.version ?? 0,
          decimal_places: places,
          independent_posting: independent,
        }),
      }),
    onSuccess: onSaved,
  });
  return (
    <form
      className="panel settings-form"
      onSubmit={(e) => {
        e.preventDefault();
        action.mutate();
      }}
    >
      <h2>Posting policy</h2>
      <p>Currency: {initial?.currency || company.company.currency}</p>
      <label>
        Posting decimal places
        <select
          aria-label="Posting decimal places"
          value={places}
          disabled={!!initial}
          onChange={(e) => setPlaces(Number(e.target.value))}
        >
          {[0, 1, 2, 3, 4].map((x) => (
            <option key={x} value={x}>
              {x}
            </option>
          ))}
        </select>
      </label>
      <label className="check-row">
        <input
          type="checkbox"
          checked={independent}
          onChange={(e) => setIndependent(e.target.checked)}
        />
        Require independent posting for new journals
      </label>
      <p>
        Each draft keeps the policy in effect when it was created. All of its
        preparers are excluded from independent posting.
      </p>
      {action.error && <ErrorNotice error={action.error} />}
      <div className="form-actions">
        <button className="primary" disabled={action.isPending}>
          Save posting policy
        </button>
        <button
          type="button"
          className="secondary"
          disabled={action.isPending}
          onClick={onClose}
        >
          Cancel policy edit
        </button>
      </div>
    </form>
  );
}
function AccountEditor({
  initial,
  onClose,
  onSaved,
}: { initial: Account | null } & Callbacks) {
  const company = useCompany(),
    [code, setCode] = useState(initial?.code || ""),
    [name, setName] = useState(initial?.name || ""),
    [kind, setKind] = useState<S["FinanceAccountKindEnum"]>(
      initial?.kind || "asset",
    ),
    [active, setActive] = useState(initial?.is_active ?? true);
  const action = useMutation({
    mutationFn: () =>
      request(
        companyPath(
          company.tenant.id,
          company.company.id,
          `accounts/${initial ? `${initial.id}/` : ""}`,
        ),
        {
          method: initial ? "PUT" : "POST",
          body: JSON.stringify({
            code,
            name,
            kind,
            is_active: active,
            ...(initial ? { version: initial.version } : {}),
          }),
        },
      ),
    onSuccess: onSaved,
  });
  return (
    <form
      className="panel settings-form"
      onSubmit={(e) => {
        e.preventDefault();
        action.mutate();
      }}
    >
      <h2>{initial ? "Edit account" : "Create account"}</h2>
      <label>
        Account code
        <input
          required
          maxLength={32}
          readOnly={!!initial}
          value={code}
          onChange={(e) => setCode(e.target.value)}
        />
      </label>
      <label>
        Account name
        <input
          required
          maxLength={160}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      <label>
        Account classification
        <select
          aria-label="Account classification"
          disabled={!!initial}
          value={kind}
          onChange={(e) => setKind(e.target.value as typeof kind)}
        >
          {kinds.map((k) => (
            <option key={k} value={k}>
              {k}
            </option>
          ))}
        </select>
      </label>
      <label className="check-row">
        <input
          type="checkbox"
          checked={active}
          onChange={(e) => setActive(e.target.checked)}
        />
        Account active
      </label>
      {action.error && <ErrorNotice error={action.error} />}
      <div className="form-actions">
        <button className="primary" disabled={action.isPending}>
          Save account
        </button>
        <button
          type="button"
          className="secondary"
          onClick={onClose}
          disabled={action.isPending}
        >
          Cancel account edit
        </button>
      </div>
    </form>
  );
}
function PeriodEditor({
  initial,
  today,
  onClose,
  onSaved,
}: { initial: Period | null; today: string } & Callbacks) {
  const company = useCompany(),
    [code, setCode] = useState(initial?.code || ""),
    [name, setName] = useState(initial?.name || ""),
    [start, setStart] = useState(
      initial?.starts_on || `${today.slice(0, 4)}-01-01`,
    ),
    [end, setEnd] = useState(initial?.ends_on || `${today.slice(0, 4)}-12-31`);
  const action = useMutation({
    mutationFn: () =>
      request(
        companyPath(
          company.tenant.id,
          company.company.id,
          `accounting-periods/${initial ? `${initial.id}/` : ""}`,
        ),
        {
          method: initial ? "PUT" : "POST",
          body: JSON.stringify({
            code,
            name,
            starts_on: start,
            ends_on: end,
            ...(initial ? { version: initial.version } : {}),
          }),
        },
      ),
    onSuccess: onSaved,
  });
  return (
    <form
      className="panel settings-form"
      onSubmit={(e) => {
        e.preventDefault();
        action.mutate();
      }}
    >
      <h2>{initial ? "Edit accounting period" : "Create accounting period"}</h2>
      <label>
        Period code
        <input
          required
          maxLength={32}
          readOnly={!!initial}
          value={code}
          onChange={(e) => setCode(e.target.value)}
        />
      </label>
      <label>
        Period name
        <input
          required
          maxLength={160}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      <label>
        Period starts
        <input
          type="date"
          required
          disabled={initial?.has_entries}
          value={start}
          onChange={(e) => setStart(e.target.value)}
        />
      </label>
      <label>
        Period ends
        <input
          type="date"
          required
          disabled={initial?.has_entries}
          value={end}
          onChange={(e) => setEnd(e.target.value)}
        />
      </label>
      <p>
        Periods use inclusive dates and cannot overlap. Dates are fixed once a
        journal uses the period.
      </p>
      {action.error && <ErrorNotice error={action.error} />}
      <div className="form-actions">
        <button className="primary" disabled={action.isPending}>
          Save period
        </button>
        <button
          type="button"
          className="secondary"
          disabled={action.isPending}
          onClick={onClose}
        >
          Cancel period edit
        </button>
      </div>
    </form>
  );
}
function PeriodState({
  initial,
  onClose,
  onSaved,
}: { initial: Period } & Callbacks) {
  const company = useCompany(),
    [note, setNote] = useState("");
  const review = useQuery({
    queryKey: [
      "finance-period-close",
      company.tenant.id,
      company.company.id,
      initial.id,
    ],
    enabled: !initial.is_closed,
    staleTime: 0,
    queryFn: ({ signal }) =>
      request<S["PeriodCloseReviewRead"]>(
        companyPath(
          company.tenant.id,
          company.company.id,
          `accounting-periods/${initial.id}/close-review/`,
        ),
        { signal },
      ),
  });
  const canSubmit =
    initial.is_closed ||
    (review.data?.can_close && !review.isFetching && !review.error);
  const action = useMutation({
    mutationFn: () =>
      request(
        companyPath(
          company.tenant.id,
          company.company.id,
          `accounting-periods/${initial.id}/state/`,
        ),
        {
          method: "POST",
          body: JSON.stringify({
            version: initial.is_closed
              ? initial.version
              : review.data!.period.version,
            is_closed: !initial.is_closed,
            note,
          }),
        },
      ),
    onSuccess: onSaved,
    onError: () => {
      if (!initial.is_closed) void review.refetch();
    },
  });
  return (
    <form
      className="panel settings-form"
      onSubmit={(e) => {
        e.preventDefault();
        if (canSubmit && !action.isPending) action.mutate();
      }}
    >
      <h2>
        {initial.is_closed ? "Reopen" : "Close"} period {initial.code}
      </h2>
      {!initial.is_closed && (
        <>
          {review.isPending && <Loading />}
          {review.error && <ErrorNotice error={review.error} />}
          {review.data && <PeriodCloseChecklist review={review.data} />}
          <div>
            <button
              className="secondary"
              type="button"
              disabled={review.isFetching || action.isPending}
              onClick={() => void review.refetch()}
            >
              Refresh close checks
            </button>
          </div>
        </>
      )}
      <label>
        Period state reason
        <textarea
          aria-label="Period state reason"
          required
          maxLength={1000}
          value={note}
          onChange={(e) => setNote(e.target.value)}
        />
      </label>
      {action.error && <ErrorNotice error={action.error} />}
      <div className="form-actions">
        <button className="primary" disabled={action.isPending || !canSubmit}>
          Confirm period state
        </button>
        <button
          type="button"
          className="secondary"
          onClick={onClose}
          disabled={action.isPending}
        >
          Cancel period state
        </button>
      </div>
    </form>
  );
}

function PeriodCloseChecklist({
  review,
}: {
  review: S["PeriodCloseReviewRead"];
}) {
  return (
    <section>
      <h3>Close checks</h3>
      <p>
        {review.period.starts_on} to {review.period.ends_on}
      </p>
      <p role="status">
        {review.period.is_closed
          ? "This period is already closed."
          : review.can_close
            ? "No draft journals or open bank statements block closing."
            : "Resolve the items below before closing."}
      </p>
      {review.draft_count > 0 && (
        <>
          <h4>Draft journals ({review.draft_count})</h4>
          <ul>
            {review.drafts.map((row) => (
              <li key={row.id}>
                <Link to={`../journals/${row.id}`} relative="path">
                  {row.description}
                </Link>{" "}
                · {row.entry_date}
              </li>
            ))}
          </ul>
          {review.drafts.length < review.draft_count && (
            <p>
              Showing {review.drafts.length} of {review.draft_count} drafts.
            </p>
          )}
        </>
      )}
      {review.open_bank_count > 0 && (
        <>
          <h4>Open bank statements ({review.open_bank_count})</h4>
          <ul>
            {review.open_bank_statements.map((row) => (
              <li key={row.id}>
                <Link
                  to={`../bank-reconciliation?statement=${row.id}`}
                  relative="path"
                >
                  {row.reference}
                </Link>{" "}
                · {row.account_code} · {row.starts_on} to {row.ends_on}
              </li>
            ))}
          </ul>
          {review.open_bank_statements.length < review.open_bank_count && (
            <p>
              Showing {review.open_bank_statements.length} of{" "}
              {review.open_bank_count} statements.
            </p>
          )}
        </>
      )}
    </section>
  );
}
