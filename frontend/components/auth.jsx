import React, { useState } from 'react';
import { API_URL } from '../config.js';
import { ShieldCheck, Mail, Lock, Building, ArrowRight, UserPlus, LogIn } from 'lucide-react';

export function AuthView({ onAuthSuccess, setToken }) {
  const [mode, setMode] = useState('login'); // 'login' | 'register' | 'forgot' | 'reset'
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [orgName, setOrgName] = useState('');
  const [resetToken, setResetToken] = useState('');
  const [infoMessage, setInfoMessage] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  const isLogin = mode === 'login';
  const isRegister = mode === 'register';

  const switchMode = (nextMode) => {
    setMode(nextMode);
    setError('');
    setInfoMessage('');
  };

  const applyTokens = (data) => {
    if (onAuthSuccess) {
      onAuthSuccess(data.access_token, data.refresh_token);
    } else if (setToken) {
      setToken(data.access_token);
    }
  };

  const parseResponse = async (res, fallbackMessage) => {
    const contentType = res.headers.get('content-type') || '';
    if (contentType.includes('application/json')) {
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || data.message || fallbackMessage);
      return data;
    }
    const text = (await res.text().catch(() => '')).trim();
    if (!res.ok) throw new Error(text || fallbackMessage);
    return {};
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError('');
    setInfoMessage('');
    setLoading(true);

    try {
      if (mode === 'login') {
        const res = await fetch(`${API_URL}/auth/login`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ email, password })
        });
        const data = await parseResponse(res, 'Login failed');
        applyTokens(data);
      } else if (mode === 'register') {
        const res = await fetch(`${API_URL}/auth/register`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            email,
            password,
            organization_name: orgName
          })
        });
        await parseResponse(res, 'Registration failed');
        const loginRes = await fetch(`${API_URL}/auth/login`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ email, password })
        });
        const loginData = await parseResponse(loginRes, 'Auto-login failed');
        applyTokens(loginData);
      } else if (mode === 'forgot') {
        const res = await fetch(`${API_URL}/auth/forgot-password`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ email })
        });
        const data = await parseResponse(res, 'Request failed');
        setInfoMessage(data.message || 'If the account exists, a reset link has been sent.');
        setMode('reset');
      } else if (mode === 'reset') {
        const res = await fetch(`${API_URL}/auth/reset-password`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ token: resetToken, new_password: password })
        });
        const data = await parseResponse(res, 'Password reset failed');
        setInfoMessage(data.message || 'Password updated. You can now sign in.');
        setPassword('');
        setResetToken('');
        setMode('login');
      }
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="flex items-center justify-center min-h-screen px-4">
      {/* Background decorations */}
      <div className="absolute w-96 h-96 bg-indigo-600/10 rounded-full blur-3xl -top-12 -left-12"></div>
      <div className="absolute w-96 h-96 bg-purple-600/10 rounded-full blur-3xl -bottom-12 -right-12"></div>

      <div className="w-full max-w-md glass rounded-2xl p-8 glow-indigo relative z-10 animate-float">
        <div className="text-center mb-8">
          <div className="inline-flex p-3 rounded-xl bg-indigo-500/10 text-indigo-400 mb-4">
            <ShieldCheck className="w-8 h-8" />
          </div>
          <h2 className="text-3xl font-extrabold text-white tracking-tight">
            {isLogin ? 'Welcome Back' : isRegister ? 'Create Account' : mode === 'forgot' ? 'Reset Password' : 'Enter Reset Token'}
          </h2>
          <p className="text-zinc-400 mt-2 text-sm">
            {isLogin ? 'Sign in to orchestrate your AI agents' : isRegister ? 'Set up your lightweight AI automation workspace' : 'Recover access to your workspace account'}
          </p>
        </div>

        {error && (
          <div className="mb-6 p-4 bg-red-950/40 border border-red-500/20 text-red-300 rounded-lg text-sm">
            {error}
          </div>
        )}

        {infoMessage && (
          <div className="mb-6 p-4 bg-emerald-950/40 border border-emerald-500/20 text-emerald-300 rounded-lg text-sm">
            {infoMessage}
          </div>
        )}

        <form onSubmit={handleSubmit} className="space-y-5">
          {mode !== 'reset' && (
            <div>
              <label className="block text-xs font-semibold uppercase tracking-wider text-zinc-400 mb-2">Email Address</label>
              <div className="relative">
                <span className="absolute inset-y-0 left-0 pl-3 flex items-center text-zinc-400">
                  <Mail className="w-4 h-4" />
                </span>
                <input
                  type="email"
                  required
                  value={email}
                  onChange={e => setEmail(e.target.value)}
                  className="w-full pl-10 pr-4 py-2.5 bg-zinc-950/40 border border-zinc-800 rounded-xl focus:border-indigo-500 focus:outline-none text-white text-sm"
                  placeholder="you@example.com"
                />
              </div>
            </div>
          )}

          {mode === 'reset' && (
            <div>
              <label className="block text-xs font-semibold uppercase tracking-wider text-zinc-400 mb-2">Reset Token</label>
              <input
                type="text"
                required
                value={resetToken}
                onChange={e => setResetToken(e.target.value)}
                className="w-full px-4 py-2.5 bg-zinc-950/40 border border-zinc-800 rounded-xl focus:border-indigo-500 focus:outline-none text-white text-sm font-mono"
                placeholder="Paste reset token"
              />
            </div>
          )}

          {mode !== 'forgot' && (
            <div>
              <div className="flex items-center justify-between mb-2">
                <label className="block text-xs font-semibold uppercase tracking-wider text-zinc-400">
                  {mode === 'reset' ? 'New Password' : 'Password'}
                </label>
                {isLogin && (
                  <button
                    type="button"
                    onClick={() => switchMode('forgot')}
                    className="text-[11px] text-indigo-400 hover:text-indigo-300"
                  >
                    Forgot password?
                  </button>
                )}
              </div>
              <div className="relative">
                <span className="absolute inset-y-0 left-0 pl-3 flex items-center text-zinc-400">
                  <Lock className="w-4 h-4" />
                </span>
                <input
                  type="password"
                  required
                  minLength={isRegister || mode === 'reset' ? 8 : undefined}
                  value={password}
                  onChange={e => setPassword(e.target.value)}
                  className="w-full pl-10 pr-4 py-2.5 bg-zinc-950/40 border border-zinc-800 rounded-xl focus:border-indigo-500 focus:outline-none text-white text-sm"
                  placeholder="••••••••"
                />
              </div>
            </div>
          )}

          {isRegister && (
            <>
              <div>
                <label className="block text-xs font-semibold uppercase tracking-wider text-zinc-400 mb-2">Organization Name</label>
                <div className="relative">
                  <span className="absolute inset-y-0 left-0 pl-3 flex items-center text-zinc-400">
                    <Building className="w-4 h-4" />
                  </span>
                  <input
                    type="text"
                    required
                    value={orgName}
                    onChange={e => setOrgName(e.target.value)}
                    className="w-full pl-10 pr-4 py-2.5 bg-zinc-950/40 border border-zinc-800 rounded-xl focus:border-indigo-500 focus:outline-none text-white text-sm"
                    placeholder="Acme Corp"
                  />
                </div>
                <p className="text-[11px] text-zinc-500 mt-2">
                  You will be the Organization Admin of this workspace.
                </p>
              </div>
            </>
          )}

          <button
            type="submit"
            disabled={loading}
            className="w-full flex items-center justify-center gap-2 py-3 px-4 bg-indigo-600 hover:bg-indigo-500 text-white font-semibold rounded-xl text-sm transition-colors duration-200 shadow-lg shadow-indigo-600/20 disabled:opacity-50"
          >
            {loading ? (
              <span className="border-2 border-white/20 border-t-white rounded-full w-4 h-4 animate-spin"></span>
            ) : isLogin ? (
              <>
                <span>Sign In</span>
                <LogIn className="w-4 h-4" />
              </>
            ) : isRegister ? (
              <>
                <span>Create Account</span>
                <UserPlus className="w-4 h-4" />
              </>
            ) : mode === 'forgot' ? (
              <span>Send Reset Link</span>
            ) : (
              <span>Update Password</span>
            )}
          </button>
        </form>

        <div className="mt-8 pt-6 border-t border-zinc-800/80 text-center text-sm">
          <button
            type="button"
            onClick={() => switchMode(isLogin ? 'register' : 'login')}
            className="text-indigo-400 hover:text-indigo-300 font-medium inline-flex items-center gap-1 transition-colors"
          >
            {isLogin ? "Don't have an account? Sign up" : 'Already have an account? Sign in'}
            <ArrowRight className="w-3 h-3" />
          </button>
        </div>
      </div>
    </div>
  );
}
