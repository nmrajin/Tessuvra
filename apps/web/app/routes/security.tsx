import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, Navigate, useNavigate } from "react-router";
import { ShieldCheck } from "lucide-react";
import { ErrorNotice, Loading, useSession } from "../components";
import { request } from "../lib/api";

export default function SecurityPage() {
  const session = useSession();
  const client = useQueryClient();
  const navigate = useNavigate();
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [setup, setSetup] = useState<{ secret: string; uri: string } | null>(
    null,
  );
  const [recovery, setRecovery] = useState<string[]>([]);
  const status = useQuery({
    queryKey: ["security"],
    queryFn: () =>
      request<{ enabled: boolean; recovery_codes_remaining: number }>(
        "auth/security/",
      ),
    enabled: !!session.data?.authenticated,
  });
  const begin = useMutation({
    mutationFn: () =>
      request<{ secret: string; uri: string }>("auth/security/", {
        method: "POST",
        body: JSON.stringify({ password }),
      }),
    onSuccess: setSetup,
  });
  const confirm = useMutation({
    mutationFn: () =>
      request<{ recovery_codes: string[] }>("auth/security/confirm/", {
        method: "POST",
        body: JSON.stringify({ code }),
      }),
    onSuccess: (data) => {
      setRecovery(data.recovery_codes);
      setSetup(null);
      setPassword("");
      setCode("");
      client.invalidateQueries({ queryKey: ["security"] });
    },
  });
  const disable = useMutation({
    mutationFn: () =>
      request("auth/security/disable/", {
        method: "POST",
        body: JSON.stringify({ password, code }),
      }),
    onSuccess: () => {
      setRecovery([]);
      setPassword("");
      setCode("");
      client.invalidateQueries({ queryKey: ["security"] });
    },
  });
  const logout = useMutation({
    mutationFn: () => request("auth/logout/", { method: "POST" }),
    onSuccess: () => {
      client.clear();
      navigate("/login");
    },
  });
  if (session.data && !session.data.authenticated)
    return <Navigate to="/login" replace />;
  if (session.error || status.error)
    return <ErrorNotice error={session.error || status.error} />;
  if (!status.data) return <Loading />;
  return (
    <main id="main-content" tabIndex={-1} className="account-page">
      <div className="section-heading">
        <Link to="/">← Workspace</Link>
        <button className="text-button" onClick={() => logout.mutate()}>
          Sign out
        </button>
      </div>
      <span className="eyebrow">YOUR ACCOUNT</span>
      <h1>
        <ShieldCheck size={28} /> Account security
      </h1>
      <p className="muted">
        Protect {session.data?.user?.email} across every customer account.
      </p>
      <section className="panel settings-form">
        <h2>
          Authenticator MFA {status.data.enabled ? "is enabled" : "setup"}
        </h2>
        {status.data.enabled && (
          <p>
            {status.data.recovery_codes_remaining} recovery codes remaining.
            Keep them somewhere safe.
          </p>
        )}
        {recovery.length > 0 && (
          <div className="recovery-panel" role="status">
            <h3>Save your recovery codes now</h3>
            <p>
              Each code works once. These codes are shown only here; leaving
              this page hides them.
            </p>
            <ul>
              {recovery.map((value) => (
                <li key={value}>
                  <code>{value}</code>
                </li>
              ))}
            </ul>
            <button className="secondary" onClick={() => setRecovery([])}>
              I saved my codes
            </button>
          </div>
        )}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            status.data.enabled
              ? disable.mutate()
              : setup
                ? confirm.mutate()
                : begin.mutate();
          }}
        >
          {!setup && (
            <label>
              Current password
              <input
                type="password"
                autoComplete="current-password"
                required
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                maxLength={256}
              />
            </label>
          )}
          {setup && (
            <div className="setup-key">
              <p>
                In your authenticator app, add a time-based account named{" "}
                <strong>Tessuvra</strong> using this setup key:
              </p>
              <code data-testid="mfa-secret">{setup.secret}</code>
              <p className="muted">
                Enter the six-digit code to finish setup. This key expires in 10
                minutes.
              </p>
            </div>
          )}
          {(setup || status.data.enabled) && (
            <label>
              Verification code
              <input
                autoComplete="one-time-code"
                value={code}
                onChange={(e) => setCode(e.target.value)}
                required
                maxLength={64}
              />
            </label>
          )}
          {[begin.error, confirm.error, disable.error, logout.error]
            .filter(Boolean)
            .map((error, i) => (
              <ErrorNotice key={i} error={error} />
            ))}
          <button
            className="primary"
            disabled={begin.isPending || confirm.isPending || disable.isPending}
          >
            {status.data.enabled
              ? "Disable MFA"
              : setup
                ? "Confirm MFA"
                : "Set up authenticator"}
          </button>
          {status.data.enabled && (
            <p className="muted small">
              Disabling needs your password and an unused app or recovery code.
              Administrators must re-enroll before using protected
              administration when MFA is required.
            </p>
          )}
        </form>
      </section>
    </main>
  );
}
