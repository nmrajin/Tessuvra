import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ArrowRight, Layers3, ShieldCheck } from "lucide-react";
import { Navigate, useNavigate } from "react-router";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { ErrorNotice, useSession } from "../components";
import { request } from "../lib/api";

const schema = z.object({
  email: z.email(),
  password: z.string().min(1).max(256),
});
type LoginValues = z.infer<typeof schema>;

export default function Login() {
  const session = useSession(); // Establishes the CSRF cookie before login.
  const client = useQueryClient();
  const navigate = useNavigate();
  const form = useForm<LoginValues>({ resolver: zodResolver(schema) });
  const login = useMutation({
    mutationFn: (values: LoginValues) =>
      request("auth/login/", { method: "POST", body: JSON.stringify(values) }),
    onSuccess: async () => {
      client.clear();
      await client.invalidateQueries();
      navigate("/", { replace: true });
    },
  });
  if (session.data?.authenticated) return <Navigate to="/" replace />;
  return (
    <main className="login-layout">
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
              {...form.register("email")}
              required
            />
          </label>
          <label>
            Password
            <input
              type="password"
              autoComplete="current-password"
              {...form.register("password")}
              required
            />
          </label>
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
          <p className="login-note">
            Foundation preview · Financial and purchasing workflows are under
            development.
          </p>
        </form>
      </section>
    </main>
  );
}
