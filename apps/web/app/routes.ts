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
  ]),
] satisfies RouteConfig;
