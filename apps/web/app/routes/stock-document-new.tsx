import { invalidateStockAccounting } from "../lib/accounting";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useSearchParams } from "react-router";
import { ErrorNotice, Loading, useCompany } from "../components";
import { CompanyLookup, type Choice } from "../company-lookup";
import { companyPath, request } from "../lib/api";
import type { PurchaseSchemas } from "../lib/purchasing";
import { stockKindLabel } from "./stock-documents";
import {
  StockCorrectionForm,
  type CorrectionKind,
} from "../stock-correction-form";
type MovementKind = "transfer" | "issue" | "supplier_return";
type Kind = MovementKind | CorrectionKind;
type ReturnSource = PurchaseSchemas["ReturnSourceRead"];
export default function NewStockDocument() {
  const company = useCompany(),
    [params] = useSearchParams(),
    receiptId = params.get("receipt") || "",
    [epoch, setEpoch] = useState(0);
  const [kind, setKind] = useState<Kind>(
    receiptId
      ? "supplier_return"
      : company.permissions.transfer_stock
        ? "transfer"
        : company.permissions.issue_stock
          ? "issue"
          : company.permissions.open_stock
            ? "opening"
            : "count",
  );
  const allowed =
    company.permissions.read_inventory &&
    (kind === "supplier_return"
      ? company.permissions.return_stock &&
        company.permissions.read_requisitions
      : company.permissions.read_catalog &&
        (kind === "transfer"
          ? company.permissions.transfer_stock
          : kind === "opening"
            ? company.permissions.open_stock
            : kind === "count"
              ? company.permissions.count_stock
              : company.permissions.issue_stock));
  const source = useQuery({
    queryKey: [
      "return-source",
      company.tenant.id,
      company.company.id,
      receiptId,
    ],
    enabled: !!receiptId && allowed,
    queryFn: ({ signal }) =>
      request<ReturnSource>(
        companyPath(
          company.tenant.id,
          company.company.id,
          `purchase-receipts/${receiptId}/return-source/`,
        ),
        { signal },
      ),
  });
  if (!allowed)
    return (
      <section className="panel">
        <h1>Stock posting access required</h1>
        <p>
          Posting requires stock read access and the selected action grant.
          Check catalog or purchasing access for the selected operation.
        </p>
      </section>
    );
  if (
    !company.configuration.payload.modules.includes("inventory") ||
    (kind === "supplier_return" &&
      !company.configuration.payload.modules.includes("purchasing"))
  )
    return (
      <section className="panel">
        <h1>Stock posting disabled</h1>
        <p>
          Enable the required modules in Company settings to post new documents.
        </p>
      </section>
    );
  if (receiptId && source.error) return <ErrorNotice error={source.error} />;
  if (receiptId && !source.data) return <Loading />;
  return (
    <>
      <section className="page-heading">
        <div>
          <Link to=".." relative="path">
            Stock documents
          </Link>
          <h1>New {stockKindLabel(kind).toLowerCase()}</h1>
        </div>
      </section>
      {!receiptId && (
        <label>
          Stock operation
          <select
            aria-label="Stock operation"
            value={kind}
            onChange={(e) => setKind(e.target.value as Kind)}
          >
            {company.permissions.transfer_stock && (
              <option value="transfer">Warehouse transfer</option>
            )}
            {company.permissions.issue_stock && (
              <option value="issue">Stock issue</option>
            )}
            {company.permissions.open_stock && (
              <option value="opening">Opening stock</option>
            )}
            {company.permissions.count_stock && (
              <option value="count">Stock count adjustment</option>
            )}
          </select>
        </label>
      )}
      {receiptId && (
        <button
          className="secondary"
          onClick={async () => {
            await source.refetch();
            setEpoch((n) => n + 1);
          }}
        >
          Reload return quantities and discard edits
        </button>
      )}
      {kind === "opening" || kind === "count" ? (
        <StockCorrectionForm key={kind} kind={kind} />
      ) : (
        <PostingForm
          key={`${kind}:${receiptId}:${epoch}`}
          kind={kind}
          source={source.data}
        />
      )}
    </>
  );
}
function PostingForm({
  kind,
  source,
}: {
  kind: MovementKind;
  source?: ReturnSource;
}) {
  const company = useCompany(),
    navigate = useNavigate(),
    client = useQueryClient();
  const [token] = useState(() => crypto.randomUUID()),
    [sourceVersion] = useState(source?.version),
    [warehouse, setWarehouse] = useState<Choice | null>(null),
    [destination, setDestination] = useState<Choice | null>(null),
    [items, setItems] = useState<Choice[]>([]),
    [quantities, setQuantities] = useState<Record<string, string>>({}),
    [reason, setReason] = useState(""),
    [reference, setReference] = useState("");
  const lines = source
    ? source.lines.map((line) => ({
        id: line.id,
        code: line.item_code,
        name: line.item_name,
        unit: line.unit_code,
        returnable: line.returnable_quantity,
      }))
    : items.map((item) => ({
        ...item,
        unit: item.base_unit_code || "base unit",
        returnable: null,
      }));
  const stale = source && sourceVersion !== source.version;
  const action = useMutation({
    mutationFn: () =>
      request<PurchaseSchemas["StockDocumentRead"]>(
        companyPath(company.tenant.id, company.company.id, "stock-documents/"),
        {
          method: "POST",
          body: JSON.stringify({
            kind,
            client_token: token,
            reason,
            reference,
            source_warehouse_id: warehouse?.id || null,
            destination_warehouse_id: destination?.id || null,
            receipt_id: source?.id || null,
            receipt_version: sourceVersion ?? null,
            lines: lines
              .filter((line) => (quantities[line.id] || "").trim() !== "")
              .map((line) => ({
                [kind === "supplier_return" ? "receipt_line_id" : "item_id"]:
                  line.id,
                quantity: quantities[line.id],
              })),
          }),
        },
      ),
    onSuccess: async (row) => {
      await Promise.all([
        invalidateStockAccounting(client),
        client.invalidateQueries({ queryKey: ["stock"] }),
        client.invalidateQueries({ queryKey: ["stock-documents"] }),
        client.invalidateQueries({ queryKey: ["purchase-receipts"] }),
        client.invalidateQueries({ queryKey: ["return-source"] }),
      ]);
      navigate(`../${row.id}`, { relative: "path" });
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
      <h2>Movement quantities</h2>
      <p>
        Quantities use the item’s base unit. Posting checks current availability
        for every selected item.
      </p>
      {source && (
        <p>
          Receipt {source.number} · {source.warehouse_code}. Returns retain the
          original received quantities on the purchase order. Order replacements
          through a new approved request.
        </p>
      )}
      {stale && (
        <p role="alert">
          This receipt changed. Reload return quantities before posting; your
          entered quantities have been retained.
        </p>
      )}
      {source?.reversed_at && (
        <p role="alert">
          This receipt was reversed and cannot accept supplier returns.
        </p>
      )}
      <fieldset disabled={action.isPending}>
        <legend>Stock document entry</legend>
        {!source && (
          <>
            <CompanyLookup
              endpoint="warehouses/?active=true"
              label="Source warehouses"
              onSelect={setWarehouse}
            />
            <p>Source: {warehouse?.code || "Select a warehouse"}</p>
          </>
        )}
        {kind === "transfer" && (
          <>
            <CompanyLookup
              endpoint="warehouses/?active=true"
              label="Destination warehouses"
              onSelect={setDestination}
            />
            <p>Destination: {destination?.code || "Select a warehouse"}</p>
          </>
        )}
        {!source && items.length < 50 && (
          <CompanyLookup
            endpoint="items/?active=true&kind=stock"
            label="Stock items"
            onSelect={(item) =>
              setItems((rows) =>
                rows.some((row) => row.id === item.id) ? rows : [...rows, item],
              )
            }
          />
        )}
        {lines.length === 0 && (
          <p>
            {source
              ? "This receipt has no stock lines."
              : "Select stock items to move."}
          </p>
        )}
        {lines.map((line, index) => (
          <div className="panel" key={line.id}>
            <p>
              {line.code} · {line.name} · {line.unit}
              {line.returnable !== null && ` · Returnable: ${line.returnable}`}
            </p>
            <label>
              Stock quantity {index + 1}
              <input
                aria-label={`Stock quantity ${index + 1}`}
                inputMode="decimal"
                maxLength={25}
                required={!source}
                value={quantities[line.id] || ""}
                onChange={(e) =>
                  setQuantities({ ...quantities, [line.id]: e.target.value })
                }
              />
            </label>
            {!source && (
              <button
                type="button"
                className="text-button"
                aria-label={`Remove ${line.code}`}
                onClick={() =>
                  setItems(items.filter((item) => item.id !== line.id))
                }
              >
                Remove item
              </button>
            )}
          </div>
        ))}
        <label>
          Movement reason
          <textarea
            aria-label="Movement reason"
            maxLength={1000}
            required
            value={reason}
            onChange={(e) => setReason(e.target.value)}
          />
        </label>
        <label>
          Business reference
          <input
            maxLength={160}
            value={reference}
            onChange={(e) => setReference(e.target.value)}
          />
        </label>
        <button
          className="primary"
          disabled={
            action.isPending ||
            !!stale ||
            !!source?.reversed_at ||
            lines.length === 0 ||
            (!source && !warehouse) ||
            (kind === "transfer" && !destination)
          }
        >
          Post stock document
        </button>
      </fieldset>
      {action.error && <ErrorNotice error={action.error} />}
    </form>
  );
}
