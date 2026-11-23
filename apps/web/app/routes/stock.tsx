import { useState, type FormEvent } from "react";
import { Link } from "react-router";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import type { PurchaseSchemas } from "../lib/purchasing";
type Warehouse = PurchaseSchemas["WarehouseRead"];
export default function Stock() {
  const company = useCompany();
  if (!company.permissions.read_inventory)
    return (
      <section className="panel">
        <h1>Inventory read access required</h1>
      </section>
    );
  return <StockWorkspace />;
}
function StockWorkspace() {
  const company = useCompany(),
    client = useQueryClient(),
    [tab, setTab] = useState<"balances" | "movements" | "warehouses">(
      "balances",
    ),
    [search, setSearch] = useState(""),
    [page, setPage] = useState(1),
    [edit, setEdit] = useState<Warehouse | null | undefined>(undefined);
  const endpoint =
    tab === "balances"
      ? "stock-balances"
      : tab === "movements"
        ? "stock-movements"
        : "warehouses";
  type Results =
    | PurchaseSchemas["StockBalancePage"]
    | PurchaseSchemas["StockMovementPage"]
    | PurchaseSchemas["WarehousePage"];
  const data = useQuery({
    queryKey: [
      "stock",
      company.tenant.id,
      company.company.id,
      tab,
      search,
      page,
    ],
    queryFn: ({ signal }) =>
      request<Results>(
        companyPath(
          company.tenant.id,
          company.company.id,
          `${endpoint}/?search=${encodeURIComponent(search)}&page=${page}`,
        ),
        { signal },
      ),
  });
  return (
    <>
      <section className="page-heading">
        <div>
          <span className="eyebrow">INVENTORY</span>
          <h1>Stock control</h1>
          <p className="muted">
            Warehouse balances, movements and a permanent document trail.
          </p>
        </div>
        {company.permissions.manage_inventory && (
          <button
            className="primary"
            onClick={() => {
              setTab("warehouses");
              setPage(1);
              setSearch("");
              setEdit(null);
            }}
          >
            New warehouse
          </button>
        )}
      </section>
      <p className="panel">
        Quantities use each item’s base unit. Available stock excludes units
        held for confirmed sales orders.
      </p>
      <p>
        <Link to="../stock-documents" relative="path">
          Stock documents
        </Link>
      </p>
      <div className="form-actions" role="group" aria-label="Stock views">
        {(["balances", "movements", "warehouses"] as const).map((value) => (
          <button
            key={value}
            className={tab === value ? "primary" : "secondary"}
            aria-pressed={tab === value}
            onClick={() => {
              setTab(value);
              setPage(1);
              setSearch("");
            }}
          >
            {value === "balances"
              ? "On hand"
              : value === "movements"
                ? "Movement history"
                : "Warehouses"}
          </button>
        ))}
      </div>
      {edit !== undefined && (
        <WarehouseEditor
          key={`${edit?.id ?? "new"}:${edit?.version ?? 0}`}
          record={edit}
          onClose={() => setEdit(undefined)}
          onSaved={async () => {
            await client.invalidateQueries({ queryKey: ["stock"] });
            setEdit(undefined);
          }}
        />
      )}
      <section className="panel document-details">
        <label>
          Search stock records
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
        {data.error && <ErrorNotice error={data.error} />}{" "}
        {data.isPending && <Loading />}
        <div className="table-scroll">
          <table>
            <caption className="sr-only">
              {tab === "balances"
                ? "Warehouse stock balances"
                : tab === "movements"
                  ? "Stock movement history"
                  : "Company warehouses"}
            </caption>
            <thead>
              <tr>
                {(tab === "warehouses"
                  ? ["Warehouse", "Name", "State", "Actions"]
                  : tab === "balances"
                    ? [
                        "Warehouse",
                        "Item",
                        "On hand",
                        "Reserved",
                        "Available",
                        "Unit",
                      ]
                    : [
                        "Document",
                        "Warehouse",
                        "Item",
                        "Quantity",
                        "Unit",
                        "Movement",
                      ]
                ).map((label) => (
                  <th key={label} scope="col">
                    {label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {tab === "warehouses"
                ? (data.data as PurchaseSchemas["WarehousePage"])?.results.map(
                    (row) => (
                      <tr key={row.id}>
                        <td>{row.code}</td>
                        <td>{row.name}</td>
                        <td>{row.is_active ? "Active" : "Archived"}</td>
                        <td>
                          {company.permissions.manage_inventory && (
                            <button
                              className="text-button"
                              onClick={() => setEdit(row)}
                            >
                              Edit {row.code}
                            </button>
                          )}
                        </td>
                      </tr>
                    ),
                  )
                : tab === "balances"
                  ? (
                      data.data as PurchaseSchemas["StockBalancePage"]
                    )?.results.map((row) => (
                      <tr key={`${row.warehouse_id}:${row.item_id}`}>
                        <td>{row.warehouse_code}</td>
                        <td>
                          {row.item_code} · {row.item_name}
                        </td>
                        <td>{row.quantity}</td>
                        <td>{row.reserved_quantity}</td>
                        <td>{row.available_quantity}</td>
                        <td>{row.unit_code}</td>
                      </tr>
                    ))
                  : (
                      data.data as PurchaseSchemas["StockMovementPage"]
                    )?.results.map((row) => (
                      <tr key={row.id}>
                        <td>
                          {row.stock_document_id ? (
                            <Link
                              to={`../stock-documents/${row.stock_document_id}`}
                              relative="path"
                            >
                              {row.stock_document_number}
                            </Link>
                          ) : (
                            row.receipt_number
                          )}
                        </td>
                        <td>{row.warehouse_code}</td>
                        <td>{row.item_code}</td>
                        <td>{row.quantity}</td>
                        <td>{row.unit_code}</td>
                        <td>
                          {row.kind} · {row.actor}
                        </td>
                      </tr>
                    ))}
            </tbody>
          </table>
        </div>
        {data.data?.count === 0 && <p>No matching records.</p>}
        <div className="pagination">
          <button
            className="secondary"
            disabled={!data.data?.previous}
            onClick={() => setPage(page - 1)}
          >
            Previous records
          </button>
          <span>
            Page {page} · {data.data?.count ?? 0} records
          </span>
          <button
            className="secondary"
            disabled={!data.data?.next}
            onClick={() => setPage(page + 1)}
          >
            Next records
          </button>
        </div>
      </section>
    </>
  );
}
function WarehouseEditor({
  record,
  onClose,
  onSaved,
}: {
  record: Warehouse | null;
  onClose: () => void;
  onSaved: () => Promise<void>;
}) {
  const company = useCompany(),
    [code, setCode] = useState(record?.code ?? ""),
    [name, setName] = useState(record?.name ?? ""),
    [active, setActive] = useState(record?.is_active ?? true);
  const save = useMutation({
    mutationFn: () =>
      request(
        companyPath(
          company.tenant.id,
          company.company.id,
          `warehouses/${record ? record.id + "/" : ""}`,
        ),
        {
          method: record ? "PUT" : "POST",
          body: JSON.stringify({
            code,
            name,
            is_active: active,
            ...(record ? { version: record.version } : {}),
          }),
        },
      ),
    onSuccess: onSaved,
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    save.mutate();
  }
  return (
    <form className="panel settings-form document-details" onSubmit={submit}>
      <h2>{record ? "Edit warehouse" : "Create warehouse"}</h2>
      <label>
        Warehouse code
        <input
          required
          maxLength={32}
          disabled={!!record}
          value={code}
          onChange={(e) => setCode(e.target.value)}
        />
      </label>
      <label>
        Warehouse name
        <input
          required
          maxLength={160}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      <label className="checkbox">
        <input
          type="checkbox"
          checked={active}
          onChange={(e) => setActive(e.target.checked)}
        />
        Warehouse active
      </label>
      {save.error && <ErrorNotice error={save.error} />}
      <div className="form-actions">
        <button className="primary" disabled={save.isPending}>
          Save warehouse
        </button>
        <button type="button" className="secondary" onClick={onClose}>
          Close warehouse editor
        </button>
      </div>
    </form>
  );
}
