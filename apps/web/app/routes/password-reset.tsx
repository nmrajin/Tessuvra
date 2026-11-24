import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useLocation } from "react-router";
import { ErrorNotice, useSession } from "../components";
import { request, sessionKey, type FoundationSchemas as S } from "../lib/api";

export default function PasswordResetPage() {
  const session = useSession();
  const location = useLocation();
  const confirming = location.pathname.endsWith("/reset-password");
  return (
    <main id="main-content" tabIndex={-1} className="account-page">
      <Link className="password-reset-link" to="/login">
        Back to sign in
      </Link>
      <h1>{confirming ? "Choose a new password" : "Reset your password"}</h1>
      <section className="panel settings-form">
        {session.error && <ErrorNotice error={session.error} />}
        {session.isPending && <p role="status">Loading…</p>}
        {session.data &&
          (session.data.email_enabled ? (
            confirming ? (
              <ConfirmReset key={location.key} fragment={location.hash} />
            ) : (
              <RequestReset />
            )
          ) : (
            <p>
              Email recovery is unavailable for this installation. Contact your
              Tessuvra operator for assistance.
            </p>
          ))}
      </section>
    </main>
  );
}

function RequestReset() {
  const [email, setEmail] = useState("");
  const reset = useMutation({
    mutationFn: (payload: S["ResetRequestInputRequest"]) =>
      request("auth/password-reset/request/", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    onSuccess: () => setEmail(""),
  });
  if (reset.isSuccess) {
    return (
      <p role="status">
        If an eligible account uses that email, password reset instructions will
        arrive shortly.
      </p>
    );
  }
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        reset.mutate({ email });
      }}
    >
      <label>
        Account email
        <input
          type="email"
          autoComplete="email"
          value={email}
          maxLength={254}
          required
          onChange={(event) => setEmail(event.target.value)}
        />
      </label>
      {reset.error && <ErrorNotice error={reset.error} />}
      <button className="primary" disabled={reset.isPending}>
        {reset.isPending ? "Requesting link…" : "Send password reset link"}
      </button>
    </form>
  );
}

function ConfirmReset({ fragment }: { fragment: string }) {
  const client = useQueryClient();
  const [capability] = useState(() =>
    /^#([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}):([0-9a-z]{1,13}-[0-9a-f]{32})$/.exec(
      fragment,
    ),
  );
  const [password, setPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [mismatch, setMismatch] = useState(false);
  useEffect(() => {
    if (fragment && window.location.hash === fragment) {
      window.history.replaceState(
        window.history.state,
        "",
        window.location.pathname,
      );
    }
  }, [fragment]);
  const reset = useMutation({
    mutationFn: () => {
      const payload: S["ResetConfirmInputRequest"] = {
        user_id: capability![1],
        token: capability![2],
        new_password: password,
      };
      return request("auth/password-reset/confirm/", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },
    onSuccess: () => {
      setPassword("");
      setConfirmation("");
      void client.invalidateQueries({ queryKey: sessionKey });
    },
  });
  if (reset.isSuccess) {
    return (
      <>
        <p role="status">Password updated. Sign in with your new password.</p>
        <Link className="primary" to="/login">
          Sign in
        </Link>
      </>
    );
  }
  if (!capability) {
    return (
      <p>
        Open the complete link from your email or{" "}
        <Link to="/forgot-password">request a new link</Link>.
      </p>
    );
  }
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        setMismatch(password !== confirmation);
        if (password === confirmation) reset.mutate();
      }}
    >
      <label>
        New password
        <input
          type="password"
          autoComplete="new-password"
          minLength={8}
          maxLength={256}
          required
          value={password}
          onChange={(event) => {
            setPassword(event.target.value);
            setMismatch(false);
          }}
        />
      </label>
      <label>
        Confirm new password
        <input
          type="password"
          autoComplete="new-password"
          minLength={8}
          maxLength={256}
          required
          value={confirmation}
          aria-invalid={mismatch}
          aria-describedby={mismatch ? "reset-mismatch" : undefined}
          onChange={(event) => {
            setConfirmation(event.target.value);
            setMismatch(false);
          }}
        />
      </label>
      {mismatch && (
        <p id="reset-mismatch" role="alert" className="error-notice">
          The passwords must match.
        </p>
      )}
      {reset.error && <ErrorNotice error={reset.error} />}
      <div className="form-actions">
        <button className="primary" disabled={reset.isPending}>
          {reset.isPending ? "Updating password…" : "Update password"}
        </button>
        <Link className="password-reset-link" to="/forgot-password">
          Request a new link
        </Link>
      </div>
    </form>
  );
}
