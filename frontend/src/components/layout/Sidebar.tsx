import React from 'react';
import { NavLink, useNavigate } from 'react-router-dom';
import {
  LayoutDashboard,
  TableProperties,
  Network,
  History,
  Bell,
  Settings,
  ShieldCheck,
  LogOut,
  User,
} from 'lucide-react';
import { useAuth } from '../../context/AuthContext';

const NAV_ITEMS = [
  { name: 'Dashboard', path: '/', icon: LayoutDashboard },
  { name: 'HBS Tables', path: '/tables', icon: TableProperties },
  { name: 'Sources', path: '/sources', icon: Network },
  { name: 'Monitoring History', path: '/history', icon: History },
  { name: 'Notifications', path: '/notifications', icon: Bell },
  { name: 'Settings', path: '/settings', icon: Settings },
];

export const Sidebar: React.FC = () => {
  const { user, logout } = useAuth();
  const navigate = useNavigate();

  const handleLogout = async () => {
    await logout();
    navigate('/login', { replace: true });
  };

  return (
    <aside className="w-64 flex-shrink-0 bg-slate-900 text-slate-200 flex flex-col justify-between border-r border-slate-800 shadow-xl select-none z-20">
      {/* Brand Header */}
      <div>
        <div className="px-6 py-5 border-b border-slate-800/80 flex items-center gap-3">
          <div className="w-9 h-9 rounded-lg bg-blue-600 flex items-center justify-center font-bold text-white shadow-md shadow-blue-500/20">
            🏛️
          </div>
          <div>
            <h1 className="font-bold text-base tracking-wide text-white leading-tight">RBI</h1>
            <p className="text-[10px] font-semibold tracking-wider text-blue-400 uppercase">
              Source Monitoring
            </p>
          </div>
        </div>

        {/* Navigation Menu */}
        <nav className="p-3 space-y-1">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            return (
              <NavLink
                key={item.path}
                to={item.path}
                end={item.path === '/'}
                className={({ isActive }) =>
                  `flex items-center gap-3 px-3.5 py-2.5 rounded-lg text-xs font-semibold tracking-wide transition-all ${
                    isActive
                      ? 'bg-blue-600 text-white shadow-sm shadow-blue-600/30'
                      : 'text-slate-400 hover:text-slate-100 hover:bg-slate-800/70'
                  }`
                }
              >
                <Icon className="h-4 w-4 flex-shrink-0" />
                <span>{item.name}</span>
              </NavLink>
            );
          })}
        </nav>
      </div>

      {/* Footer info badge & authenticated user controls */}
      <div className="p-4 border-t border-slate-800/80 bg-slate-950/40 space-y-2">
        {user && (
          <div className="flex items-center justify-between gap-2 pb-2 border-b border-slate-800/70">
            <div className="flex items-center gap-2 min-w-0">
              <User className="h-3.5 w-3.5 text-blue-400 flex-shrink-0" />
              <div className="min-w-0">
                <div className="text-xs font-semibold text-slate-200 truncate">{user.username}</div>
                <div className="text-[10px] text-slate-500 uppercase">{user.role}</div>
              </div>
            </div>
            <button
              type="button"
              onClick={handleLogout}
              className="inline-flex items-center gap-1 rounded px-2 py-1 text-[11px] font-medium text-slate-300 hover:text-white hover:bg-slate-800 transition"
              title="Sign out"
            >
              <LogOut className="h-3 w-3" />
              <span>Logout</span>
            </button>
          </div>
        )}
        <div className="flex items-center gap-2">
          <span className="w-2 h-2 rounded-full bg-emerald-500 animate-pulse" />
          <span className="text-xs font-semibold text-emerald-400">System Online</span>
        </div>
        <div className="flex items-center gap-1.5 text-[11px] text-slate-500">
          <ShieldCheck className="h-3 w-3 text-slate-400" />
          <span>Production Security</span>
        </div>
        <div className="text-[10px] text-slate-500">v1.0.0 · PostgreSQL</div>
      </div>
    </aside>
  );
};
