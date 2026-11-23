import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { CompanyLookup, type Choice } from "../company-lookup";
import { companyPath, request } from "../lib/api";
import { moneyText, type FinanceSchemas as S } from "../lib/accounting";
type Journal = S["JournalRead"];
export default function JournalRoute() {
  const { journalId } = useParams();
  return journalId === "new" ? <NewJournal /> : <JournalDetail />;
}
function useSetup() {
  const c = useCompany();
  return useQuery({
    queryKey: ["finance-setup", c.tenant.id, c.company.id],
    enabled: c.permissions.read_finance,
    queryFn: ({ signal }) =>
      request<S["SetupEnvelope"]>(
        companyPath(c.tenant.id, c.company.id, "ledger/"),
        { signal },
      ),
  });
}
function NewJournal() {
  const c = useCompany(),
    setup = useSetup(),
    navigate = useNavigate();
  if (!c.permissions.read_finance || !c.permissions.draft_journals)
    return (
      <section className="panel">
        <h1>Journal preparation access required</h1>
      </section>
    );
  if (!c.configuration.payload.modules.includes("finance"))
    return (
      <section className="panel">
        <h1>General ledger posting disabled</h1>
      </section>
    );
  if (setup.error) return <ErrorNotice error={setup.error} />;
  if (!setup.data) return <Loading />;
  if (!setup.data.ledger)
    return (
      <section className="panel">
        <h1>Ledger setup required</h1>
        <Link to="../../accounting" relative="path">
          Configure general ledger
        </Link>
      </section>
    );
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to=".." relative="path">
            Journal entries
          </Link>
          <h1>New journal</h1>
        </div>
      </section>
      <JournalEditor
        today={setup.data.company_date}
        currency={setup.data.ledger.currency}
        places={setup.data.ledger.decimal_places}
        onSaved={(row) => navigate(`../${row.id}`, { relative: "path" })}
      />
    </>
  );
}
function JournalDetail() {
  const c = useCompany(),
    { journalId } = useParams(),
    client = useQueryClient(),
    setup = useSetup(),
    [editing, setEditing] = useState<Journal | null>(null),
    [correction, setCorrection] = useState<{
      kind: "cancel" | "reverse";
      version: number;
    } | null>(null),
    [note, setNote] = useState(""),
    [date, setDate] = useState("");
  const path = companyPath(c.tenant.id, c.company.id, `journals/${journalId}/`),
    key = ["finance-journal", c.tenant.id, c.company.id, journalId];
  const data = useQuery({
    queryKey: key,
    enabled: c.permissions.read_finance,
    queryFn: ({ signal }) => request<Journal>(path, { signal }),
  });
  const refresh = async () => {
    await Promise.all([
      client.invalidateQueries({ queryKey: key }),
      client.invalidateQueries({ queryKey: ["finance-journals"] }),
      client.invalidateQueries({ queryKey: ["finance-trial"] }),
      client.invalidateQueries({ queryKey: ["stock-values"] }),
      client.invalidateQueries({ queryKey: ["payables"] }),
      client.invalidateQueries({ queryKey: ["receivable-summary"] }),
      client.invalidateQueries({ queryKey: ["finance-masters"] }),
    ]);
  };
  const post = useMutation({
    mutationFn: (version: number) =>
      request(path + "post/", {
        method: "POST",
        body: JSON.stringify({ version }),
      }),
    onSuccess: refresh,
  });
  const action = useMutation({
    mutationFn: () =>
      request<Journal>(path + `${correction!.kind}/`, {
        method: "POST",
        body: JSON.stringify({
          version: correction!.version,
          note,
          ...(correction!.kind === "reverse"
            ? { entry_date: date || setup.data?.company_date }
            : {}),
        }),
      }),
    onSuccess: async () => {
      await refresh();
      setCorrection(null);
      setNote("");
    },
  });
  if (!c.permissions.read_finance)
    return (
      <section className="panel">
        <h1>Finance read access required</h1>
      </section>
    );
  if (data.error) return <ErrorNotice error={data.error} />;
  if (!data.data) return <Loading />;
  const row = data.data,
    enabled = c.configuration.payload.modules.includes("finance");
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to=".." relative="path">
            Journal entries
          </Link>
          <h1>{row.number || "Journal draft"}</h1>
          <p>
            {row.status}
            {row.reversal_id ? " · Reversed" : ""} · v{row.version}
          </p>
        </div>
        <button className="secondary" onClick={() => data.refetch()}>
          Refresh journal
        </button>
      </section>
      <section className="panel document-details">
        <h2>{row.description}</h2>
        <p>
          {row.entry_date} · Period {row.period_code} · {row.currency}
        </p>
        <p>Reference: {row.reference || "—"}</p>
        <p>
          Prepared by {row.created_by}; last action by {row.updated_by}
        </p>
        {row.posted_by && <p>Posted by {row.posted_by}</p>}
        <p>
          Debits:{" "}
          <strong>{moneyText(row.total_debit, row.decimal_places)}</strong> ·
          Credits:{" "}
          <strong>{moneyText(row.total_credit, row.decimal_places)}</strong>{" "}
          {row.currency} · {row.is_balanced ? "Balanced" : "Unbalanced draft"}
        </p>
        <div className="table-scroll">
          <table>
            <caption>Journal lines</caption>
            <thead>
              <tr>
                {["Account", "Memo", "Debit", "Credit"].map((x) => (
                  <th key={x} scope="col">
                    {x}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {row.lines.map((line) => (
                <tr key={line.id}>
                  <td>
                    {line.account_code} · {line.account_name}
                  </td>
                  <td>{line.memo}</td>
                  <td>{moneyText(line.debit, row.decimal_places)}</td>
                  <td>{moneyText(line.credit, row.decimal_places)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {row.origin === "payable" && (
          <p>
            Supplier accounting journal. Correct it through the source
            transaction.{" "}
            {c.permissions.read_payables && (
              <Link to="../../payables" relative="path">
                Open supplier accounting
              </Link>
            )}
          </p>
        )}
        {row.origin === "stock" && (
          <p>
            Automatic stock journal. Correct it through its source stock
            document.{" "}
            {c.permissions.read_inventory && (
              <Link to="../../valuation" relative="path">
                Open stock accounting trail
              </Link>
            )}
          </p>
        )}
        {row.origin === "receivable" && (
          <p>
            Correct this journal through its customer transaction.{" "}
            {c.permissions.read_receivables && (
              <Link to="../../receivables" relative="path">
                Open customer accounting
              </Link>
            )}
          </p>
        )}
        {row.reverses_id && (
          <p>
            Reverses{" "}
            <Link to={`../${row.reverses_id}`} relative="path">
              {row.reverses_number}
            </Link>
          </p>
        )}
        {row.reversal_id && (
          <p>
            Reversal journal:{" "}
            <Link to={`../${row.reversal_id}`} relative="path">
              {row.reversal_number}
            </Link>
          </p>
        )}
        {row.cancellation_reason && (
          <p className="preserve-text">Cancelled: {row.cancellation_reason}</p>
        )}
        {row.status === "draft" &&
          row.independent_posting &&
          !row.can_post &&
          c.permissions.post_journals && (
            <p>
              Independent posting is required. A finance poster who has not
              prepared or edited this draft must post it.
            </p>
          )}
        {post.error && <ErrorNotice error={post.error} />}
        <div className="form-actions">
          {row.status === "draft" &&
            enabled &&
            c.permissions.draft_journals &&
            !editing && (
              <button className="secondary" onClick={() => setEditing(row)}>
                Edit journal draft
              </button>
            )}
          {row.can_post && enabled && (
            <button
              className="primary"
              disabled={
                post.isPending || !row.is_balanced || !!editing || !!correction
              }
              onClick={() => post.mutate(row.version)}
            >
              Post journal
            </button>
          )}
          {row.status === "draft" &&
            c.permissions.draft_journals &&
            !editing &&
            !correction && (
              <button
                className="secondary"
                onClick={() => {
                  setCorrection({ kind: "cancel", version: row.version });
                  action.reset();
                }}
              >
                Cancel journal draft
              </button>
            )}
          {row.status === "posted" &&
            !row.reverses_id &&
            !row.reversal_id &&
            row.origin === "manual" &&
            c.permissions.reverse_journals &&
            !correction && (
              <button
                className="secondary"
                onClick={() => {
                  setCorrection({ kind: "reverse", version: row.version });
                  action.reset();
                  setDate(setup.data?.company_date || "");
                }}
              >
                Reverse journal
              </button>
            )}
        </div>
      </section>
      {editing && (
        <>
          <JournalEditor
            initial={editing}
            today={row.entry_date}
            currency={row.currency}
            places={row.decimal_places}
            onSaved={async () => {
              await refresh();
              setEditing(null);
            }}
          />
          <button className="secondary" onClick={() => setEditing(null)}>
            Discard journal edits
          </button>
        </>
      )}
      {correction && (
        <form
          className="panel settings-form"
          onSubmit={(e) => {
            e.preventDefault();
            action.mutate();
          }}
        >
          <h2>
            {correction.kind === "reverse"
              ? "Reverse posted journal"
              : "Cancel draft"}
          </h2>
          {correction.kind === "reverse" && (
            <label>
              Reversal posting date
              <input
                type="date"
                required
                value={date}
                onChange={(e) => setDate(e.target.value)}
              />
            </label>
          )}
          <label>
            Journal correction reason
            <textarea
              aria-label="Journal correction reason"
              required
              maxLength={1000}
              value={note}
              onChange={(e) => setNote(e.target.value)}
            />
          </label>
          {action.error && <ErrorNotice error={action.error} />}
          <div className="form-actions">
            <button className="primary" disabled={action.isPending}>
              Confirm journal{" "}
              {correction.kind === "reverse" ? "reversal" : "cancellation"}
            </button>
            <button
              type="button"
              className="secondary"
              disabled={action.isPending}
              onClick={() => {
                setCorrection(null);
                setNote("");
              }}
            >
              Discard correction
            </button>
          </div>
        </form>
      )}
    </>
  );
}
type EditLine = {
  key: string;
  account: Choice | null;
  debit: string;
  credit: string;
  memo: string;
};
function JournalEditor({
  initial,
  today,
  currency,
  places,
  onSaved,
}: {
  initial?: Journal;
  today: string;
  currency: string;
  places: number;
  onSaved: (row: Journal) => void | Promise<void>;
}) {
  const c = useCompany(),
    client = useQueryClient(),
    [token] = useState(() => crypto.randomUUID()),
    [date, setDate] = useState(initial?.entry_date || today),
    [description, setDescription] = useState(initial?.description || ""),
    [reference, setReference] = useState(initial?.reference || ""),
    [lines, setLines] = useState<EditLine[]>(() =>
      initial
        ? initial.lines.map((line) => ({
            key: line.id,
            account: {
              id: line.account_id,
              code: line.account_code,
              name: line.account_name,
            },
            debit: moneyText(line.debit, places),
            credit: moneyText(line.credit, places),
            memo: line.memo,
          }))
        : Array.from({ length: 2 }, () => ({
            key: crypto.randomUUID(),
            account: null,
            debit: "",
            credit: "",
            memo: "",
          })),
    );
  const update = (key: string, change: Partial<EditLine>) =>
    setLines((rows) =>
      rows.map((row) => (row.key === key ? { ...row, ...change } : row)),
    );
  const action = useMutation({
    mutationFn: () =>
      request<Journal>(
        companyPath(
          c.tenant.id,
          c.company.id,
          `journals/${initial ? `${initial.id}/` : ""}`,
        ),
        {
          method: initial ? "PUT" : "POST",
          body: JSON.stringify({
            entry_date: date,
            description,
            reference,
            ...(initial
              ? { version: initial.version }
              : { client_token: token }),
            lines: lines.map((line) => ({
              account_id: line.account?.id,
              debit: line.debit.trim() || "0",
              credit: line.credit.trim() || "0",
              memo: line.memo,
            })),
          }),
        },
      ),
    onSuccess: async (row) => {
      await Promise.all([
        client.invalidateQueries({ queryKey: ["finance-journals"] }),
        client.invalidateQueries({ queryKey: ["finance-masters"] }),
      ]);
      await onSaved(row);
    },
  });
  return (
    <form
      className="panel settings-form"
      onSubmit={(e) => {
        e.preventDefault();
        action.mutate();
      }}
    >
      <h2>{initial ? "Edit journal" : "Prepare journal"}</h2>
      <p>
        {currency} · Posting precision: {places} decimal places. Drafts can be
        unbalanced; posting requires equal debit and credit totals.
      </p>
      <fieldset disabled={action.isPending}>
        <legend>Journal entry</legend>
        <label>
          Journal date
          <input
            type="date"
            required
            value={date}
            onChange={(e) => setDate(e.target.value)}
          />
        </label>
        <label>
          Journal description
          <textarea
            aria-label="Journal description"
            required
            maxLength={1000}
            value={description}
            onChange={(e) => setDescription(e.target.value)}
          />
        </label>
        <label>
          Journal reference
          <input
            maxLength={160}
            value={reference}
            onChange={(e) => setReference(e.target.value)}
          />
        </label>
        {lines.map((line, index) => (
          <fieldset key={line.key} className="lookup">
            <legend>Journal line {index + 1}</legend>
            {line.account ? (
              <>
                <p>
                  {line.account.code} · {line.account.name}
                </p>
                <button
                  type="button"
                  className="text-button"
                  onClick={() => update(line.key, { account: null })}
                >
                  Change account {index + 1}
                </button>
              </>
            ) : (
              <CompanyLookup
                endpoint="accounts/?active=true"
                label={`Journal account ${index + 1}`}
                onSelect={(account) => update(line.key, { account })}
              />
            )}
            <label>
              Debit {index + 1}
              <input
                aria-label={`Debit ${index + 1}`}
                inputMode="decimal"
                maxLength={25}
                value={line.debit}
                onChange={(e) => update(line.key, { debit: e.target.value })}
              />
            </label>
            <label>
              Credit {index + 1}
              <input
                aria-label={`Credit ${index + 1}`}
                inputMode="decimal"
                maxLength={25}
                value={line.credit}
                onChange={(e) => update(line.key, { credit: e.target.value })}
              />
            </label>
            <label>
              Line memo {index + 1}
              <input
                aria-label={`Line memo ${index + 1}`}
                maxLength={500}
                value={line.memo}
                onChange={(e) => update(line.key, { memo: e.target.value })}
              />
            </label>
            <button
              type="button"
              className="text-button"
              disabled={lines.length <= 2}
              onClick={() =>
                setLines(lines.filter((row) => row.key !== line.key))
              }
            >
              Remove line {index + 1}
            </button>
          </fieldset>
        ))}
        <div className="form-actions">
          <button
            type="button"
            className="secondary"
            disabled={lines.length >= 100}
            onClick={() =>
              setLines([
                ...lines,
                {
                  key: crypto.randomUUID(),
                  account: null,
                  debit: "",
                  credit: "",
                  memo: "",
                },
              ])
            }
          >
            Add journal line
          </button>
          <button
            className="primary"
            disabled={lines.some((line) => !line.account)}
          >
            {initial ? "Save journal changes" : "Save journal draft"}
          </button>
        </div>
      </fieldset>
      {action.error && <ErrorNotice error={action.error} />}
    </form>
  );
}
