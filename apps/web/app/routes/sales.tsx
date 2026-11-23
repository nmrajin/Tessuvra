import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router";
import { CompanyLookup, type Choice } from "../company-lookup";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import type { components } from "../lib/generated/sales";
import { SalesFulfillment } from "../sales-fulfillment";
import { SalesReservations } from "../sales-reservations";

type S = components["schemas"];

export default function SalesOrders() {
  const c = useCompany(),
    [params, setParams] = useSearchParams(),
    [search, setSearch] = useState(""),
    [page, setPage] = useState(1);
  const allowed = c.permissions.read_sales;
  const canOrder =
    c.permissions.confirm_sales_orders &&
    c.permissions.read_catalog &&
    c.permissions.read_partners &&
    c.configuration.payload.modules.includes("sales");
  const current = params.get("order");
  const isNew = current === "new";
  const scope = [c.tenant.id, c.company.id];
  const path = (suffix: string) =>
    companyPath(c.tenant.id, c.company.id, "sales-orders/" + suffix);
  const query = new URLSearchParams({ search, page: String(page) });
  const history = useQuery({
    queryKey: ["sales-orders", ...scope, query.toString()],
    enabled: allowed && !current,
    queryFn: ({ signal }) =>
      request<S["SalesOrderPage"]>(path(`?${query}`), { signal }),
  });
  const order = useQuery({
    queryKey: ["sales-order", ...scope, current],
    enabled: allowed && !!current && !isNew,
    queryFn: ({ signal }) =>
      request<S["SalesOrderRead"]>(path(`${encodeURIComponent(current!)}/`), {
        signal,
      }),
  });
  if (!allowed)
    return (
      <section className="panel">
        <h1>Sales order read access required</h1>
      </section>
    );
  if (current)
    return (
      <>
        <p>
          <Link to="?">Sales orders</Link>
        </p>
        {isNew ? (
          canOrder ? (
            <CreateOrder
              onSaved={(row) => setParams({ order: row.id }, { replace: true })}
            />
          ) : (
            <section className="panel">
              <h1>Order confirmation unavailable</h1>
              <p>Enable Sales orders and check your company grants.</p>
            </section>
          )
        ) : (
          <>
            {order.error && <ErrorNotice error={order.error} />}
            {order.isPending && <Loading />}
            {order.data && (
              <>
                <OrderDetail key={order.data.id} order={order.data} />
                <SalesReservations key={order.data.id} order={order.data} />
                <SalesFulfillment key={order.data.id} order={order.data} />
              </>
            )}
          </>
        )}
      </>
    );
  return (
    <>
      <section className="page-heading">
        <div>
          <h1>Sales orders</h1>
          <p>Confirm and review customer orders.</p>
        </div>
        {canOrder && (
          <Link className="primary" to="?order=new">
            New sales order
          </Link>
        )}
      </section>
      <section className="panel document-details">
        <label>
          Search sales orders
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
        {history.error && <ErrorNotice error={history.error} />}
        {history.isPending && <Loading />}
        {history.data && (
          <>
            <div className="table-scroll">
              <table>
                <caption>Customer orders</caption>
                <thead>
                  <tr>
                    {[
                      "Order",
                      "Customer",
                      "Reference",
                      "Total before tax",
                      "Status",
                    ].map((label) => (
                      <th scope="col" key={label}>
                        {label}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {history.data.results.map((row) => (
                    <tr key={row.id}>
                      <th scope="row">
                        <Link to={`?order=${row.id}`}>{row.number}</Link>
                      </th>
                      <td>{row.customer_snapshot.name}</td>
                      <td>{row.reference || "—"}</td>
                      <td>
                        {row.total} {row.currency}
                      </td>
                      <td>{row.status}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {history.data.count === 0 && <p>No matching sales orders.</p>}
            <div className="pagination">
              <button
                className="secondary"
                disabled={!history.data.previous}
                onClick={() => setPage(page - 1)}
              >
                Previous orders
              </button>
              <span>Page {page}</span>
              <button
                className="secondary"
                disabled={!history.data.next}
                onClick={() => setPage(page + 1)}
              >
                Next orders
              </button>
            </div>
          </>
        )}
      </section>
    </>
  );
}

function CreateOrder({
  onSaved,
}: {
  onSaved: (row: S["SalesOrderRead"]) => void;
}) {
  const c = useCompany(),
    cache = useQueryClient(),
    [token] = useState(() => crypto.randomUUID()),
    [customer, setCustomer] = useState<Choice>(),
    [reference, setReference] = useState(""),
    [note, setNote] = useState(""),
    [lines, setLines] = useState<
      { item: Choice; quantity: string; unit_price: string }[]
    >([]);
  const mutation = useMutation({
    mutationFn: () =>
      request<S["SalesOrderRead"]>(
        companyPath(c.tenant.id, c.company.id, "sales-orders/"),
        {
          method: "POST",
          body: JSON.stringify({
            customer_id: customer?.id,
            reference,
            note,
            client_token: token,
            lines: lines.map(({ item, quantity, unit_price }) => ({
              item_id: item.id,
              quantity,
              unit_price,
            })),
          }),
        },
      ),
    onSuccess: async (row) => {
      await cache.invalidateQueries({ queryKey: ["sales-orders"] });
      onSaved(row);
    },
  });
  function update(id: string, field: "quantity" | "unit_price", value: string) {
    setLines((rows) =>
      rows.map((row) =>
        row.item.id === id ? { ...row, [field]: value } : row,
      ),
    );
  }
  return (
    <section className="panel document-details">
      <h1>New sales order</h1>
      <form
        className="settings-form"
        onSubmit={(event) => {
          event.preventDefault();
          mutation.mutate();
        }}
      >
        <CompanyLookup
          endpoint="partners/?active=true&role=customer"
          label="Customers"
          onSelect={setCustomer}
        />
        <p role="status">
          Selected customer ·{" "}
          {customer ? `${customer.code} · ${customer.name}` : "None"}
        </p>
        <label>
          Customer order reference
          <input
            maxLength={100}
            value={reference}
            onChange={(e) => setReference(e.target.value)}
          />
        </label>
        <label>
          Order note
          <textarea
            maxLength={1000}
            value={note}
            onChange={(e) => setNote(e.target.value)}
          />
        </label>
        {lines.length < 50 && (
          <CompanyLookup
            endpoint="items/?active=true"
            label="Sales items"
            onSelect={(item) =>
              setLines((rows) =>
                rows.some((row) => row.item.id === item.id)
                  ? rows
                  : [...rows, { item, quantity: "1", unit_price: "" }],
              )
            }
          />
        )}
        {lines.map((row, index) => (
          <fieldset key={row.item.id}>
            <legend>
              {row.item.code} · {row.item.name}{" "}
              {row.item.base_unit_code ? `(${row.item.base_unit_code})` : ""}
            </legend>
            <div className="form-grid">
              <label>
                Quantity {index + 1}
                <input
                  required
                  inputMode="decimal"
                  pattern="[0-9]+([.][0-9]{1,6})?"
                  maxLength={19}
                  value={row.quantity}
                  onChange={(e) =>
                    update(row.item.id, "quantity", e.target.value)
                  }
                />
              </label>
              <label>
                Unit price {index + 1}
                <input
                  required
                  inputMode="decimal"
                  pattern="[0-9]+([.][0-9]{1,4})?"
                  maxLength={17}
                  value={row.unit_price}
                  onChange={(e) =>
                    update(row.item.id, "unit_price", e.target.value)
                  }
                />
              </label>
            </div>
            <button
              type="button"
              className="secondary"
              onClick={() =>
                setLines((rows) =>
                  rows.filter((line) => line.item.id !== row.item.id),
                )
              }
            >
              Remove {row.item.code}
            </button>
          </fieldset>
        ))}
        <p>
          Confirmation records the agreed quantities and prices in{" "}
          {c.company.currency}. Fulfilment and invoice posting are separate
          steps.
        </p>
        {mutation.error && <ErrorNotice error={mutation.error} />}
        <button
          className="primary"
          disabled={mutation.isPending || !customer || !lines.length}
        >
          Confirm sales order
        </button>
      </form>
    </section>
  );
}

function OrderDetail({ order }: { order: S["SalesOrderRead"] }) {
  const c = useCompany(),
    cache = useQueryClient(),
    [reason, setReason] = useState(""),
    [version, setVersion] = useState<number>();
  const cancel = useMutation({
    mutationFn: () =>
      request<S["SalesOrderRead"]>(
        companyPath(
          c.tenant.id,
          c.company.id,
          `sales-orders/${order.id}/cancel/`,
        ),
        { method: "POST", body: JSON.stringify({ version, reason }) },
      ),
    onSuccess: async (row) => {
      setVersion(undefined);
      setReason("");
      cache.setQueryData(
        ["sales-order", c.tenant.id, c.company.id, order.id],
        row,
      );
      await cache.invalidateQueries({ queryKey: ["sales-orders"] });
    },
  });
  return (
    <section className="panel document-details">
      <h1>
        {order.number} ·{" "}
        {order.status === "confirmed" ? "Confirmed" : "Cancelled"}
      </h1>
      <p>
        {order.customer_snapshot.code} · {order.customer_snapshot.name}
      </p>
      {order.customer_snapshot.address && (
        <p className="preserve-text">{order.customer_snapshot.address}</p>
      )}
      {order.reference && <p>Customer reference {order.reference}</p>}
      <p className="preserve-text">{order.note}</p>
      <div className="table-scroll">
        <table>
          <caption>Confirmed quantities and prices</caption>
          <thead>
            <tr>
              {[
                "Item",
                "Ordered",
                "Delivered",
                "Remaining",
                "Unit",
                "Unit price",
                "Amount",
              ].map((label) => (
                <th scope="col" key={label}>
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {order.lines.map((line) => (
              <tr key={line.id}>
                <th scope="row">
                  {line.snapshot.item_code} · {line.snapshot.item_name}
                </th>
                <td>{line.quantity}</td>
                <td>{line.fulfilled_quantity}</td>
                <td>{line.remaining_quantity}</td>
                <td>{line.snapshot.unit_code}</td>
                <td>{line.unit_price}</td>
                <td>{line.amount}</td>
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr>
              <th scope="row" colSpan={6}>
                Total before tax
              </th>
              <td>
                {order.total} {order.currency}
              </td>
            </tr>
          </tfoot>
        </table>
      </div>
      {order.status === "cancelled" && (
        <p className="preserve-text">
          Cancelled by {order.cancelled_by} · {order.cancellation_reason}
        </p>
      )}
      {order.status === "confirmed" &&
        order.lines.every((line) => Number(line.fulfilled_quantity) === 0) &&
        c.permissions.cancel_sales_orders &&
        (version === undefined ? (
          <button
            className="secondary"
            onClick={() => setVersion(order.version)}
          >
            Cancel sales order
          </button>
        ) : (
          <form
            className="settings-form"
            onSubmit={(e) => {
              e.preventDefault();
              cancel.mutate();
            }}
          >
            <label>
              Cancellation reason
              <textarea
                required
                maxLength={1000}
                value={reason}
                onChange={(e) => setReason(e.target.value)}
              />
            </label>
            {cancel.error && <ErrorNotice error={cancel.error} />}
            <div className="form-actions">
              <button className="primary" disabled={cancel.isPending}>
                Confirm cancellation
              </button>
              <button
                type="button"
                className="secondary"
                disabled={cancel.isPending}
                onClick={() => setVersion(undefined)}
              >
                Keep order
              </button>
            </div>
          </form>
        ))}
    </section>
  );
}
