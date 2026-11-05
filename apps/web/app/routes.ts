import { index, route, type RouteConfig } from "@react-router/dev/routes";

export default [
  index("routes/home.tsx"),
  route("login", "routes/login.tsx"),
  route("tenants/:tenantId/companies/:companyId", "routes/company.tsx", [
    index("routes/overview.tsx"),
    route("work-references", "routes/work-references.tsx"),
    route("settings", "routes/settings.tsx"),
  ]),
] satisfies RouteConfig;
