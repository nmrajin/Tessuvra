import { useEffect, useRef, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router";
import { Boxes, Plus, Search } from "lucide-react";
import { ErrorNotice, Loading, useCompany } from "./components";
import { ApiError, companyPath, request } from "./lib/api";
import { MasterImportPanel } from "./master-import";
import type {
  MasterKind,
  MasterPage,
  MasterRecord,
  MasterSchemas,
  Item,
} from "./lib/masters";

export function MasterDataPage({ kind }: { kind: MasterKind }) {
  const company = useCompany();
  const allowed =
    kind === "partners"
      ? company.permissions.read_partners
      : company.permissions.read_catalog;
  if (!allowed)
    return (
      <section className="panel">
        <h1>Master data access required</h1>
        <p>Ask your company administrator for the relevant read grant.</p>
      </section>
    );
  return (
    <MasterList
      key={`${company.tenant.id}:${company.company.id}:${kind}`}
      kind={kind}
    />
  );
}

function MasterList({ kind }: { kind: MasterKind }) {
  const company = useCompany();
  const client = useQueryClient();
  const path = (suffix: string) =>
    companyPath(company.tenant.id, company.company.id, suffix);
  const key = ["masters", company.tenant.id, company.company.id];
  const [search, setSearch] = useState("");
  const [active, setActive] = useState("true");
  const [filter, setFilter] = useState("");
  const [page, setPage] = useState(1);
  const [editing, setEditing] = useState<MasterRecord | null | undefined>(
    undefined,
  );
  const [saved, setSaved] = useState("");
  const [importOpen, setImportOpen] = useState(false);
  const query = new URLSearchParams({ search, page: String(page) });
  if (active) query.set("active", active);
  if (filter) query.set(kind === "partners" ? "role" : "kind", filter);
  const list = useQuery({
    queryKey: [...key, kind, search, active, filter, page],
    queryFn: ({ signal }) =>
      request<MasterPage>(path(`${kind}/?${query}`), { signal }),
  });
  const mayExport =
    kind === "partners"
      ? company.permissions.export_partners
      : company.permissions.export_catalog;
  const exportController = useRef<AbortController | null>(null);
  useEffect(() => () => exportController.current?.abort(), []);
  const exportCsv = useMutation({
    mutationFn: async () => {
      const controller = new AbortController();
      exportController.current = controller;
      const filters = new URLSearchParams(query);
      filters.delete("page");
      const blob = await request<Blob>(
        path(`master-data/export/${kind}/?${filters}`),
        { signal: controller.signal },
        "blob",
      );
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `tessuvra-${kind}.csv`;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      await client.invalidateQueries({
        queryKey: ["activity", company.tenant.id, company.company.id],
      });
    },
  });
  const manage =
    kind === "partners"
      ? company.permissions.manage_partners
      : company.permissions.manage_catalog;
  const mayImport =
    manage &&
    (kind === "partners"
      ? company.permissions.import_partners
      : company.permissions.import_catalog);
  const label =
    kind === "units"
      ? "Units"
      : kind === "items"
        ? "Items"
        : `${company.configuration.payload.labels.customer}s & ${company.configuration.payload.labels.supplier}s`;
  const singular =
    kind === "units" ? "unit" : kind === "items" ? "item" : "partner";
  const refresh = async () => {
    // A filter request started before a save can still be returning old rows.
    await client.cancelQueries({ queryKey: key });
    await Promise.all([
      client.invalidateQueries({ queryKey: key }),
      client.invalidateQueries({
        queryKey: ["activity", company.tenant.id, company.company.id],
      }),
    ]);
  };
  return (
    <>
      <section className="page-heading">
        <div>
          <span className="eyebrow">SHARED MASTER DATA</span>
          <h1>{label}</h1>
          <p className="muted">
            {kind === "items"
              ? "The shared catalog for purchase requests, stock and sales orders."
              : kind === "units"
                ? "Define the base units your company uses to describe quantities."
                : "Keep one record for each business partner, with customer and supplier roles."}
          </p>
        </div>
        <div className="master-heading-actions">
          <button className="secondary" onClick={refresh}>
            Refresh records
          </button>
          {mayExport && (
            <button
              className="secondary"
              onClick={() => exportCsv.mutate()}
              disabled={exportCsv.isPending}
            >
              {exportCsv.isPending ? "Preparing CSV…" : "Download filtered CSV"}
            </button>
          )}
          {mayImport && (
            <button
              className="secondary"
              aria-expanded={importOpen}
              aria-controls={importOpen ? "master-import" : undefined}
              onClick={() => setImportOpen(!importOpen)}
            >
              {importOpen ? "Close CSV import" : "Import CSV"}
            </button>
          )}
          {manage && (
            <button
              className="primary"
              onClick={() => {
                setEditing(null);
                setSaved("");
              }}
            >
              <Plus size={16} />
              New {singular}
            </button>
          )}
        </div>
      </section>
      {exportCsv.error && <ErrorNotice error={exportCsv.error} />}
      {mayImport && importOpen && (
        <MasterImportPanel
          kind={kind}
          path={path(`master-data/import/${kind}/`)}
          onImported={refresh}
        />
      )}
      {saved && (
        <p role="status" className="success">
          {saved} saved.
        </p>
      )}
      {editing !== undefined && (
        <MasterEditor
          key={`${editing?.id ?? "new"}:${editing?.version ?? 0}`}
          kind={kind}
          record={editing}
          onClose={() => setEditing(undefined)}
          onSaved={async (record) => {
            setSaved(record.code);
            setEditing(undefined);
            await refresh();
          }}
        />
      )}
      <section className="panel">
        <div className="master-filters">
          <div className="search-field">
            <Search size={17} />
            <label className="sr-only" htmlFor="master-search">
              Search {kind}
            </label>
            <input
              id="master-search"
              placeholder="Search code or name"
              value={search}
              maxLength={100}
              onChange={(e) => {
                setSearch(e.target.value);
                setPage(1);
              }}
            />
          </div>
          <label>
            Status
            <select
              aria-label="Record status"
              value={active}
              onChange={(e) => {
                setActive(e.target.value);
                setPage(1);
              }}
            >
              <option value="true">Active records</option>
              <option value="false">Archived records</option>
              <option value="">All records</option>
            </select>
          </label>
          {kind !== "units" && (
            <label>
              {kind === "items" ? "Item type" : "Partner role"}
              <select
                aria-label={
                  kind === "items" ? "Filter item type" : "Partner role"
                }
                value={filter}
                onChange={(e) => {
                  setFilter(e.target.value);
                  setPage(1);
                }}
              >
                <option value="">
                  All {kind === "items" ? "types" : "roles"}
                </option>
                {kind === "items" ? (
                  <>
                    <option value="stock">Stock items</option>
                    <option value="service">Services</option>
                  </>
                ) : (
                  <>
                    <option value="customer">
                      {company.configuration.payload.labels.customer}
                    </option>
                    <option value="supplier">
                      {company.configuration.payload.labels.supplier}
                    </option>
                    <option value="both">Both roles</option>
                  </>
                )}
              </select>
            </label>
          )}
        </div>
        {list.isPending ? (
          <Loading />
        ) : list.error ? (
          <ErrorNotice error={list.error} />
        ) : (
          <>
            <div
              className="table-scroll"
              role="region"
              aria-label={`${label} table`}
              tabIndex={0}
            >
              <table>
                <thead>
                  <tr>
                    <th>CODE</th>
                    <th>NAME</th>
                    <th>
                      {kind === "units"
                        ? "PRECISION"
                        : kind === "items"
                          ? "TYPE / BASE UNIT"
                          : "ROLES / CONTACT"}
                    </th>
                    <th>STATUS</th>
                    <th>REVISION</th>
                    {manage && <th>ACTION</th>}
                  </tr>
                </thead>
                <tbody>
                  {list.data.results.map((row) => (
                    <tr key={row.id}>
                      <td>
                        <span className="code">
                          <Boxes size={15} />
                          {row.code}
                        </span>
                      </td>
                      <td>{row.name}</td>
                      <td>
                        {"decimal_places" in row ? (
                          `${row.decimal_places} decimal places`
                        ) : "kind" in row ? (
                          <>
                            {row.kind === "stock" ? "Stock item" : "Service"}
                            <small className="master-cell-note">
                              {row.base_unit_code} · {row.base_unit_name}
                            </small>
                          </>
                        ) : (
                          <>
                            {[
                              row.is_customer
                                ? company.configuration.payload.labels.customer
                                : null,
                              row.is_supplier
                                ? company.configuration.payload.labels.supplier
                                : null,
                            ]
                              .filter(Boolean)
                              .join(" · ")}
                            <small className="master-cell-note">
                              {row.email || row.phone || "—"}
                            </small>
                          </>
                        )}
                      </td>
                      <td>
                        <span className={row.is_active ? "status" : "pill"}>
                          {row.is_active ? "Active" : "Archived"}
                        </span>
                      </td>
                      <td>v{row.version}</td>
                      {manage && (
                        <td>
                          <button
                            className="text-button"
                            aria-label={`Edit ${row.code}`}
                            onClick={() => {
                              setEditing(row);
                              setSaved("");
                            }}
                          >
                            Edit
                          </button>
                        </td>
                      )}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {!list.data.count && (
              <p className="empty">
                No matching records.{" "}
                {manage
                  ? `Create a ${singular} or change the filters.`
                  : "Try a different search or ask your company administrator."}
              </p>
            )}
            <div className="pagination">
              <span>
                Page {page} · {list.data.count} records
              </span>
              <div>
                <button
                  className="secondary"
                  disabled={!list.data.previous}
                  onClick={() => setPage(page - 1)}
                >
                  Previous records
                </button>
                <button
                  className="secondary"
                  disabled={!list.data.next}
                  onClick={() => setPage(page + 1)}
                >
                  Next records
                </button>
              </div>
            </div>
          </>
        )}
      </section>
      <p className="muted small master-footnote">
        Changes are recorded in company activity. Archive records to retain
        their references.{" "}
        {kind === "items" &&
          "Stock balances, prices and financial postings are not part of this catalog."}
      </p>
    </>
  );
}

function initial(record: MasterRecord | null) {
  return {
    code: record?.code ?? "",
    name: record?.name ?? "",
    is_active: record?.is_active ?? true,
    decimal_places:
      record && "decimal_places" in record
        ? String(record.decimal_places)
        : "0",
    kind:
      record && "kind" in record
        ? record.kind
        : ("stock" as "stock" | "service"),
    base_unit_id: record && "base_unit_id" in record ? record.base_unit_id : "",
    description: record && "description" in record ? record.description : "",
    is_customer: record && "is_customer" in record ? record.is_customer : false,
    is_supplier: record && "is_supplier" in record ? record.is_supplier : true,
    email: record && "email" in record ? record.email : "",
    phone: record && "phone" in record ? record.phone : "",
    address: record && "address" in record ? record.address : "",
  };
}

function MasterEditor({
  kind,
  record,
  onClose,
  onSaved,
}: {
  kind: MasterKind;
  record: MasterRecord | null;
  onClose: () => void;
  onSaved: (record: MasterRecord) => Promise<void>;
}) {
  const company = useCompany();
  const path = (suffix: string) =>
    companyPath(company.tenant.id, company.company.id, suffix);
  const [form, setForm] = useState(() => initial(record));
  const [version, setVersion] = useState(record?.version);
  const [unitSearch, setUnitSearch] = useState("");
  const [unitPage, setUnitPage] = useState(1);
  const unitQuery = new URLSearchParams({
    active: "true",
    search: unitSearch,
    page: String(unitPage),
  });
  const units = useQuery({
    queryKey: [
      "masters",
      company.tenant.id,
      company.company.id,
      "unit-options",
      unitSearch,
      unitPage,
    ],
    queryFn: () =>
      request<MasterSchemas["UnitPage"]>(path(`units/?${unitQuery}`)),
    enabled: kind === "items" && !record,
  });
  const singular =
    kind === "units" ? "unit" : kind === "items" ? "item" : "partner";
  function body() {
    const base = {
      code: form.code,
      name: form.name,
      is_active: form.is_active,
    };
    if (kind === "units") {
      const create = {
        ...base,
        decimal_places: Number(form.decimal_places),
      } satisfies MasterSchemas["UnitCreateRequest"];
      return record
        ? ({
            ...create,
            version: version!,
          } satisfies MasterSchemas["UnitUpdateRequest"])
        : create;
    }
    if (kind === "items") {
      const create = {
        ...base,
        kind: form.kind,
        base_unit_id: form.base_unit_id,
        description: form.description,
      } satisfies MasterSchemas["ItemCreateRequest"];
      return record
        ? ({
            ...create,
            version: version!,
          } satisfies MasterSchemas["ItemUpdateRequest"])
        : create;
    }
    const create = {
      ...base,
      is_customer: form.is_customer,
      is_supplier: form.is_supplier,
      email: form.email,
      phone: form.phone,
      address: form.address,
    } satisfies MasterSchemas["PartnerCreateRequest"];
    return record
      ? ({
          ...create,
          version: version!,
        } satisfies MasterSchemas["PartnerUpdateRequest"])
      : create;
  }
  const save = useMutation({
    mutationFn: () =>
      request<MasterRecord>(path(`${kind}/${record ? record.id + "/" : ""}`), {
        method: record ? "PUT" : "POST",
        body: JSON.stringify(body()),
      }),
    onSuccess: onSaved,
  });
  const reload = useMutation({
    mutationFn: () => request<MasterRecord>(path(`${kind}/${record!.id}/`)),
    onSuccess: (latest) => {
      setForm(initial(latest));
      setVersion(latest.version);
      save.reset();
    },
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    save.mutate();
  }
  return (
    <form className="panel master-editor settings-form" onSubmit={submit}>
      <div className="section-heading">
        <h2>
          {record ? "Edit" : "New"} {singular}
        </h2>
        {record && <span className="pill">Version {version}</span>}
      </div>
      <div className="form-grid">
        <label>
          Code
          <input
            value={form.code}
            onChange={(e) => setForm({ ...form, code: e.target.value })}
            required
            maxLength={32}
            disabled={!!record}
            autoFocus={!record}
          />
        </label>
        <label>
          Name
          <input
            value={form.name}
            onChange={(e) => setForm({ ...form, name: e.target.value })}
            required
            maxLength={160}
          />
        </label>
      </div>
      {kind === "units" && (
        <label>
          Decimal places
          <input
            type="number"
            min={0}
            max={6}
            step={1}
            value={form.decimal_places}
            onChange={(e) =>
              setForm({ ...form, decimal_places: e.target.value })
            }
            required
            disabled={!!record}
          />
        </label>
      )}
      {kind === "items" && (
        <>
          <div className="form-grid">
            <label>
              Item type
              <select
                value={form.kind}
                onChange={(e) =>
                  setForm({ ...form, kind: e.target.value as Item["kind"] })
                }
                disabled={!!record}
              >
                <option value="stock">Stock item</option>
                <option value="service">Service</option>
              </select>
            </label>
            {record ? (
              <label>
                Base unit
                <input
                  readOnly
                  value={
                    "base_unit_code" in record
                      ? `${record.base_unit_code} · ${record.base_unit_name}`
                      : ""
                  }
                />
              </label>
            ) : (
              <label>
                Base unit
                <select
                  aria-label="Base unit"
                  value={form.base_unit_id}
                  onChange={(e) =>
                    setForm({ ...form, base_unit_id: e.target.value })
                  }
                  required
                >
                  <option value="">Select a unit</option>
                  {units.data?.results.map((unit) => (
                    <option key={unit.id} value={unit.id}>
                      {unit.code} · {unit.name}
                    </option>
                  ))}
                </select>
              </label>
            )}
          </div>
          {!record && (
            <div className="unit-lookup">
              <label>
                Find a unit
                <input
                  value={unitSearch}
                  onChange={(e) => {
                    setUnitSearch(e.target.value);
                    setUnitPage(1);
                    setForm({ ...form, base_unit_id: "" });
                  }}
                  maxLength={100}
                  placeholder="Search unit code or name"
                />
              </label>
              {units.error && <ErrorNotice error={units.error} />}
              <div className="form-actions">
                <button
                  type="button"
                  className="secondary"
                  disabled={unitPage === 1}
                  onClick={() => {
                    setUnitPage(unitPage - 1);
                    setForm({ ...form, base_unit_id: "" });
                  }}
                >
                  Previous units
                </button>
                <span>Unit page {unitPage}</span>
                <button
                  type="button"
                  className="secondary"
                  disabled={!units.data?.next}
                  onClick={() => {
                    setUnitPage(unitPage + 1);
                    setForm({ ...form, base_unit_id: "" });
                  }}
                >
                  Next units
                </button>
                <Link to="../units" className="text-button">
                  Manage units
                </Link>
              </div>
              {!units.isPending && !units.data?.count && (
                <p className="muted small">
                  No active units match. Create a unit before adding an item.
                </p>
              )}
            </div>
          )}
          <label>
            Description
            <textarea
              value={form.description}
              onChange={(e) =>
                setForm({ ...form, description: e.target.value })
              }
              maxLength={2000}
              rows={3}
            />
          </label>
        </>
      )}
      {kind === "partners" && (
        <>
          <fieldset>
            <legend>Partner roles</legend>
            <label className="checkbox">
              <input
                type="checkbox"
                checked={form.is_customer}
                onChange={(e) =>
                  setForm({ ...form, is_customer: e.target.checked })
                }
              />
              {company.configuration.payload.labels.customer}
            </label>
            <label className="checkbox">
              <input
                type="checkbox"
                checked={form.is_supplier}
                onChange={(e) =>
                  setForm({ ...form, is_supplier: e.target.checked })
                }
              />
              {company.configuration.payload.labels.supplier}
            </label>
          </fieldset>
          <div className="form-grid">
            <label>
              Email
              <input
                type="email"
                value={form.email}
                onChange={(e) => setForm({ ...form, email: e.target.value })}
                maxLength={254}
              />
            </label>
            <label>
              Phone
              <input
                value={form.phone}
                onChange={(e) => setForm({ ...form, phone: e.target.value })}
                maxLength={40}
              />
            </label>
          </div>
          <label>
            Address
            <textarea
              value={form.address}
              onChange={(e) => setForm({ ...form, address: e.target.value })}
              maxLength={1000}
              rows={3}
            />
          </label>
        </>
      )}
      <label className="checkbox">
        <input
          type="checkbox"
          checked={form.is_active}
          onChange={(e) => setForm({ ...form, is_active: e.target.checked })}
        />
        Active
      </label>
      {record && (
        <p className="muted small">
          Codes are fixed after creation. Unit precision, item type and base
          unit are also fixed to preserve the meaning of future documents.
        </p>
      )}
      {save.error && <ErrorNotice error={save.error} />}
      {reload.error && <ErrorNotice error={reload.error} />}
      <div className="form-actions">
        <button type="button" className="secondary" onClick={onClose}>
          Cancel
        </button>
        <button className="primary" disabled={save.isPending}>
          {save.isPending ? "Saving…" : `Save ${singular}`}
        </button>
        {save.error instanceof ApiError && save.error.status === 409 && (
          <button
            type="button"
            className="secondary"
            disabled={reload.isPending}
            onClick={() => reload.mutate()}
          >
            Reload latest record
          </button>
        )}
      </div>
    </form>
  );
}
