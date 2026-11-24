import type { components } from "./generated/foundation";

export type FoundationSchemas = components["schemas"];
export type CompanySummary = FoundationSchemas["CompanySummary"];
export type TenantSummary = FoundationSchemas["TenantSummary"];
export type Session = FoundationSchemas["SessionRead"];
export type Bootstrap = FoundationSchemas["BootstrapRead"];
export type Configuration = FoundationSchemas["ConfigurationPayload"];
export type Revision = FoundationSchemas["RevisionRead"];
export type WorkReference = FoundationSchemas["Work"];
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

export const authenticationSource = crypto.randomUUID();

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public fields: Record<string, unknown> = {},
  ) {
    super(message);
  }
}

export async function request<T>(
  path: string,
  options: RequestInit = {},
  responseType: "json" | "blob" = "json",
): Promise<T> {
  const csrf = document.cookie
    .split("; ")
    .find((value) => value.startsWith("csrftoken="))
    ?.split("=")
    .slice(1)
    .join("=");
  const headers = new Headers(options.headers);
  if (options.body && !(options.body instanceof FormData))
    headers.set("Content-Type", "application/json");
  if (csrf) headers.set("X-CSRFToken", decodeURIComponent(csrf));
  const response = await fetch(`/api/v1/${path}`, {
    ...options,
    headers,
    credentials: "same-origin",
  });
  const announce = (action: string) => {
    window.dispatchEvent(
      new CustomEvent("tessuvra-auth-local", { detail: action }),
    );
    if (typeof BroadcastChannel !== "undefined") {
      const channel = new BroadcastChannel("tessuvra-auth");
      channel.postMessage({ action, source: authenticationSource });
      channel.close();
    }
  };
  if (response.ok && path === "auth/logout/") announce("signed-out");
  if (response.status === 204) return undefined as T;
  if (response.ok && responseType === "blob")
    return (await response.blob()) as T;
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    if (body?.code === "authentication_required") {
      window.dispatchEvent(new Event("tessuvra-auth-expired"));
    }
    throw new ApiError(
      response.status,
      body?.code ?? "request_failed",
      body?.detail ?? "Request failed. Refresh and try again.",
      body?.fields ?? {},
    );
  }
  if (["auth/login/", "auth/mfa/verify/"].includes(path) && body?.authenticated)
    announce("signed-in");
  return body as T;
}

export const companyPath = (tenantId: string, id: string, path: string) =>
  `tenants/${tenantId}/companies/${id}/${path}`;
export const sessionKey = ["session"] as const;
export const bootstrapKey = (tenantId: string, id: string, email: string) =>
  ["bootstrap", email, tenantId, id] as const;
