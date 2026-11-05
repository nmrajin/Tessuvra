import { useState, type FormEvent } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { ErrorNotice, Loading, useCompany } from "../components";
import { companyPath, request } from "../lib/api";
import type { PolicyEnvelope, PurchaseSchemas } from "../lib/purchasing";

export default function PolicyPage() {
  const company = useCompany();
  const policy = useQuery({
    queryKey: ["requisition-policy", company.tenant.id, company.company.id],
    queryFn: ({ signal }) =>
      request<PolicyEnvelope>(
        companyPath(
          company.tenant.id,
          company.company.id,
          "requisition-policy/",
        ),
        { signal },
      ),
    enabled: company.permissions.configure_requisitions,
  });
  if (!company.permissions.configure_requisitions)
    return (
      <section className="panel">
        <h1>Approval configuration access required</h1>
      </section>
    );
  if (policy.error) return <ErrorNotice error={policy.error} />;
  if (!policy.data) return <Loading />;
  return (
    <>
      <PolicyForm key={policy.data.policy?.version ?? 0} data={policy.data} />
      <p role="status" className="muted">
        Saved policy version: {policy.data.policy?.version ?? "Not configured"}
      </p>
    </>
  );
}
function PolicyForm({ data }: { data: PolicyEnvelope }) {
  const company = useCompany(),
    client = useQueryClient();
  const [ids, setIds] = useState<string[]>(
      Array.isArray(data.policy?.approver_ids)
        ? (data.policy.approver_ids as string[]).filter((id) =>
            data.eligible_approvers.some((user) => user.id === id),
          )
        : [],
    ),
    [required, setRequired] = useState(data.policy?.required_approvals ?? 1);
  const selected = ids.filter((id) =>
    data.eligible_approvers.some((user) => user.id === id),
  );
  const unavailable = (data.policy?.approver_ids ?? []).filter(
    (id) => !data.eligible_approvers.some((user) => user.id === id),
  );
  const save = useMutation({
    mutationFn: () => {
      const body: PurchaseSchemas["PolicyInputRequest"] = {
        version: data.policy?.version ?? 0,
        approver_ids: selected,
        required_approvals: required,
      };
      return request(
        companyPath(
          company.tenant.id,
          company.company.id,
          "requisition-policy/",
        ),
        { method: "PUT", body: JSON.stringify(body) },
      );
    },
    onSuccess: () =>
      client.invalidateQueries({ queryKey: ["requisition-policy"] }),
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    save.mutate();
  }
  return (
    <>
      <section className="page-heading">
        <div>
          <span className="eyebrow">PURCHASING CONTROL</span>
          <h1>Approval policy</h1>
          <p className="muted">
            Choose the people who can independently approve new requisitions.
          </p>
        </div>
      </section>
      <form className="panel settings-form" onSubmit={submit}>
        <p>
          Requesters and submitters cannot approve their own documents. New
          submissions save the policy version; later policy edits apply to
          future submissions.
        </p>
        {unavailable.length > 0 && (
          <p role="status">
            {unavailable.length} saved approver(s) are no longer eligible.
            Review the active people below; saving will remove unavailable
            people from the policy for future submissions.
          </p>
        )}
        <fieldset>
          <legend>Eligible company approvers</legend>
          {data.eligible_approvers.map((user) => (
            <label key={user.id} className="checkbox">
              <input
                type="checkbox"
                checked={ids.includes(user.id)}
                onChange={(e) =>
                  setIds(
                    e.target.checked
                      ? [...ids, user.id]
                      : ids.filter((id) => id !== user.id),
                  )
                }
              />
              {user.email}
            </label>
          ))}
          {!data.eligible_approvers.length && (
            <p>Grant approval permission to an active team member first.</p>
          )}
        </fieldset>
        <label>
          Required independent approvals
          <input
            type="number"
            required
            min={1}
            max={10}
            value={required}
            onChange={(e) => setRequired(Number(e.target.value))}
          />
        </label>
        {save.error && <ErrorNotice error={save.error} />}
        <div className="form-actions">
          <button
            className="primary"
            disabled={save.isPending || selected.length < required}
          >
            Save approval policy
          </button>
        </div>
      </form>
    </>
  );
}
