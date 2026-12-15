import React, { useState, useEffect } from 'react';
import ReactDOM from 'react-dom/client';
import './index.css';
import { API_URL } from './config.js';
import { AuthView } from './components/auth.jsx';
import { Sidebar, TopNav } from './components/dashboard.jsx';
import { HomeView } from './components/home.jsx';
import { WorkflowsView } from './components/workflows.jsx';
import { ResearchView } from './components/research.jsx';
import { FilesView } from './components/files.jsx';
import { SearchView } from './components/search.jsx';
import { TeamView } from './components/team.jsx';

// Remove the old Babel-in-a-service-worker registration left behind by
// earlier versions, so returning visitors do not keep transpiling JSX.
if ('serviceWorker' in navigator) {
  navigator.serviceWorker
    .getRegistrations()
    .then(registrations => registrations.forEach(registration => registration.unregister()))
    .catch(() => {});
}

const VALID_VIEWS = new Set(['dashboard', 'workflows', 'research', 'files', 'search', 'team']);

function readViewFromHash() {
  const raw = (window.location.hash || '').replace(/^#\/?/, '').split('?')[0].trim().toLowerCase();
  return VALID_VIEWS.has(raw) ? raw : 'dashboard';
}

let refreshInFlight = null;

function App() {
  const [token, setToken] = useState(localStorage.getItem('token') || '');
  const [user, setUser] = useState(null);
  const [currentView, setCurrentViewState] = useState(readViewFromHash);
  const [notifications, setNotifications] = useState([]);
  const [syncStatus, setSyncStatus] = useState('offline');
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedRunId, setSelectedRunId] = useState(null);
  const [loading, setLoading] = useState(!!token);
  const isAuthenticated = Boolean(token);

  const setCurrentView = (view) => {
    const next = VALID_VIEWS.has(view) ? view : 'dashboard';
    setCurrentViewState(next);
    const targetHash = `#/${next}`;
    if (window.location.hash !== targetHash) {
      window.location.hash = targetHash;
    }
  };

  useEffect(() => {
    const onHashChange = () => {
      setCurrentViewState(readViewFromHash());
    };
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  const handleAuthSuccess = (accessToken, refreshToken) => {
    localStorage.setItem('token', accessToken);
    if (refreshToken) {
      localStorage.setItem('refresh_token', refreshToken);
    }
    setToken(accessToken);
  };

  const handleLogout = () => {
    const refreshToken = localStorage.getItem('refresh_token');
    localStorage.removeItem('token');
    localStorage.removeItem('refresh_token');
    setToken('');
    setUser(null);
    if (refreshToken) {
      fetch(`${API_URL}/auth/logout`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: refreshToken }),
      }).catch(() => {});
    }
  };

  const refreshAccessToken = async () => {
    const refreshToken = localStorage.getItem('refresh_token');
    if (!refreshToken) return null;

    if (!refreshInFlight) {
      refreshInFlight = fetch(`${API_URL}/auth/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: refreshToken }),
      })
        .then(async (res) => {
          if (!res.ok) return null;
          const data = await res.json();
          if (data.access_token) {
            localStorage.setItem('token', data.access_token);
            if (data.refresh_token) {
              localStorage.setItem('refresh_token', data.refresh_token);
            }
            setToken(data.access_token);
            return data.access_token;
          }
          return null;
        })
        .catch(() => null)
        .finally(() => {
          refreshInFlight = null;
        });
    }
    return refreshInFlight;
  };

  // Configure global authorization headers with automatic refresh-token rotation
  const apiFetch = async (endpoint, options = {}, _retried = false) => {
    const isFormData = typeof FormData !== 'undefined' && options.body instanceof FormData;
    const headers = {
      ...(isFormData ? {} : { 'Content-Type': 'application/json' }),
      ...options.headers,
    };
    const activeToken = localStorage.getItem('token') || token;
    if (activeToken) {
      headers['Authorization'] = `Bearer ${activeToken}`;
    }
    const response = await fetch(`${API_URL}${endpoint}`, {
      ...options,
      headers,
    });
    if (response.status === 401) {
      if (!_retried && endpoint !== '/auth/refresh') {
        const refreshed = await refreshAccessToken();
        if (refreshed) {
          return apiFetch(endpoint, options, true);
        }
      }
      handleLogout();
      throw new Error('Unauthorized');
    }
    if (!response.ok) {
      const contentType = response.headers.get('content-type') || '';
      if (contentType.includes('application/json')) {
        const errData = await response.json().catch(() => ({}));
        throw new Error(errData.detail || errData.message || 'API request failed');
      }

      const errorText = await response.text().catch(() => '');
      const trimmed = errorText.trim();
      throw new Error(trimmed || 'API request failed');
    }
    return response.json();
  };

  useEffect(() => {
    if (isAuthenticated) {
      setLoading((prev) => (user ? prev : true));
      // Fetch user profile
      apiFetch('/auth/me')
        .then(userData => {
          setUser(userData);
          setLoading(false);
          fetchNotifications();
        })
        .catch(err => {
          console.error('Failed to fetch profile:', err);
          handleLogout();
          setLoading(false);
        });
    } else {
      localStorage.removeItem('token');
      setUser(null);
      setLoading(false);
    }
  }, [isAuthenticated]);

  const fetchNotifications = async () => {
    try {
      const data = await apiFetch('/notifications');
      setNotifications(data);
    } catch (err) {
      console.error('Failed to load notifications:', err);
    }
  };

  const markNotificationsRead = async () => {
    const unread = notifications.filter(n => !n.is_read).map(n => n.id);
    if (unread.length === 0) return;
    try {
      await apiFetch('/notifications/read', {
        method: 'POST',
        body: JSON.stringify({ notification_ids: unread })
      });
      fetchNotifications();
    } catch (err) {
      console.error(err);
    }
  };

  // Real-time WebSocket notifications with fallback polling when disconnected
  useEffect(() => {
    if (!isAuthenticated) {
      setSyncStatus('offline');
      return;
    }

    let ws = null;
    let closedByUser = false;
    let reconnectTimer = null;
    let pingTimer = null;

    const buildWsUrl = () => {
      if (API_URL.startsWith('http://') || API_URL.startsWith('https://')) {
        return API_URL.replace(/^http/, 'ws') + '/ws/notifications';
      }
      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      return `${proto}//${window.location.host}${API_URL}/ws/notifications`;
    };

    const connectWs = () => {
      setSyncStatus('connecting');
      try {
        ws = new WebSocket(buildWsUrl());
      } catch {
        setSyncStatus('offline');
        return;
      }

      ws.onopen = () => {
        const activeToken = localStorage.getItem('token') || token;
        ws.send(JSON.stringify({ type: 'auth', token: activeToken }));
        pingTimer = setInterval(() => {
          if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send('ping');
          }
        }, 30000);
      };

      ws.onmessage = (event) => {
        try {
          const msg = JSON.parse(event.data);
          if (msg.type === 'connected') {
            setSyncStatus('online');
          } else if (msg.type === 'notification' && msg.notification) {
            setNotifications((prev) => {
              if (prev.some((n) => n.id === msg.notification.id)) return prev;
              return [msg.notification, ...prev];
            });
          }
        } catch {
          // Ignore non-JSON keepalive messages
        }
      };

      ws.onerror = () => {
        setSyncStatus('offline');
      };

      ws.onclose = () => {
        setSyncStatus('offline');
        if (pingTimer) clearInterval(pingTimer);
        if (!closedByUser) {
          reconnectTimer = setTimeout(connectWs, 5000);
        }
      };
    };

    connectWs();
    // Low-frequency fallback sync for worker-thread notifications
    const pollInterval = setInterval(fetchNotifications, 30000);

    return () => {
      closedByUser = true;
      clearInterval(pollInterval);
      if (pingTimer) clearInterval(pingTimer);
      if (reconnectTimer) clearTimeout(reconnectTimer);
      if (ws && ws.readyState <= WebSocket.OPEN) {
        ws.close();
      }
    };
  }, [isAuthenticated]);

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-screen">
        <div className="relative w-16 h-16">
          <div className="absolute border-4 border-indigo-500/20 border-t-indigo-500 rounded-full w-full h-full animate-spin"></div>
        </div>
      </div>
    );
  }

  if (!token) {
    return <AuthView onAuthSuccess={handleAuthSuccess} setToken={setToken} />;
  }

  const handleViewRun = (runId) => {
    setSelectedRunId(runId);
    setCurrentView('workflows');
  };

  const renderActiveView = () => {
    switch (currentView) {
      case 'dashboard':
        return <HomeView apiFetch={apiFetch} user={user} setCurrentView={setCurrentView} onViewRun={handleViewRun} />;
      case 'workflows':
        return <WorkflowsView apiFetch={apiFetch} user={user} initialRunId={selectedRunId} onClearInitialRun={() => setSelectedRunId(null)} />;
      case 'research':
        return <ResearchView apiFetch={apiFetch} refreshAccessToken={refreshAccessToken} handleLogout={handleLogout} user={user} />;
      case 'files':
        return <FilesView apiFetch={apiFetch} user={user} />;
      case 'search':
        return <SearchView apiFetch={apiFetch} query={searchQuery} />;
      case 'team':
        return <TeamView apiFetch={apiFetch} user={user} />;
      default:
        return <HomeView apiFetch={apiFetch} user={user} setCurrentView={setCurrentView} onViewRun={handleViewRun} />;
    }
  };

  return (
    <div className="flex min-h-screen overflow-hidden">
      {/* Sidebar Navigation */}
      <Sidebar currentView={currentView} setCurrentView={setCurrentView} handleLogout={handleLogout} user={user} />

      {/* Main Content Area */}
      <div className="flex-1 flex flex-col min-w-0">
        <TopNav 
          user={user} 
          notifications={notifications} 
          markNotificationsRead={markNotificationsRead}
          syncStatus={syncStatus}
          searchQuery={searchQuery}
          setSearchQuery={setSearchQuery}
          setCurrentView={setCurrentView}
        />
        
        <main className="flex-1 overflow-y-auto p-6 md:p-8">
          {renderActiveView()}
        </main>
      </div>
    </div>
  );
}

const root = ReactDOM.createRoot(document.getElementById('root'));
root.render(<App />);
