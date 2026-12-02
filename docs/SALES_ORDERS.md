# Sales orders

Sales orders capture the items, quantities and agreed prices for a customer. Enable Sales orders in the published company configuration. Users need company sales-read access to browse orders. Confirming an order also requires sales confirmation, catalog read and partner read grants. Cancelling needs a separate grant. Production privileged-action MFA applies to confirmation and cancellation.

A confirmed order records an active company customer, one to fifty distinct stock or service items, the base unit, quantity, unit price and optional customer reference and note. The workspace uses paginated customer and item searches, then displays server-calculated amounts. The order freezes customer and item details as they stood at confirmation, and the total is stated before tax in the company's currency. Monetary calculations use exact decimals, round lines half up to four places, and add the rounded amounts. An active order's customer reference is unique for that customer when supplied.

Confirmation allocates a company-local calendar-year number and commits with the lines and audit event. A submission token binds retries to the same actor and values. An authorized user can cancel a confirmed order with a reason using the opened version. Cancellation retains all lines, prices and history. Users can view or cancel existing orders after disabling the module. Django admin provides scoped inspection and a link to the operational workspace.

PostgreSQL uses forced row policies, composite foreign keys and guards on both document tables. It rejects changes to confirmed lines and verifies line arithmetic and header totals at confirmation. The runtime check requires 46 protected tables and 48 guards. API and browser regressions exercise confirmation, retries, cancellation and history. PostgreSQL tests cover concurrent submissions and raw record guards.

## Fulfillment

Open a confirmed order and use **Record fulfillment** to enter part or all of the remaining quantity on each delivered line. Dispatches with stock items use one active warehouse per document. Service-only fulfillment requires no warehouse. The order and paginated fulfillment history show delivered and remaining quantities, the warehouse and linked stock issue where applicable, and reversal reasons.

Posting requires sales read and fulfillment grants. Posting stock also requires the Inventory module and inventory read, stock issue and catalog read grants. Reversing requires sales read and the fulfillment reversal grant. Stock reversals also require inventory read and reversal grants. Privileged sales actions require MFA in production. Disabled modules retain fulfillment history and corrections.

Stock dispatch uses the existing stock issue and moving-average valuation services. Companies with stock valuation enabled post dispatch cost to the configured stock issue expense account with an offset to inventory. A closed period, insufficient on-hand stock or incompatible later valuation activity blocks the whole relevant transaction. Service-only fulfillment creates no stock or cost journal. Posted fulfillment feeds customer invoicing, collections and credit notes for saleable stock returns. See [customer accounting](RECEIVABLES.md).

Fulfillment locks the company and checks the remaining quantity before posting. The actor-bound submission token makes retries safe. Reverse a recorded dispatch from its sales order so the fulfillment and issue reverse together. Cancel the order after reversing all active fulfillment. Reversals restore the exact stock and valuation effects and keep the original history. PostgreSQL validates linked quantities, locks state transitions and requires the dispatch and its stock issue to share a reversal state at commit.


## Stock reservations

Open a confirmed order and use **Reserve stock** to hold a quantity from one stock line at an active warehouse. Reserve at other warehouses with separate entries. Each warehouse and order line can have one unreleased reservation. To change its warehouse or quantity, release the existing entry and create another with the new details. Reservation quantity is bounded by both available warehouse stock and the unreserved remainder of the order. Reservations apply only to stock items. They leave on-hand quantities, valuation and journals unchanged.

Posting fulfillment uses the order's hold at the selected warehouse first, then available stock. Units held at other warehouses stay committed until fulfilled there or released. Stock balances show on-hand, reserved and available quantities. Transfers, standalone issues, supplier returns and outbound corrections can use only available stock. A reversed fulfillment restores the linked reservation if it is still unreleased. Cancelling the order releases all its holds after active fulfillment has been reversed.

Creation requires the Sales and Inventory modules, sales and inventory read access, and the sales reservation grant. The same grant permits release after disabling either module. Privileged-action MFA applies in production. Releases require a reason and retain history. PostgreSQL serializes reservations with stock movements and checks that remaining holds are backed by stock when fulfillment and its stock issue commit.

A reservation can carry an optional expiry, set only when it is created and never edited; the time must be in the future, and a retry with the same token but a different expiry is rejected. Without an expiry the hold lasts until released. Once the expiry passes, the hold lapses on its own with no background job: it counts as zero held for stock availability, balances, delivery matching and the order-quantity check, and the database guards agree because they use the database clock. A lapsed hold stays unreleased, and the list shows it as expired, until someone releases it, cancellation releases it, or a new reservation is made for the same line and warehouse. That new reservation releases the lapsed one first, with a reason beginning "Expired at". To change an expiry, release the hold and reserve again. Reversing a fulfillment that used a hold which has since lapsed restores no hold.

### Automatic allocation

Allocation is available through the API only; the web app has no allocation control yet.

Instead of choosing warehouses, the allocation endpoint (`POST .../sales-orders/{id}/reservations/allocate/`) holds a requested quantity of one order line across warehouses in a single request. Candidate warehouses are the company's active warehouses that have no live hold for that line; holds cannot be topped up, so release one first to change it. Any lapsed but unreleased hold on the line is released first (reason beginning "Expired at") in the same transaction. Available stock is on-hand less other live holds, and warehouses with nothing available are skipped. Warehouses are filled in order of most available stock, with ties broken by warehouse code ascending, taking the smaller of what the warehouse offers and what remains.

If the candidates together cannot cover the quantity, the whole request is rejected with a 409 stating how much is available, and nothing is created. The quantity, precision, expiry, permission and module rules are the same as for a single reservation, including the limit of the unreserved order quantity. Allocation runs under the company lock, so competing allocations cannot overbook stock.

Each request carries an `allocation_token`. Every hold it creates stores that token, and each hold's own retry token is derived from it and its warehouse. Repeating the same request returns the original holds (HTTP 200) without recomputing, even if stock has changed since. Reusing the token with different details, or a token already used as a single reservation's token, is rejected with a 409. Each created hold is audited as a normal reservation with the allocation token added, and is released, expired and fulfilled like any other.
