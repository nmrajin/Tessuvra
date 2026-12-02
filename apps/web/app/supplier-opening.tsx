import { useMemo, useState, type FormEvent } from "react";
import { useMutation } from "@tanstack/react-query";
import { CompanyLookup, type Choice } from "./company-lookup";
import { ErrorNotice, useCompany } from "./components";
import { type FinanceSchemas as S } from "./lib/accounting";
import { companyPath, request } from "./lib/api";

function minorUnits(value: string, precision: number) {
  if (!/^\d{1,20}(\.\d{1,4})?$/.test(value)) return null;
  const [whole, fraction = ""] = value.split(".");
  if (fraction.length > precision) return null;
  return BigInt(whole + fraction.padEnd(precision, "0"));
}

function parseInvoices(input: string, precision: number) {
  const invoices: S["OpeningInvoiceInputRequest"][] = [];
  const seen = new Set<string>();
  let total = 0n;
  for (const [index, line] of input.split(/\r?\n/).entries()) {
    if (!line.trim()) continue;
    if (invoices.length === 500) return { error: "Use up to 500 invoices." };
    const [supplier, reference, due_date, amount, ...extra] = line
      .split("\t")
      .map((value) => value.trim());
    const units = amount && minorUnits(amount, precision);
    const supplier_code = supplier.toUpperCase();
    if (
      !/^[A-Z0-9][A-Z0-9._-]{0,31}$/.test(supplier_code) ||
      !reference ||
      reference.length > 100 ||
      !/^\d{4}-\d{2}-\d{2}$/.test(due_date ?? "") ||
      !units ||
      units <= 0n ||
      extra.length
    ) {
      return {
        error: `Check the four tab-separated fields on row ${index + 1}.`,
      };
    }
    const key = `${supplier_code}\t${reference.toUpperCase()}`;
    if (seen.has(key))
      return { error: `Duplicate invoice reference on row ${index + 1}.` };
    seen.add(key);
    invoices.push({
      supplier_code,
      reference,
      kind: "invoice",
      due_date,
      amount,
    });
    total += units;
  }
  return { invoices, total };
}

export function SupplierOpeningForm({
  status,
  onSaved,
  onCancel,
}: {
  status: S["PayableOpeningStatus"];
  onSaved: (batch: S["PayableOpeningRead"]) => Promise<void>;
  onCancel: () => void;
}) {
  const company = useCompany();
  const [offset, setOffset] = useState<Choice>();
  const [token] = useState(() => crypto.randomUUID());
  const [entryDate, setEntryDate] = useState(status.posting_date);
  const [reference, setReference] = useState("");
  const [control, setControl] = useState("");
  const [lines, setLines] = useState("");
  const [source, setSource] = useState<"paste" | "csv">("paste");
  const [file, setFile] = useState<File | null>(null);
  const path = companyPath(
    company.tenant.id,
    company.company.id,
    "payables/opening/",
  );
  const preview = useMutation({
    mutationFn: (file: File) => {
      const body = new FormData();
      body.set("file", file);
      return request<S["OpeningCsvPreview"]>(`${path}csv/`, {
        method: "POST",
        body,
      });
    },
  });
  const parsed = useMemo(
    () => parseInvoices(lines, status.decimal_places),
    [lines, status.decimal_places],
  );
  const invoices =
    source === "paste" ? parsed.invoices : preview.data?.invoices;
  const invoiceTotal =
    source === "paste"
      ? parsed.total
      : invoices?.reduce(
          (total, { amount, kind }) =>
            total +
            (kind === "credit" ? -1n : 1n) * BigInt(amount.replace(".", "")),
          0n,
        );
  const controlUnits = minorUnits(control, status.decimal_places);
  const matchesControl = !!controlUnits && controlUnits === invoiceTotal;
  const ready =
    !!offset && !!invoices?.length && matchesControl && !preview.isPending;
  const save = useMutation({
    mutationFn: () => {
      const body: S["PayableOpeningInputRequest"] = {
        client_token: token,
        reference,
        entry_date: entryDate,
        offset_account_id: offset!.id,
        control_total: control,
        invoices: invoices!,
      };
      return request<S["PayableOpeningRead"]>(path, {
        method: "POST",
        body: JSON.stringify(body),
      });
    },
    onSuccess: onSaved,
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    if (ready && !save.isPending) save.mutate();
  }
  return (
    <section className="panel document-details">
      <h2>Import supplier opening balances</h2>
      <p>
        Use the unpaid invoice amounts and the reconciled payable control total
        from your previous system.
      </p>
      <form className="settings-form" onSubmit={submit}>
        <label>
          Opening batch reference
          <input
            required
            maxLength={100}
            value={reference}
            onChange={(event) => setReference(event.target.value)}
          />
        </label>
        <label>
          Ledger opening date
          <input
            required
            type="date"
            max={status.posting_date}
            value={entryDate}
            onChange={(event) => setEntryDate(event.target.value)}
          />
        </label>
        <CompanyLookup
          endpoint="accounts/?active=true&kind=equity"
          label="Opening equity accounts"
          onSelect={setOffset}
        />
        {offset && (
          <p>
            Opening equity account{" "}
            <strong>
              {offset.code} · {offset.name}
            </strong>
          </p>
        )}
        <label>
          Payable control total ({status.currency})
          <input
            required
            inputMode="decimal"
            maxLength={25}
            value={control}
            onChange={(event) => setControl(event.target.value)}
          />
        </label>
        <label>
          Invoice source
          <select
            value={source}
            disabled={preview.isPending || save.isPending}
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
              Opening invoice rows
              <textarea
                required
                rows={8}
                maxLength={120000}
                aria-describedby="opening-invoice-format"
                value={lines}
                onChange={(event) => setLines(event.target.value)}
              />
            </label>
            <p id="opening-invoice-format">
              Paste up to 500 tab-separated rows, with supplier code, invoice
              reference, due date (YYYY-MM-DD) and unpaid amount in that order.
              Start with the first invoice.
            </p>
          </>
        ) : (
          <>
            <a
              className="text-button"
              href={`/api/v1/${path}csv/`}
              download="tessuvra-supplier-opening-template.csv"
            >
              Download invoice CSV template
            </a>
            <label>
              Invoice CSV file
              <input
                type="file"
                accept=".csv,text/csv"
                aria-describedby="opening-invoice-csv-help"
                disabled={preview.isPending || save.isPending}
                onChange={(event) => {
                  setFile(event.target.files?.[0] ?? null);
                  preview.reset();
                }}
              />
            </label>
            <p id="opening-invoice-csv-help">
              Use a UTF-8 CSV file with up to 500 invoices. Due dates use
              YYYY-MM-DD.
            </p>
            <div className="form-actions">
              <button
                type="button"
                className="secondary"
                disabled={!file || preview.isPending || save.isPending}
                onClick={() => file && preview.mutate(file)}
              >
                Preview CSV
              </button>
            </div>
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
          </>
        )}
        <p role="status">
          {preview.isPending && "Checking CSV…"}
          {source === "paste" && parsed.error}
          {!!invoices?.length &&
            (control
              ? matchesControl
                ? `${invoices.length} ${invoices.length === 1 ? "invoice matches" : "invoices match"} the control total.`
                : "The invoice amounts must match the payable control total."
              : source === "csv" &&
                `${invoices.length} ${invoices.length === 1 ? "invoice is" : "invoices are"} ready to reconcile.`)}
        </p>
        {save.error && <ErrorNotice error={save.error} />}
        <div className="form-actions">
          <button className="primary" disabled={!ready || save.isPending}>
            Post opening supplier balances
          </button>
          <button
            className="secondary"
            type="button"
            onClick={onCancel}
            disabled={save.isPending}
          >
            Cancel
          </button>
        </div>
      </form>
    </section>
  );
}
