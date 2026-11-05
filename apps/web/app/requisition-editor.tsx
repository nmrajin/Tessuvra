import { useState, type FormEvent } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { ErrorNotice, useCompany } from "./components";
import { companyPath, request, type Page } from "./lib/api";
import type { Requisition, PurchaseSchemas } from "./lib/purchasing";

type Choice = {
  id: string;
  code: string;
  name?: string;
  title?: string;
  base_unit_code?: string;
};
function Lookup({
  kind,
  label,
  onChoose,
}: {
  kind: "items" | "partners" | "work-references";
  label: string;
  onChoose: (row: Choice) => void;
}) {
  const company = useCompany();
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const params = new URLSearchParams({ search, page: String(page) });
  if (kind !== "work-references") params.set("active", "true");
  if (kind === "partners") params.set("role", "supplier");
  const list = useQuery({
    queryKey: [
      "requisition-lookup",
      company.tenant.id,
      company.company.id,
      kind,
      search,
      page,
    ],
    queryFn: ({ signal }) =>
      request<Page<Choice>>(
        companyPath(
          company.tenant.id,
          company.company.id,
          `${kind}/?${params}`,
        ),
        { signal },
      ),
  });
  return (
    <fieldset className="lookup">
      <legend>{label}</legend>
      <label>
        Search {label.toLowerCase()}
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
      {list.error && <ErrorNotice error={list.error} />}
      <ul className="lookup-results">
        {list.data?.results.map((row) => (
          <li key={row.id}>
            <span>
              {row.code} · {row.name || row.title}
              {row.base_unit_code ? ` (${row.base_unit_code})` : ""}
            </span>
            <button
              type="button"
              className="text-button"
              aria-label={`Select ${row.code}`}
              onClick={() => onChoose(row)}
            >
              Select
            </button>
          </li>
        ))}
      </ul>
      {list.isPending && <p role="status">Loading choices…</p>}
      {list.data?.count === 0 && <p>No matching records.</p>}
      <div className="pagination">
        <button
          type="button"
          className="secondary"
          disabled={!list.data?.previous}
          onClick={() => setPage(page - 1)}
        >
          Previous choices
        </button>
        <span>Page {page}</span>
        <button
          type="button"
          className="secondary"
          disabled={!list.data?.next}
          onClick={() => setPage(page + 1)}
        >
          Next choices
        </button>
      </div>
    </fieldset>
  );
}

export function RequisitionEditor({
  record,
  canSave = true,
  onSaved,
  onClose,
}: {
  record?: Requisition;
  canSave?: boolean;
  onSaved: (row: Requisition) => void;
  onClose: () => void;
}) {
  const company = useCompany();
  const [token] = useState(() => crypto.randomUUID());
  const [title, setTitle] = useState(record?.title ?? "");
  const [purpose, setPurpose] = useState(record?.purpose ?? "");
  const [needed, setNeeded] = useState(record?.needed_by ?? "");
  const [lines, setLines] = useState(
    () =>
      record?.lines.map((line) => ({
        item_id: line.item_id,
        quantity: line.quantity,
        note: line.note,
        label: `${line.item_code} · ${line.item_name} (${line.unit_code})`,
      })) ?? [],
  );
  const [supplier, setSupplier] = useState(record?.supplier_id ?? "");
  const [work, setWork] = useState(record?.work_reference_id ?? "");
  const [supplierName, setSupplierName] = useState(
    supplier ? "Existing supplier selected" : "No supplier selected",
  );
  const [workName, setWorkName] = useState(
    work ? "Existing work reference selected" : "No work reference selected",
  );
  const [lookup, setLookup] = useState<
    "items" | "partners" | "work-references" | null
  >(null);
  const save = useMutation({
    mutationFn: () => {
      const values: PurchaseSchemas["UpdateInputRequest"] = {
        title,
        purpose,
        needed_by: needed || null,
        supplier_id: supplier || null,
        work_reference_id: work || null,
        lines: lines.map(({ item_id, quantity, note }) => ({
          item_id,
          quantity,
          note,
        })),
        version: record?.version ?? 1,
      };
      const body:
        | PurchaseSchemas["CreateInputRequest"]
        | PurchaseSchemas["UpdateInputRequest"] = record
        ? values
        : {
            title: values.title,
            purpose,
            lines: values.lines,
            needed_by: values.needed_by,
            supplier_id: values.supplier_id,
            work_reference_id: values.work_reference_id,
            client_token: token,
          };
      return request<Requisition>(
        companyPath(
          company.tenant.id,
          company.company.id,
          `requisitions/${record ? record.id + "/" : ""}`,
        ),
        { method: record ? "PUT" : "POST", body: JSON.stringify(body) },
      );
    },
    onSuccess: onSaved,
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    save.mutate();
  }
  function choose(row: Choice) {
    if (lookup === "items" && !lines.some((line) => line.item_id === row.id))
      setLines([
        ...lines,
        {
          item_id: row.id,
          quantity: "1",
          note: "",
          label: `${row.code} · ${row.name} (${row.base_unit_code})`,
        },
      ]);
    if (lookup === "partners") {
      setSupplier(row.id);
      setSupplierName(`${row.code} · ${row.name}`);
    }
    if (lookup === "work-references") {
      setWork(row.id);
      setWorkName(`${row.code} · ${row.title}`);
    }
    setLookup(null);
  }
  return (
    <form className="panel settings-form requisition-editor" onSubmit={submit}>
      <h2>{record ? "Edit draft requisition" : "New requisition"}</h2>
      <label>
        Requisition title
        <input
          required
          maxLength={160}
          value={title}
          onChange={(e) => setTitle(e.target.value)}
        />
      </label>
      <label>
        Purpose
        <textarea
          aria-label="Purpose"
          maxLength={2000}
          value={purpose}
          onChange={(e) => setPurpose(e.target.value)}
        />
      </label>
      <label>
        Needed by
        <input
          type="date"
          value={needed}
          onChange={(e) => setNeeded(e.target.value)}
        />
      </label>
      <h3>Requested items</h3>
      <p className="muted small">
        Quantities use each item’s base unit. Save a draft, then submit it for
        independent approval.
      </p>
      {lines.map((line, index) => (
        <fieldset key={line.item_id} className="requisition-line">
          <legend>{line.label}</legend>
          <label>
            Quantity {index + 1}
            <input
              required
              type="number"
              min="0.000001"
              step="any"
              value={line.quantity}
              onChange={(e) =>
                setLines(
                  lines.map((value, i) =>
                    i === index
                      ? { ...value, quantity: e.target.value }
                      : value,
                  ),
                )
              }
            />
          </label>
          <label>
            Line note {index + 1}
            <input
              maxLength={500}
              value={line.note}
              onChange={(e) =>
                setLines(
                  lines.map((value, i) =>
                    i === index ? { ...value, note: e.target.value } : value,
                  ),
                )
              }
            />
          </label>
          <button
            type="button"
            className="text-button"
            aria-label={`Remove ${line.label}`}
            onClick={() => setLines(lines.filter((_, i) => i !== index))}
          >
            Remove item
          </button>
        </fieldset>
      ))}
      <button
        type="button"
        className="secondary"
        disabled={lines.length >= 50}
        onClick={() => setLookup(lookup === "items" ? null : "items")}
      >
        Add item
      </button>
      <h3>Optional references</h3>
      {company.permissions.read_partners && (
        <div>
          <p>{supplierName}</p>
          <button
            type="button"
            className="text-button"
            onClick={() => setLookup(lookup === "partners" ? null : "partners")}
          >
            Choose supplier
          </button>
          {supplier && (
            <button
              type="button"
              className="text-button"
              onClick={() => {
                setSupplier("");
                setSupplierName("No supplier selected");
              }}
            >
              Clear supplier
            </button>
          )}
        </div>
      )}
      {company.permissions.read_work_reference && (
        <div>
          <p>{workName}</p>
          <button
            type="button"
            className="text-button"
            onClick={() =>
              setLookup(lookup === "work-references" ? null : "work-references")
            }
          >
            Choose work reference
          </button>
          {work && (
            <button
              type="button"
              className="text-button"
              onClick={() => {
                setWork("");
                setWorkName("No work reference selected");
              }}
            >
              Clear work reference
            </button>
          )}
        </div>
      )}
      {lookup && (
        <Lookup
          key={lookup}
          kind={lookup}
          label={
            lookup === "items"
              ? "Items"
              : lookup === "partners"
                ? "Suppliers"
                : "Work references"
          }
          onChoose={choose}
        />
      )}
      {save.error && <ErrorNotice error={save.error} />}
      <div className="form-actions">
        <button
          className="primary"
          disabled={save.isPending || !lines.length || !canSave}
        >
          {save.isPending ? "Saving…" : "Save requisition draft"}
        </button>
        <button type="button" className="secondary" onClick={onClose}>
          Close editor
        </button>
      </div>
    </form>
  );
}
