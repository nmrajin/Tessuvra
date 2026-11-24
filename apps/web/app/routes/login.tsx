import { useState, type FormEvent } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ArrowRight, Layers3, ShieldCheck } from "lucide-react";
import { Link, Navigate, useNavigate } from "react-router";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { ErrorNotice, useSession } from "../components";
import { request, type FoundationSchemas as S } from "../lib/api";

z.config({ jitless: true });

const schema = z.object({
  email: z.email(),
  password: z.string().min(1).max(256),
});
type LoginValues = z.infer<typeof schema>;

export default function Login() {
  const session = useSession(); // Establishes the CSRF cookie before login.
  const [mfa, setMfa] = useState(false);
  const [code, setCode] = useState("");
  const client = useQueryClient();
  const navigate = useNavigate();
  const form = useForm<LoginValues>({ resolver: zodResolver(schema) });
  const login = useMutation({
    mutationFn: (values: LoginValues) =>
      request<S["LoginRead"]>("auth/login/", {
        method: "POST",
        body: JSON.stringify(values),
      }),
    onSuccess: async (result) => {
      if (result.mfa_required) {
        setMfa(true);
        form.reset();
        return;
      }
      client.clear();
      await client.invalidateQueries();
      navigate("/", { replace: true });
    },
  });
  const verify = useMutation({
    mutationFn: () =>
      request("auth/mfa/verify/", {
        method: "POST",
        body: JSON.stringify({ code }),
      }),
    onSuccess: () => {
      setCode("");
      client.clear();
      navigate("/", { replace: true });
    },
  });
  function verifySubmit(event: FormEvent) {
    event.preventDefault();
    verify.mutate();
  }
  if (session.data?.authenticated) return <Navigate to="/" replace />;
  return (
    <main id="main-content" tabIndex={-1} className="login-layout">
      <section className="login-story">
        <div className="wordmark">
          <Layers3 size={26} /> TESSUVRA<span>ERP</span>
        </div>
        <div>
          <span className="eyebrow">A SHARED FOUNDATION</span>
          <h1>
            One workspace.
            <br />
            Built around
            <br />
            <em>your company.</em>
          </h1>
          <p>
            Bring your teams, work and company settings together in a focused
            workspace.
          </p>
        </div>
        <div className="story-footer">
          <ShieldCheck size={18} /> Company-scoped access · Published
          configuration
        </div>
      </section>
      <section className="login-form-wrap">
        {mfa ? (
          <form className="login-form" onSubmit={verifySubmit}>
            <span className="eyebrow">ACCOUNT VERIFICATION</span>
            <h2>Enter your verification code</h2>
            <p className="muted">
              Use your authenticator app or a saved recovery code.
            </p>
            <label>
              Verification code
              <input
                autoComplete="one-time-code"
                value={code}
                onChange={(e) => setCode(e.target.value)}
                maxLength={64}
                required
                autoFocus
              />
            </label>
            {verify.error && <ErrorNotice error={verify.error} />}
            <button className="primary" disabled={verify.isPending}>
              Verify and sign in
            </button>
            <button
              type="button"
              className="text-button"
              onClick={() => {
                setMfa(false);
                setCode("");
                verify.reset();
              }}
            >
              Start sign-in again
            </button>
          </form>
        ) : (
          <form
            onSubmit={form.handleSubmit((values) => login.mutate(values))}
            className="login-form"
          >
            <span className="eyebrow">WELCOME BACK</span>
            <h2>Sign in to your workspace</h2>
            <p className="muted">
              Use the account assigned by your company administrator.
            </p>
            <label>
              Email
              <input
                type="email"
                autoComplete="username"
                aria-invalid={Boolean(form.formState.errors.email)}
                aria-describedby={
                  form.formState.errors.email ? "login-email-error" : undefined
                }
                {...form.register("email")}
                required
              />
            </label>
            <label>
              Password
              <input
                type="password"
                maxLength={256}
                autoComplete="current-password"
                aria-invalid={Boolean(form.formState.errors.password)}
                aria-describedby={
                  form.formState.errors.password
                    ? "login-password-error"
                    : undefined
                }
                {...form.register("password")}
                required
              />
            </label>
            {form.formState.errors.email && (
              <p id="login-email-error" role="alert" className="error-notice">
                Enter a valid email address.
              </p>
            )}
            {form.formState.errors.password && (
              <p
                id="login-password-error"
                role="alert"
                className="error-notice"
              >
                Enter a password of up to 256 characters.
              </p>
            )}
            {(login.error || session.error) && (
              <ErrorNotice error={login.error || session.error} />
            )}
            <button
              className="primary wide"
              disabled={login.isPending || !session.data}
            >
              {login.isPending ? "Signing in…" : "Continue"}
              <ArrowRight size={18} />
            </button>
            {session.data?.email_enabled && (
              <Link className="password-reset-link" to="/forgot-password">
                Forgot your password?
              </Link>
            )}
            <p className="login-note">
              Tessuvra preview · Sign in to your company workspace.
            </p>
          </form>
        )}
      </section>
    </main>
  );
}
