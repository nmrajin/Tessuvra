import { useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useSession } from "./components";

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
      window.location.replace(identity ? "/" : "/login");
    }
    previous.current = identity;
  }, [identity, session.data, client]);
  useEffect(() => {
    const reset = (path: string) => {
      client.clear();
      window.location.replace(path);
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
        if (event.data === "signed-out") reset("/login");
        else if (event.data === "signed-in") reset("/");
      };
    window.addEventListener("tessuvra-auth-expired", expired);
    window.addEventListener("pageshow", restored);
    return () => {
      channel?.close();
      window.removeEventListener("tessuvra-auth-expired", expired);
      window.removeEventListener("pageshow", restored);
    };
  }, [client]);
  return null;
}
