import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { CompanyLookup, type Choice } from "./company-lookup";
import { ErrorNotice, Loading, useCompany } from "./components";
import { invalidateStockAccounting } from "./lib/accounting";
import { companyPath, request } from "./lib/api";
import type { PurchaseSchemas as S } from "./lib/purchasing";

export type CorrectionKind = "opening" | "count";

export function StockCorrectionForm({ kind }: { kind: CorrectionKind }) {
  const company = useCompany();
  const [warehouse, setWarehouse] = useState<Choice>();
  const [item, setItem] = useState<Choice>();
  const [revision, setRevision] = useState(0);
  const endpoint = companyPath(
    company.tenant.id,
    company.company.id,
    "stock-corrections/",
  );
  const bucket = useQuery({
    queryKey: [
      "stock-correction",
      company.tenant.id,
      company.company.id,
      warehouse?.id,
      item?.id,
    ],
    enabled: !!warehouse && !!item,
    queryFn: ({ signal }) =>
      request<S["CorrectionBucketRead"]>(
        `${endpoint}?warehouse_id=${warehouse!.id}&item_id=${item!.id}`,
        { signal },
      ),
  });
  return (
    <>
      <section
        className="panel document-details"
        aria-label="Warehouse and item"
      >
        <CompanyLookup
          endpoint="warehouses/?active=true"
          label="Correction warehouses"
          onSelect={setWarehouse}
        />
        <CompanyLookup
          endpoint="items/?active=true&kind=stock"
          label="Correction stock items"
          onSelect={setItem}
        />
        {warehouse && item && (
          <p>
            {warehouse.code} · {item.code} · {item.name}
          </p>
        )}
      </section>
      {warehouse && item && (
        <>
          {bucket.error && <ErrorNotice error={bucket.error} />}
          {bucket.isPending && <Loading />}
          {bucket.data && (
            <CorrectionDetails
              key={`${kind}:${warehouse.id}:${item.id}:${revision}`}
              endpoint={endpoint}
              kind={kind}
              warehouse={warehouse}
              item={item}
              current={bucket.data}
              onReload={async () => {
                const refreshed = await bucket.refetch();
                if (refreshed.isSuccess) setRevision((value) => value + 1);
              }}
            />
          )}
        </>
      )}
    </>
  );
}

function CorrectionDetails({
  endpoint,
  kind,
  warehouse,
  item,
  current,
  onReload,
}: {
  endpoint: string;
  kind: CorrectionKind;
  warehouse: Choice;
  item: Choice;
  current: S["CorrectionBucketRead"];
  onReload: () => Promise<void>;
}) {
  const company = useCompany();
  const cache = useQueryClient();
  const navigate = useNavigate();
  const [snapshot] = useState(current);
  const [token] = useState(() => crypto.randomUUID());
  const [quantity, setQuantity] = useState("");
  const [value, setValue] = useState("");
  const [offset, setOffset] = useState<Choice>();
  const [reason, setReason] = useState("");
  const [reference, setReference] = useState("");
  const [reloading, setReloading] = useState(false);
  const valued = snapshot.currency !== null;
  const needsValue = valued && Number(snapshot.on_hand) === 0;
  const needsEquity = valued && kind === "opening";
  const stale =
    current.last_movement_id !== snapshot.last_movement_id ||
    current.currency !== snapshot.currency;
  const mayPost =
    (!valued || company.permissions.read_finance) &&
    (kind !== "opening" || snapshot.opening_allowed);
  const save = useMutation({
    mutationFn: () => {
      const body: S["StockCorrectionInputRequest"] = {
        kind,
        warehouse_id: warehouse.id,
        offset_account_id: needsEquity ? offset?.id : null,
        client_token: token,
        reason,
        reference,
        lines: [
          {
            item_id: item.id,
            expected_movement_id: snapshot.last_movement_id,
            counted_quantity: quantity,
            entered_value: needsValue ? value : null,
          },
        ],
      };
      return request<S["StockDocumentRead"]>(endpoint, {
        method: "POST",
        body: JSON.stringify(body),
      });
    },
    onSuccess: async (row) => {
      await Promise.all([
        invalidateStockAccounting(cache),
        cache.invalidateQueries({ queryKey: ["stock"] }),
        cache.invalidateQueries({ queryKey: ["stock-documents"] }),
        cache.invalidateQueries({ queryKey: ["stock-correction"] }),
      ]);
      navigate(`../${row.id}`, { relative: "path" });
    },
  });
  const ready =
    mayPost &&
    !stale &&
    !reloading &&
    !save.isPending &&
    (!needsEquity || !!offset);
  return (
    <form
      className="panel settings-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (ready) save.mutate();
      }}
    >
      <h2>{kind === "opening" ? "Opening quantity" : "Physical count"}</h2>
      <p>
        On hand at lookup · {snapshot.on_hand} {item.base_unit_code}
      </p>
      {stale && (
        <p role="alert">
          The stock snapshot changed. Reload it before posting.
        </p>
      )}
      {kind === "opening" && !snapshot.opening_allowed && (
        <p role="alert">
          This warehouse item already has stock activity. Use a count adjustment
          to record a physical difference.
        </p>
      )}
      {valued && !company.permissions.read_finance && (
        <p role="alert">
          Valued stock corrections require finance read access.
        </p>
      )}
      <fieldset disabled={save.isPending || !mayPost || stale || reloading}>
        <legend>Correction details</legend>
        <label>
          {kind === "opening"
            ? "Units on hand at opening"
            : "Counted units on hand"}
          <input
            inputMode="decimal"
            required
            maxLength={39}
            value={quantity}
            onChange={(event) => setQuantity(event.target.value)}
          />
        </label>
        {needsValue && (
          <label>
            Total value of added units ({snapshot.currency})
            <input
              inputMode="decimal"
              required
              maxLength={25}
              value={value}
              onChange={(event) => setValue(event.target.value)}
            />
          </label>
        )}
        {needsEquity && company.permissions.read_finance && (
          <>
            <CompanyLookup
              endpoint="accounts/?active=true&kind=equity"
              label="Opening equity accounts"
              onSelect={setOffset}
            />
            <p role="status">
              {offset
                ? `Selected equity account · ${offset.code}`
                : "Choose the opening equity account."}
            </p>
          </>
        )}
        <label>
          Correction reason
          <textarea
            required
            maxLength={1000}
            value={reason}
            onChange={(event) => setReason(event.target.value)}
          />
        </label>
        <label>
          Business reference
          <input
            maxLength={160}
            value={reference}
            onChange={(event) => setReference(event.target.value)}
          />
        </label>
      </fieldset>
      {save.error && <ErrorNotice error={save.error} />}
      <div className="form-actions">
        <button className="primary" disabled={!ready}>
          {kind === "opening" ? "Post opening stock" : "Post count adjustment"}
        </button>
        <button
          type="button"
          className="secondary"
          disabled={save.isPending || reloading}
          onClick={async () => {
            setReloading(true);
            try {
              await onReload();
            } finally {
              setReloading(false);
            }
          }}
        >
          Reload balance and clear entries
        </button>
      </div>
    </form>
  );
}
