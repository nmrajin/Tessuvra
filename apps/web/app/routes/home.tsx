import { Navigate } from "react-router";
import { ErrorNotice, Loading, useSession } from "../components";

export default function Home() {
  const session = useSession();
  if (session.isPending) return <Loading />;
  if (session.error) return <ErrorNotice error={session.error} />;
  if (!session.data.authenticated) return <Navigate to="/login" replace />;
  const company = session.data.companies[0];
  return company ? (
    <Navigate to={`/companies/${company.id}`} replace />
  ) : (
    <main className="error-screen">
      <h1>No company assigned</h1>
      <p>
        Your account is signed in but has no active company membership. Ask your
        administrator for access.
      </p>
    </main>
  );
}
