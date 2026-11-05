import { useState } from "react";
import { Link } from "react-router";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ErrorNotice, useSession } from "../components";
import { request } from "../lib/api";

export default function InvitePage() {
  const session = useSession();
  const client = useQueryClient();
  const [capability] = useState(() =>
    typeof window === "undefined" ? "" : window.location.hash.slice(1),
  );
  const [tenant_id, token] = capability.split(":");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [mfa, setMfa] = useState(false);
  const accept = useMutation({
    mutationFn: () =>
      request("auth/invitations/accept/", {
        method: "POST",
        body: JSON.stringify({
          tenant_id,
          token,
          email,
          password: session.data?.authenticated ? "" : password,
        }),
      }),
    onSuccess: () => {
      setPassword("");
      history.replaceState(null, "", "/invite");
      client.invalidateQueries();
    },
  });
  const signIn = useMutation({
    mutationFn: () =>
      request<{ mfa_required: boolean }>(
        mfa ? "auth/mfa/verify/" : "auth/login/",
        {
          method: "POST",
          body: JSON.stringify(mfa ? { code } : { email, password }),
        },
      ),
    onSuccess: (result) => {
      setPassword("");
      setCode("");
      if (result.mfa_required) {
        setMfa(true);
        return;
      }
      setMfa(false);
      client.clear();
    },
  });
  return (
    <main id="main-content" tabIndex={-1} className="account-page">
      <Link to="/">← Tessuvra</Link>
      <span className="eyebrow">COMPANY INVITATION</span>
      <h1>Join your company</h1>
      <section className="panel settings-form">
        {accept.isSuccess ? (
          <>
            <h2>Invitation accepted</h2>
            <p>Your company access is ready.</p>
            <Link
              className="primary"
              to={session.data?.authenticated ? "/" : "/login"}
            >
              Continue to sign in
            </Link>
          </>
        ) : !token ? (
          <p>
            Open the complete invitation link provided by your administrator.
          </p>
        ) : (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              accept.mutate();
            }}
          >
            <p className="muted">
              Use the invited email. New users can create an account here;
              existing users must sign in before accepting.
            </p>
            {session.data?.authenticated && (
              <p>Signed in as {session.data.user?.email}.</p>
            )}
            <label>
              Invited email
              <input
                type="email"
                autoComplete="username"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                required
                maxLength={254}
              />
            </label>
            {!session.data?.authenticated && (
              <>
                <label>
                  Password
                  <input
                    type="password"
                    autoComplete="current-password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    required={!mfa}
                    minLength={8}
                    maxLength={256}
                  />
                </label>
                {mfa && (
                  <label>
                    Verification code
                    <input
                      autoComplete="one-time-code"
                      value={code}
                      onChange={(e) => setCode(e.target.value)}
                      maxLength={64}
                    />
                  </label>
                )}
                <button
                  type="button"
                  className="secondary"
                  disabled={signIn.isPending}
                  onClick={() => signIn.mutate()}
                >
                  {mfa ? "Verify existing account" : "Sign in existing account"}
                </button>
              </>
            )}
            <div className="form-actions">
              <button
                className="primary"
                disabled={!session.data || accept.isPending || mfa}
              >
                {session.data?.authenticated
                  ? "Accept invitation"
                  : "Create account and accept"}
              </button>
            </div>
            {(accept.error || signIn.error || session.error) && (
              <ErrorNotice
                error={accept.error || signIn.error || session.error}
              />
            )}
            <p className="muted small">
              Invitations expire after three days and can be used once.
            </p>
          </form>
        )}
      </section>
    </main>
  );
}
