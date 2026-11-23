import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, Navigate, useNavigate } from "react-router";
import { ShieldCheck } from "lucide-react";
import { ErrorNotice, Loading, useSession } from "../components";
import { request, type FoundationSchemas as S } from "../lib/api";

export default function SecurityPage() {
  const session = useSession();
  const client = useQueryClient();
  const navigate = useNavigate();
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [setup, setSetup] = useState<S["AuthenticatorSetup"] | null>(null);
  const [recovery, setRecovery] = useState<string[]>([]);
  const status = useQuery({
    queryKey: ["security"],
    queryFn: () => request<S["SecurityRead"]>("auth/security/"),
    enabled: !!session.data?.authenticated,
  });
  const begin = useMutation({
    mutationFn: async () => {
      const result = await request<S["AuthenticatorSetup"]>("auth/security/", {
        method: "POST",
        body: JSON.stringify({ password }),
      });
      setSetup(result);
      setPassword("");
    },
  });
  const confirm = useMutation({
    mutationFn: async () => {
      const result = await request<S["RecoveryCodesRead"]>(
        "auth/security/confirm/",
        {
          method: "POST",
          body: JSON.stringify({ code }),
        },
      );
      setRecovery(result.recovery_codes);
    },
    onSuccess: () => {
      setSetup(null);
      setCode("");
      client.invalidateQueries({ queryKey: ["security"] });
    },
  });
  const regenerate = useMutation({
    mutationFn: async () => {
      const result = await request<S["RecoveryCodesRead"]>(
        "auth/security/recovery-codes/",
        { method: "POST", body: JSON.stringify({ password, code }) },
      );
      setRecovery(result.recovery_codes);
    },
    onSuccess: () => {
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
  const busy =
    begin.isPending ||
    confirm.isPending ||
    disable.isPending ||
    regenerate.isPending;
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
            if (busy) return;
            if (status.data.enabled) {
              const button = (e.nativeEvent as SubmitEvent).submitter;
              if (button?.getAttribute("value") === "disable") disable.mutate();
              else regenerate.mutate();
            } else if (setup) confirm.mutate();
            else begin.mutate();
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
          {[
            begin.error,
            confirm.error,
            regenerate.error,
            disable.error,
            logout.error,
          ]
            .filter(Boolean)
            .map((error, i) => (
              <ErrorNotice key={i} error={error} />
            ))}
          <div className="form-actions">
            <button className="primary" disabled={busy}>
              {status.data.enabled
                ? "Replace recovery codes"
                : setup
                  ? "Confirm MFA"
                  : "Set up authenticator"}
            </button>
            {status.data.enabled && (
              <button
                type="submit"
                className="secondary"
                value="disable"
                disabled={busy}
              >
                Disable MFA
              </button>
            )}
          </div>
          {status.data.enabled && (
            <p className="muted small">
              Replacing recovery codes requires your password and a fresh
              authenticator code. This invalidates previous codes and signs out
              other sessions. Disabling MFA also accepts an unused recovery
              code.
            </p>
          )}
        </form>
      </section>
    </main>
  );
}
