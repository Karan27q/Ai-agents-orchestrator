import React, { useEffect, useState } from 'react';
import { Shield, UserPlus, Users, CheckCircle, AlertCircle } from 'lucide-react';
import { parseUtcDate } from '../config.js';

const ASSIGNABLE_ROLES = [
  'Org Admin',
  'Research Manager',
  'Workflow Developer',
  'Viewer',
];

export function TeamView({ apiFetch, user }) {
  const [members, setMembers] = useState([]);
  const [loading, setLoading] = useState(true);
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [role, setRole] = useState('Workflow Developer');
  const [statusMsg, setStatusMsg] = useState('');
  const [errorMsg, setErrorMsg] = useState('');

  const isAdmin = ['Super Admin', 'Org Admin'].includes(user?.role);

  const loadMembers = async () => {
    setLoading(true);
    setErrorMsg('');
    try {
      const data = await apiFetch('/iam/users');
      setMembers(Array.isArray(data) ? data : []);
    } catch (err) {
      setErrorMsg(err.message || 'Failed to load organization members.');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (isAdmin) {
      loadMembers();
    } else {
      setLoading(false);
    }
  }, [isAdmin]);

  const handleAddMember = async (e) => {
    e.preventDefault();
    setStatusMsg('');
    setErrorMsg('');
    try {
      await apiFetch('/iam/users', {
        method: 'POST',
        body: JSON.stringify({ email, password, role }),
      });
      setEmail('');
      setPassword('');
      setRole('Workflow Developer');
      setStatusMsg('Team member added to organization.');
      loadMembers();
    } catch (err) {
      setErrorMsg(err.message || 'Could not add team member.');
    }
  };

  const handleRoleChange = async (memberId, newRole) => {
    setStatusMsg('');
    setErrorMsg('');
    try {
      await apiFetch(`/iam/users/${memberId}/role`, {
        method: 'POST',
        body: JSON.stringify({ user_id: memberId, role: newRole }),
      });
      setStatusMsg('Role updated.');
      loadMembers();
    } catch (err) {
      setErrorMsg(err.message || 'Could not update role.');
    }
  };

  if (!isAdmin) {
    return (
      <div className="max-w-3xl mx-auto glass p-8 rounded-2xl text-center space-y-2">
        <Shield className="w-10 h-10 text-zinc-500 mx-auto" />
        <h2 className="text-lg font-bold text-white">Team Management Restricted</h2>
        <p className="text-xs text-zinc-400">Only Org Admins or Super Admins can manage organization members and roles.</p>
      </div>
    );
  }

  return (
    <div className="space-y-6 max-w-6xl mx-auto">
      <div>
        <h1 className="text-3xl font-extrabold text-white tracking-tight">Team & IAM</h1>
        <p className="text-zinc-400 mt-2 text-sm">Onboard users into your organization and manage role-based access control.</p>
      </div>

      {statusMsg && (
        <div className="flex items-center gap-2 p-3 rounded-xl bg-emerald-500/10 border border-emerald-500/25 text-emerald-300 text-xs">
          <CheckCircle className="w-4 h-4 shrink-0" />
          <span>{statusMsg}</span>
        </div>
      )}
      {errorMsg && (
        <div className="flex items-center gap-2 p-3 rounded-xl bg-red-500/10 border border-red-500/25 text-red-300 text-xs">
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span>{errorMsg}</span>
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="glass p-6 rounded-2xl space-y-4">
          <h3 className="text-sm font-bold text-white flex items-center gap-2">
            <UserPlus className="w-4 h-4 text-indigo-400" />
            <span>Add Organization Member</span>
          </h3>
          <form onSubmit={handleAddMember} className="space-y-3">
            <div>
              <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Email</label>
              <input
                type="email"
                required
                value={email}
                onChange={e => setEmail(e.target.value)}
                placeholder="teammate@company.com"
                className="w-full bg-zinc-950/50 border border-zinc-800 rounded-xl px-3 py-2 text-xs text-white focus:border-indigo-500 focus:outline-none"
              />
            </div>
            <div>
              <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Temporary Password</label>
              <input
                type="password"
                required
                minLength={8}
                value={password}
                onChange={e => setPassword(e.target.value)}
                placeholder="Minimum 8 characters"
                className="w-full bg-zinc-950/50 border border-zinc-800 rounded-xl px-3 py-2 text-xs text-white focus:border-indigo-500 focus:outline-none"
              />
            </div>
            <div>
              <label className="block text-[10px] text-zinc-500 font-semibold uppercase mb-1">Role</label>
              <select
                value={role}
                onChange={e => setRole(e.target.value)}
                className="w-full bg-zinc-950/50 border border-zinc-800 rounded-xl px-3 py-2 text-xs text-white focus:border-indigo-500 focus:outline-none"
              >
                {ASSIGNABLE_ROLES.map(r => (
                  <option key={r} value={r}>{r}</option>
                ))}
              </select>
            </div>
            <button
              type="submit"
              className="w-full py-2.5 px-4 bg-indigo-600 hover:bg-indigo-500 text-white font-bold rounded-xl text-xs transition-colors"
            >
              Add Member
            </button>
          </form>
        </div>

        <div className="lg:col-span-2 glass p-6 rounded-2xl">
          <h3 className="text-sm font-bold text-white mb-4 flex items-center gap-2">
            <Users className="w-4 h-4 text-indigo-400" />
            <span>Organization Members ({members.length})</span>
          </h3>
          {loading ? (
            <p className="text-xs text-zinc-500 py-8 text-center">Loading members...</p>
          ) : members.length === 0 ? (
            <p className="text-xs text-zinc-500 py-8 text-center">No members found.</p>
          ) : (
            <div className="space-y-2">
              {members.map(member => (
                <div
                  key={member.id}
                  className="flex flex-wrap items-center justify-between gap-3 p-3 rounded-xl bg-zinc-950/40 border border-zinc-800/80"
                >
                  <div>
                    <p className="text-xs font-semibold text-white">{member.email}</p>
                    <p className="text-[10px] text-zinc-500 mt-0.5">
                      Joined {parseUtcDate(member.created_at).toLocaleDateString()} · {member.email_verified ? 'Verified' : 'Unverified'}
                    </p>
                  </div>
                  <div className="flex items-center gap-2">
                    <select
                      value={member.role}
                      disabled={member.id === user?.id || member.role === 'Super Admin'}
                      onChange={e => handleRoleChange(member.id, e.target.value)}
                      className="bg-zinc-900 border border-zinc-800 rounded-lg px-2.5 py-1 text-xs text-zinc-200 disabled:opacity-60"
                    >
                      {member.role === 'Super Admin' && <option value="Super Admin">Super Admin</option>}
                      {ASSIGNABLE_ROLES.map(r => (
                        <option key={r} value={r}>{r}</option>
                      ))}
                    </select>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
