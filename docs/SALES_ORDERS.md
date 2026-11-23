# Sales orders

Sales orders capture the items, quantities and agreed prices for a customer. Enable Sales orders in the published company configuration. Users need company sales-read access to browse orders. Confirming an order also requires sales confirmation, catalog read and partner read grants. Cancelling needs a separate grant. Production privileged-action MFA applies to confirmation and cancellation.

A confirmed order records an active company customer, one to fifty distinct stock or service items, the base unit, quantity, unit price and optional customer reference and note. The workspace uses paginated customer and item searches, then displays server-calculated amounts. The order freezes customer and item details as they stood at confirmation, and the total is stated before tax in the company's currency. Monetary calculations use exact decimals, round lines half up to four places, and add the rounded amounts. An active order's customer reference is unique for that customer when supplied.

Confirmation allocates a company-local calendar-year number and commits with the lines and audit event. A submission token binds retries to the same actor and values. An authorized user can cancel a confirmed order with a reason using the opened version. Cancellation retains all lines, prices and history. Users can view or cancel existing orders after disabling the module. Django admin provides scoped inspection and a link to the operational workspace.

PostgreSQL uses forced row policies, composite foreign keys and guards on both document tables. It rejects changes to confirmed lines and verifies line arithmetic and header totals at confirmation. The runtime check now requires 37 protected tables and 19 guards. API and browser regressions exercise confirmation, retries, cancellation and history. PostgreSQL tests cover concurrent submissions and raw record guards.

Order confirmation does not reserve or ship stock, post a journal, invoice a customer or receive a payment. Quote management, reservation, fulfilment, invoicing, receivables and credit control remain later milestones.
