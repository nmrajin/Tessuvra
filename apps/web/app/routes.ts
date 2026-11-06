import { index, route, type RouteConfig } from "@react-router/dev/routes";

export default [
  index("routes/home.tsx"),
  route("login", "routes/login.tsx"),
  route("security", "routes/security.tsx"),
  route("invite", "routes/invite.tsx"),
  route("tenants/:tenantId/companies/:companyId", "routes/company.tsx", [
    index("routes/overview.tsx"),
    route("work-references", "routes/work-references.tsx"),
    route("settings", "routes/settings.tsx"),
    route("access", "routes/access.tsx"),
    route("items", "routes/items.tsx"),
    route("units", "routes/units.tsx"),
    route("partners", "routes/partners.tsx"),
    route("purchase-orders", "routes/purchase-orders.tsx"),
    route("purchase-orders/new", "routes/purchase-order-new.tsx"),
    route("purchase-orders/:orderId", "routes/purchase-order.tsx"),
    route("stock-documents", "routes/stock-documents.tsx"),
    route("stock-documents/new", "routes/stock-document-new.tsx"),
    route("stock-documents/:documentId", "routes/stock-document.tsx"),
    route("stock", "routes/stock.tsx"),
    route("requisitions", "routes/requisitions.tsx"),
    route("requisitions/:requisitionId", "routes/requisition.tsx"),
    route("requisition-policy", "routes/requisition-policy.tsx"),
  ]),
] satisfies RouteConfig;
