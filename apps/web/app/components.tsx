import { useQuery } from "@tanstack/react-query";
import { createContext, useContext } from "react";
import { request, sessionKey, type Bootstrap, type Session } from "./lib/api";

export function useSession() {
  return useQuery({
    queryKey: sessionKey,
    queryFn: () => request<Session>("session/"),
  });
}
export const CompanyContext = createContext<Bootstrap | null>(null);
export function useCompany() {
  const value = useContext(CompanyContext);
  if (!value) throw new Error("Company context missing");
  return value;
}
export function Loading() {
  return (
    <div className="panel loading" role="status">
      Loading workspace…
    </div>
  );
}
export function ErrorNotice({ error }: { error: unknown }) {
  return (
    <p role="alert" className="error-notice">
      {error instanceof Error ? error.message : "Something went wrong."}
    </p>
  );
}
