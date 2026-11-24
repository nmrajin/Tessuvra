import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ErrorNotice, Loading, useCompany, useSession } from "../components";
import {
  companyPath,
  request,
  type Page,
  type FoundationSchemas as S,
} from "../lib/api";

type Role = S["RoleRead"];
type Member = S["MemberRead"];
type Invitation = S["InvitationRead"];

function grant(value: string) {
  return {
    role: value === "admin" ? "admin" : "member",
    custom_role_id: ["admin", "member"].includes(value) ? null : value,
  };
}

export default function AccessPage() {
  const company = useCompany();
  if (!company.permissions.manage_access)
    return (
      <section className="panel">
        <h1>Company administrator access required</h1>
      </section>
    );
  return <AccessForm key={`${company.tenant.id}:${company.company.id}`} />;
}

function AccessForm() {
  const company = useCompany();
  const client = useQueryClient();
  const session = useSession();
  const path = (suffix: string) =>
    companyPath(company.tenant.id, company.company.id, suffix);
  const [roleId, setRoleId] = useState("");
  const [name, setName] = useState("");
  const [permissions, setPermissions] = useState<string[]>([]);
  const [email, setEmail] = useState("");
  const [inviteRole, setInviteRole] = useState("member");
  const [created, setCreated] = useState<S["InvitationCreated"] | null>(null);
  const [memberPage, setMemberPage] = useState(1);
  const [invitePage, setInvitePage] = useState(1);
  const key = ["access", company.tenant.id, company.company.id];
  const roles = useQuery({
    queryKey: [...key, "roles"],
    queryFn: () => request<S["RoleDirectory"]>(path("roles/")),
  });
  const members = useQuery({
    queryKey: [...key, "members", memberPage],
    queryFn: () => request<Page<Member>>(path(`members/?page=${memberPage}`)),
  });
  const invitations = useQuery({
    queryKey: [...key, "invitations", invitePage],
    queryFn: () =>
      request<Page<Invitation>>(path(`invitations/?page=${invitePage}`)),
  });
  const refresh = () => {
    client.invalidateQueries({ queryKey: key });
    client.invalidateQueries({ queryKey: ["bootstrap"] });
    client.invalidateQueries({ queryKey: ["session"] });
  };
  const saveRole = useMutation({
    mutationFn: () =>
      request(path(`roles/${roleId ? roleId + "/" : ""}`), {
        method: roleId ? "PUT" : "POST",
        body: JSON.stringify({ name, permissions }),
      }),
    onSuccess: () => {
      refresh();
      setName("");
      setPermissions([]);
      setRoleId("");
    },
  });
  const invite = useMutation({
    mutationFn: () =>
      request<S["InvitationCreated"]>(path("invitations/"), {
        method: "POST",
        body: JSON.stringify({ email, ...grant(inviteRole) }),
      }),
    onSuccess: (data) => {
      delivery.reset();
      setCreated(data);
      setEmail("");
      refresh();
    },
  });
  const delivery = useMutation({
    mutationFn: (invitation: S["InvitationCreated"]) =>
      request(path(`invitations/${invitation.id}/email/`), {
        method: "POST",
        body: JSON.stringify({ token: invitation.accept_path.split(":")[1] }),
      }),
  });
  const revoke = useMutation({
    mutationFn: (id: string) =>
      request(path(`invitations/${id}/`), { method: "DELETE" }),
    onSuccess: refresh,
  });
  const errors = [
    roles.error,
    members.error,
    invitations.error,
    saveRole.error,
    invite.error,
    revoke.error,
  ].filter(Boolean);
  if (roles.isPending || members.isPending || invitations.isPending)
    return <Loading />;
  const options = (
    <>
      <option value="member">Member · read work</option>
      <option value="admin">Administrator · full access</option>
      {roles.data?.roles.map((role) => (
        <option key={role.id} value={role.id}>
          {role.name}
        </option>
      ))}
    </>
  );
  return (
    <>
      <section className="page-heading">
        <div>
          <span className="eyebrow">COMPANY CONTROL</span>
          <h1>Team & access</h1>
          <p className="muted">
            Invite teammates and choose what they can do in{" "}
            {company.company.name}.
          </p>
        </div>
        <div className="form-actions">
          <button className="secondary" onClick={refresh}>
            Refresh access
          </button>
          <a
            className="secondary"
            href={`/admin/foundation/companyrole/?tenant=${company.tenant.id}`}
          >
            Manage roles in Django admin
          </a>
        </div>
      </section>
      {errors.map((error, i) => (
        <ErrorNotice key={i} error={error} />
      ))}
      <div className="settings-grid">
        <section className="panel settings-form">
          <h2>Invite a teammate</h2>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              invite.mutate();
            }}
          >
            <label>
              Teammate email
              <input
                type="email"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                maxLength={254}
              />
            </label>
            <label>
              Invitation role
              <select
                value={inviteRole}
                onChange={(e) => setInviteRole(e.target.value)}
              >
                {options}
              </select>
            </label>
            <button
              className="primary"
              disabled={invite.isPending || delivery.isPending}
            >
              Create invitation link
            </button>
          </form>
          {created && (
            <div className="invitation-link">
              <p role="status">
                Share this link privately with the invited teammate. It is shown
                once.
              </p>
              <label htmlFor="invitation-link">Invitation link</label>
              <textarea
                id="invitation-link"
                readOnly
                value={
                  new URL(created.accept_path, window.location.origin).href
                }
                rows={3}
              />
              <div className="form-actions">
                {session.data?.email_enabled && (
                  <button
                    type="button"
                    className="secondary"
                    disabled={
                      invite.isPending ||
                      delivery.isPending ||
                      delivery.isSuccess
                    }
                    onClick={() => delivery.mutate(created)}
                  >
                    {delivery.isPending
                      ? "Sending invitation…"
                      : "Email invitation"}
                  </button>
                )}
                <button
                  className="text-button"
                  onClick={() => {
                    setCreated(null);
                    delivery.reset();
                  }}
                >
                  Hide link
                </button>
              </div>
              {delivery.isSuccess && (
                <p role="status">Invitation sent to the teammate’s email.</p>
              )}
              {delivery.error && <ErrorNotice error={delivery.error} />}
            </div>
          )}
          <p className="muted small">
            Links expire after three days.{" "}
            {session.data?.email_enabled
              ? "Choose Email invitation after creating the link to send it."
              : "Share the link directly with your teammate."}
          </p>
        </section>
        <section className="panel settings-form">
          <h2>Company roles</h2>
          <label>
            Edit role
            <select
              value={roleId}
              onChange={(e) => {
                const role = roles.data?.roles.find(
                  (r) => r.id === e.target.value,
                );
                setRoleId(e.target.value);
                setName(role?.name ?? "");
                setPermissions(role?.permissions ?? []);
              }}
            >
              <option value="">Create a new role</option>
              {roles.data?.roles.map((role) => (
                <option key={role.id} value={role.id}>
                  {role.name}
                </option>
              ))}
            </select>
          </label>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              saveRole.mutate();
            }}
          >
            <label>
              Role name
              <input
                value={name}
                onChange={(e) => setName(e.target.value)}
                maxLength={80}
                required
              />
            </label>
            <fieldset>
              <legend>Allowed actions</legend>
              {Object.entries(roles.data?.permissions ?? {}).map(
                ([permission, label]) => (
                  <label key={permission} className="checkbox">
                    <input
                      type="checkbox"
                      checked={permissions.includes(permission)}
                      onChange={(e) =>
                        setPermissions(
                          e.target.checked
                            ? [...permissions, permission]
                            : permissions.filter((p) => p !== permission),
                        )
                      }
                    />
                    {label}
                  </label>
                ),
              )}
            </fieldset>
            <p className="muted small">
              Team administration stays with the built-in administrator role.
              Role changes apply immediately to every assigned member.
            </p>
            <button className="secondary" disabled={saveRole.isPending}>
              {roleId ? "Save role changes" : "Create role"}
            </button>
          </form>
        </section>
      </div>
      <section className="panel access-section">
        <h2>Company members</h2>
        {members.data?.results.map((member) => (
          <MemberRow
            key={`${member.id}:${member.role}:${member.custom_role_id}:${member.is_active}`}
            member={member}
            options={options}
            path={path}
            refresh={refresh}
          />
        ))}
        <div className="form-actions">
          <button
            className="secondary"
            disabled={memberPage === 1}
            onClick={() => setMemberPage(memberPage - 1)}
          >
            Previous members
          </button>
          <span>
            Page {memberPage} · {members.data?.count ?? 0} members
          </span>
          <button
            className="secondary"
            disabled={!members.data?.next}
            onClick={() => setMemberPage(memberPage + 1)}
          >
            Next members
          </button>
        </div>
      </section>
      <section className="panel access-section">
        <h2>Invitations</h2>
        {invitations.data?.results.map((invitation) => (
          <div className="access-row" key={invitation.id}>
            <div>
              <strong>{invitation.email}</strong>
              <small>
                {invitation.accepted_at
                  ? "Accepted"
                  : invitation.revoked_at
                    ? "Revoked"
                    : new Date(invitation.expires_at) < new Date()
                      ? "Expired"
                      : `Expires ${new Date(invitation.expires_at).toLocaleDateString()}`}
              </small>
            </div>
            {!invitation.accepted_at && !invitation.revoked_at && (
              <button
                className="secondary"
                disabled={revoke.isPending}
                onClick={() => revoke.mutate(invitation.id)}
              >
                Revoke invitation
              </button>
            )}
          </div>
        ))}
        <div className="form-actions">
          <button
            className="secondary"
            disabled={invitePage === 1}
            onClick={() => setInvitePage(invitePage - 1)}
          >
            Previous invitations
          </button>
          <span>
            Page {invitePage} · {invitations.data?.count ?? 0} invitations
          </span>
          <button
            className="secondary"
            disabled={!invitations.data?.next}
            onClick={() => setInvitePage(invitePage + 1)}
          >
            Next invitations
          </button>
        </div>
      </section>
    </>
  );
}

function MemberRow({
  member,
  options,
  path,
  refresh,
}: {
  member: Member;
  options: React.ReactNode;
  path: (suffix: string) => string;
  refresh: () => void;
}) {
  const [role, setRole] = useState(member.custom_role_id ?? member.role);
  const [active, setActive] = useState(member.is_active);
  const save = useMutation({
    mutationFn: () =>
      request(path(`members/${member.id}/`), {
        method: "PUT",
        body: JSON.stringify({ ...grant(role), is_active: active }),
      }),
    onSuccess: refresh,
  });
  return (
    <form
      className="access-row"
      onSubmit={(e) => {
        e.preventDefault();
        save.mutate();
      }}
    >
      <div>
        <strong>{member.email}</strong>
        <small>{member.is_active ? "Active" : "Access revoked"}</small>
      </div>
      <label>
        <span className="sr-only">Role for {member.email}</span>
        <select value={role} onChange={(e) => setRole(e.target.value)}>
          {options}
        </select>
      </label>
      <label className="checkbox">
        <input
          type="checkbox"
          checked={active}
          onChange={(e) => setActive(e.target.checked)}
        />
        Active
      </label>
      <button className="secondary" disabled={save.isPending}>
        Save member
      </button>
      {save.error && <ErrorNotice error={save.error} />}
    </form>
  );
}
