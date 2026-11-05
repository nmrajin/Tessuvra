import { useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useSession } from "./components";
import { authenticationSource } from "./lib/api";

export function AuthenticationSync() {
  const client = useQueryClient();
  const session = useSession();
  const previous = useRef<string | null | undefined>(undefined);
  const identity = session.data?.authenticated
    ? session.data.user?.email
    : null;
  useEffect(() => {
    if (!session.data) return;
    if (previous.current && previous.current !== identity) {
      client.removeQueries({
        predicate: (query) => query.queryKey[0] !== "session",
      });
      client.getMutationCache().clear();
      if (identity || window.location.pathname !== "/login")
        window.location.replace(identity ? "/" : "/login");
    }
    previous.current = identity;
  }, [identity, session.data, client]);
  useEffect(() => {
    const reset = (path: string) => {
      previous.current = null;
      client.clear();
      if (path !== "/login" || window.location.pathname !== "/login")
        window.location.replace(path);
    };
    const local = () => {
      previous.current = null;
    };
    const expired = () => reset("/login");
    const restored = (event: PageTransitionEvent) => {
      if (event.persisted) {
        client.clear();
        window.location.reload();
      }
    };
    const channel =
      typeof BroadcastChannel !== "undefined"
        ? new BroadcastChannel("tessuvra-auth")
        : null;
    if (channel)
      channel.onmessage = (event) => {
        if (event.data?.source === authenticationSource) return;
        if (event.data?.action === "signed-out") reset("/login");
        else if (event.data?.action === "signed-in") reset("/");
      };
    window.addEventListener("tessuvra-auth-local", local);
    window.addEventListener("tessuvra-auth-expired", expired);
    window.addEventListener("pageshow", restored);
    return () => {
      channel?.close();
      window.removeEventListener("tessuvra-auth-local", local);
      window.removeEventListener("tessuvra-auth-expired", expired);
      window.removeEventListener("pageshow", restored);
    };
  }, [client]);
  return null;
}
