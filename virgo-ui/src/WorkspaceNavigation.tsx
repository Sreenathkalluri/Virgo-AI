import type { ReactNode } from 'react';

const navigationPaths: Record<string, string> = {
  Today: 'M3 10 12 3l9 7v11h-6v-7H9v7H3V10Z',
  Inbox: 'M4 4h16v16H4V4Zm0 10h5l2 3h2l2-3h5',
  Chat: 'M3 4h18v13h-7l-4 4v-4H3V4Z',
  Flows: 'm13 2-9 12h7l-1 8 10-13h-7l0-7Z',
  Dashboards: 'M3 3h6v6H3V3Zm12 0h6v6h-6V3ZM3 15h6v6H3v-6Zm12 0h6v6h-6v-6Z',
  Library: 'M3 7h7l2 2h9v12H3V7Zm0 0V4h7l2 3',
  Integrations: 'M3 3h12v12H3V3Zm6 6h12v12H9V9Z',
  Memory: 'M9 4a3 3 0 0 0-5 3 4 4 0 0 0-1 7 4 4 0 0 0 6 5 3 3 0 0 0 3 1V5a3 3 0 0 0-3-1Zm6 0a3 3 0 0 1 5 3 4 4 0 0 1 1 7 4 4 0 0 1-6 5 3 3 0 0 1-3 1',
  Confidence: 'M12 3 4 6v6c0 5 8 9 8 9s8-4 8-9V6l-8-3Zm-4 9 3 3 5-6',
};
export function NavigationIcon({ name }: { name: string }) {
  return <svg className="navigation-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={navigationPaths[name]}/></svg>;
}

type WorkspaceNavigationProps = {
  page: string;
  sidebarCollapsed: boolean;
  onToggleSidebar: () => void;
  children: ReactNode;
};

export default function WorkspaceNavigation({ page, sidebarCollapsed, onToggleSidebar, children }: WorkspaceNavigationProps) {
  return (
    <header className="workspace-header">
      <div className="header-title">
        <span className="brand mobile-brand" aria-label="Virgo AI"><span className="brand-script">Virgo</span><span className="brand-ai">AI</span></span>
        <button className="sidebar-toggle" type="button" aria-controls="workspace-navigation"
          aria-expanded={!sidebarCollapsed} aria-label={sidebarCollapsed ? 'Expand navigation' : 'Collapse navigation'}
          onClick={onToggleSidebar}>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden="true">
            <rect x="3" y="4" width="18" height="16" rx="1"/>
            <path d="M9 4v16M5 8h2m-2 4h2"/>
          </svg>
        </button>
        <span className="workspace-page"><NavigationIcon name={page}/>{page}</span>
      </div>
      <div className="header-controls">{children}</div>
    </header>
  );
}
