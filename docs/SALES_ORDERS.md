# Sales orders

Sales orders capture the items, quantities and agreed prices for a customer. Enable Sales orders in the published company configuration. Users need company sales-read access to browse orders. Confirming an order also requires sales confirmation, catalog read and partner read grants. Cancelling needs a separate grant. Production privileged-action MFA applies to confirmation and cancellation.

A confirmed order records an active company customer, one to fifty distinct stock or service items, the base unit, quantity, unit price and optional customer reference and note. The workspace uses paginated customer and item searches, then displays server-calculated amounts. The order freezes customer and item details as they stood at confirmation, and the total is stated before tax in the company's currency. Monetary calculations use exact decimals, round lines half up to four places, and add the rounded amounts. An active order's customer reference is unique for that customer when supplied.

Confirmation allocates a company-local calendar-year number and commits with the lines and audit event. A submission token binds retries to the same actor and values. An authorized user can cancel a confirmed order with a reason using the opened version. Cancellation retains all lines, prices and history. Users can view or cancel existing orders after disabling the module. Django admin provides scoped inspection and a link to the operational workspace.

PostgreSQL uses forced row policies, composite foreign keys and guards on both document tables. It rejects changes to confirmed lines and verifies line arithmetic and header totals at confirmation. The runtime check requires 41 protected tables and 29 guards. API and browser regressions exercise confirmation, retries, cancellation and history. PostgreSQL tests cover concurrent submissions and raw record guards.

## Fulfillment

Open a confirmed order and use **Record fulfillment** to enter part or all of the remaining quantity on each delivered line. Dispatches with stock items use one active warehouse per document. Service-only fulfillment requires no warehouse. The order and paginated fulfillment history show delivered and remaining quantities, the warehouse and linked stock issue where applicable, and reversal reasons.

Posting requires sales read and fulfillment grants. Posting stock also requires the Inventory module and inventory read, stock issue and catalog read grants. Reversing requires sales read and the fulfillment reversal grant. Stock reversals also require inventory read and reversal grants. Privileged sales actions require MFA in production. Disabled modules retain fulfillment history and corrections.

Stock dispatch uses the existing stock issue and moving-average valuation services. Companies with stock valuation enabled post dispatch cost to the configured stock issue expense account with an offset to inventory. A closed period, insufficient on-hand stock or incompatible later valuation activity blocks the whole relevant transaction. Service-only fulfillment creates no stock or cost journal. Posted fulfillment feeds customer invoicing and collections. Stock reservations remain open. See [customer accounting](RECEIVABLES.md).

Fulfillment locks the company and checks the remaining quantity before posting. The actor-bound submission token makes retries safe. Reverse a recorded dispatch from its sales order so the fulfillment and issue reverse together. Cancel the order after reversing all active fulfillment. Reversals restore the exact stock and valuation effects and keep the original history. PostgreSQL validates linked quantities, locks state transitions and requires the dispatch and its stock issue to share a reversal state at commit.
