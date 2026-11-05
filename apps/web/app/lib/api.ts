export interface CompanySummary {
  id: string;
  name: string;
  role: "admin" | "member";
}
export interface TenantSummary {
  id: string;
  name: string;
  role: "admin" | "member";
  companies: CompanySummary[];
}
export interface Session {
  authenticated: boolean;
  user: { email: string; name: string } | null;
  tenants: TenantSummary[];
  deployment_mode: "saas" | "standalone";
}
export interface Configuration {
  brand: { display_name: string; accent: string };
  modules: string[];
  labels: { work_reference: string; customer: string; supplier: string };
}
export interface Bootstrap {
  tenant: { id: string; name: string };
  company: { id: string; name: string; currency: string; timezone: string };
  role: "admin" | "member";
  permissions: {
    configure_company: boolean;
    draft_configuration: boolean;
    publish_configuration: boolean;
    read_work_reference: boolean;
    create_work_reference: boolean;
    read_activity: boolean;
    manage_access: boolean;
    read_catalog: boolean;
    manage_catalog: boolean;
    read_partners: boolean;
    manage_partners: boolean;
  };
  configuration: { version: number; payload: Configuration };
  module_registry: Record<string, { label: string; available: boolean }>;
}
export interface Revision {
  id: string;
  version: number;
  base_version: number;
  status: "draft" | "published";
  payload: Configuration;
  published_at: string | null;
}
export interface WorkReference {
  id: string;
  code: string;
  title: string;
  description: string;
  created_at: string;
}
export interface Page<T> {
  count: number;
  next: string | null;
  previous: string | null;
  results: T[];
}
export interface Activity {
  id: number;
  action: string;
  actor: string;
  occurred_at: string;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
  ) {
    super(message);
  }
}

export async function request<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const csrf = document.cookie
    .split("; ")
    .find((value) => value.startsWith("csrftoken="))
    ?.split("=")
    .slice(1)
    .join("=");
  const headers = new Headers(options.headers);
  if (options.body) headers.set("Content-Type", "application/json");
  if (csrf) headers.set("X-CSRFToken", decodeURIComponent(csrf));
  const response = await fetch(`/api/v1/${path}`, {
    ...options,
    headers,
    credentials: "same-origin",
  });
  if (response.status === 204) return undefined as T;
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const fields =
      body?.fields && Object.keys(body.fields).length
        ? ` ${JSON.stringify(body.fields)}`
        : "";
    throw new ApiError(
      response.status,
      body?.code ?? "request_failed",
      (body?.detail ?? "Request failed. Refresh and try again.") + fields,
    );
  }
  return body as T;
}

export const companyPath = (tenantId: string, id: string, path: string) =>
  `tenants/${tenantId}/companies/${id}/${path}`;
export const sessionKey = ["session"] as const;
export const bootstrapKey = (tenantId: string, id: string, email: string) =>
  ["bootstrap", email, tenantId, id] as const;
