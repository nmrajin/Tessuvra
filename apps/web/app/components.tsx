import { useQuery } from "@tanstack/react-query";
import { createContext, useContext, useEffect, useRef } from "react";
import {
  ApiError,
  request,
  sessionKey,
  type Bootstrap,
  type Session,
} from "./lib/api";

export function useSession() {
  return useQuery({
    queryKey: sessionKey,
    queryFn: ({ signal }) => request<Session>("session/", { signal }),
    staleTime: 1000,
    refetchOnWindowFocus: "always",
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
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    ref.current?.focus();
  }, [error]);
  return (
    <div role="alert" className="error-notice" tabIndex={-1} ref={ref}>
      <p>{error instanceof Error ? error.message : "Something went wrong."}</p>
      {error instanceof ApiError && Object.keys(error.fields).length > 0 && (
        <ul>
          {Object.entries(error.fields).map(([field, messages]) => (
            <li key={field}>
              <strong>{field.replaceAll("_", " ")}:</strong>{" "}
              {Array.isArray(messages)
                ? messages.join(" ")
                : typeof messages === "object"
                  ? JSON.stringify(messages)
                  : String(messages)}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
