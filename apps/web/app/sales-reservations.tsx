import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CompanyLookup, type Choice } from "./company-lookup";
import { ErrorNotice, Loading, useCompany } from "./components";
import { companyPath, request } from "./lib/api";
import type { components } from "./lib/generated/sales";

type Sales = components["schemas"];

export function SalesReservations({
  order,
}: {
  order: Sales["SalesOrderRead"];
}) {
  const company = useCompany();
  if (
    !company.permissions.read_inventory ||
    !order.lines.some((line) => line.snapshot.kind === "stock")
  )
    return null;
  return <Reservations order={order} />;
}

function Reservations({ order }: { order: Sales["SalesOrderRead"] }) {
  const company = useCompany();
  const cache = useQueryClient();
  const scope = [company.tenant.id, company.company.id];
  const key = ["sales-reservations", ...scope, order.id];
  const endpoint = companyPath(
    company.tenant.id,
    company.company.id,
    `sales-orders/${order.id}/reservations/`,
  );
  const [page, setPage] = useState(1);
  const [creating, setCreating] = useState(false);
  const [releasing, setReleasing] = useState<Sales["ReservationRead"]>();
  const [reason, setReason] = useState("");
  const [notice, setNotice] = useState("");
  const history = useQuery({
    queryKey: [...key, page],
    queryFn: ({ signal }) =>
      request<Sales["SalesReservationPage"]>(`${endpoint}?page=${page}`, {
        signal,
      }),
  });
  const refresh = async () => {
    await cache.cancelQueries({ queryKey: key });
    await Promise.all([
      cache.invalidateQueries({ queryKey: key }),
      cache.invalidateQueries({ queryKey: ["activity", ...scope] }),
      cache.invalidateQueries({ queryKey: ["stock", ...scope] }),
    ]);
  };
  const release = useMutation({
    mutationFn: (id: string) =>
      request<Sales["ReservationRead"]>(`${endpoint}${id}/release/`, {
        method: "POST",
        body: JSON.stringify({ reason }),
      }),
    onSuccess: async (row) => {
      setReleasing(undefined);
      setReason("");
      setNotice(`Reservation released for ${row.item_code}.`);
      await refresh();
    },
  });
  const lines = order.lines.filter(
    (line) =>
      line.snapshot.kind === "stock" && Number(line.remaining_quantity) > 0,
  );
  const modules = company.configuration.payload.modules;
  const mayManage =
    order.status === "confirmed" && company.permissions.reserve_sales_stock;
  const canCreate =
    mayManage &&
    modules.includes("sales") &&
    modules.includes("inventory") &&
    lines.length > 0;
  return (
    <section className="panel document-details" aria-label="Stock reservations">
      <h2>Stock reservations</h2>
      {notice && <p role="status">{notice}</p>}
      {canCreate &&
        (creating ? (
          <ReservationForm
            lines={lines}
            endpoint={endpoint}
            onClose={() => setCreating(false)}
            onSaved={async (row) => {
              setCreating(false);
              setPage(1);
              setNotice(
                `Reserved ${row.quantity} ${row.unit_code} of ${row.item_code}.`,
              );
              await refresh();
            }}
          />
        ) : (
          <button
            className="primary"
            onClick={() => {
              setNotice("");
              setCreating(true);
            }}
          >
            Reserve stock
          </button>
        ))}
      {history.isPending && <Loading />}
      {history.error && <ErrorNotice error={history.error} />}
      {history.data?.count === 0 && <p>No reservations recorded.</p>}
      {history.data?.results.map((row) => (
        <details key={row.id} className="panel">
          <summary>
            {row.item_code} · {row.warehouse_code} ·{" "}
            {row.released_at
              ? "Released"
              : `${row.held_quantity} ${row.unit_code} held`}
          </summary>
          <p>
            Reserved {row.quantity} {row.unit_code} · Used by dispatch{" "}
            {row.consumed_quantity}
          </p>
          {row.released_at && (
            <p className="preserve-text">
              Released by {row.released_by} · {row.release_reason}
            </p>
          )}
          {mayManage && !row.released_at && releasing?.id !== row.id && (
            <button
              className="secondary"
              disabled={release.isPending}
              onClick={() => {
                release.reset();
                setReason("");
                setReleasing(row);
              }}
            >
              Release reservation
            </button>
          )}
          {releasing?.id === row.id && (
            <form
              className="settings-form"
              onSubmit={(event) => {
                event.preventDefault();
                if (reason.trim() && !release.isPending) release.mutate(row.id);
              }}
            >
              <label>
                Reservation release reason
                <textarea
                  required
                  maxLength={1000}
                  value={reason}
                  onChange={(event) => setReason(event.target.value)}
                />
              </label>
              {release.error && <ErrorNotice error={release.error} />}
              <div className="form-actions">
                <button
                  className="primary"
                  disabled={release.isPending || !reason.trim()}
                >
                  Confirm reservation release
                </button>
                <button
                  type="button"
                  className="secondary"
                  disabled={release.isPending}
                  onClick={() => setReleasing(undefined)}
                >
                  Keep reservation
                </button>
              </div>
            </form>
          )}
        </details>
      ))}
      {(history.data?.previous || history.data?.next) && (
        <div className="form-actions">
          <button
            className="secondary"
            disabled={!history.data.previous}
            onClick={() => setPage(page - 1)}
          >
            Previous reservations
          </button>
          <button
            className="secondary"
            disabled={!history.data.next}
            onClick={() => setPage(page + 1)}
          >
            Next reservations
          </button>
        </div>
      )}
    </section>
  );
}

function ReservationForm({
  lines,
  endpoint,
  onClose,
  onSaved,
}: {
  lines: Sales["SalesLineRead"][];
  endpoint: string;
  onClose: () => void;
  onSaved: (row: Sales["ReservationRead"]) => Promise<void>;
}) {
  const [line, setLine] = useState(lines.length === 1 ? lines[0].id : "");
  const [warehouse, setWarehouse] = useState<Choice>();
  const [quantity, setQuantity] = useState("");
  const [token] = useState(() => crypto.randomUUID());
  const save = useMutation({
    mutationFn: () => {
      const body: Sales["ReservationInputRequest"] = {
        order_line_id: line,
        warehouse_id: warehouse!.id,
        quantity: quantity.trim(),
        client_token: token,
      };
      return request<Sales["ReservationRead"]>(endpoint, {
        method: "POST",
        body: JSON.stringify(body),
      });
    },
    onSuccess: onSaved,
  });
  const ready = line && warehouse && quantity.trim();
  return (
    <form
      className="settings-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (ready && !save.isPending) save.mutate();
      }}
    >
      <label>
        Order line to reserve
        <select
          value={line}
          onChange={(event) => setLine(event.target.value)}
          required
        >
          <option value="">Select an order line</option>
          {lines.map((row) => (
            <option key={row.id} value={row.id}>
              {row.snapshot.item_code} · {row.snapshot.item_name}
            </option>
          ))}
        </select>
      </label>
      <CompanyLookup
        endpoint="warehouses/?active=true"
        label="Reservation warehouses"
        onSelect={setWarehouse}
      />
      <p role="status">
        {warehouse
          ? `Selected warehouse · ${warehouse.code}`
          : "Choose a reservation warehouse."}
      </p>
      <label>
        Quantity to reserve
        <input
          required
          inputMode="decimal"
          maxLength={19}
          value={quantity}
          onChange={(event) => setQuantity(event.target.value)}
        />
      </label>
      {save.error && <ErrorNotice error={save.error} />}
      <div className="form-actions">
        <button className="primary" disabled={!ready || save.isPending}>
          Save reservation
        </button>
        <button
          type="button"
          className="secondary"
          disabled={save.isPending}
          onClick={onClose}
        >
          Discard reservation
        </button>
      </div>
    </form>
  );
}
