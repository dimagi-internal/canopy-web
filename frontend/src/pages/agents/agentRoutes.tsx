import type { RouteObject } from 'react-router-dom'
import { Navigate } from 'react-router-dom'
import { lazySection, LazySection } from '@/components/LazySection'
import { CredentialsRedirect } from './CredentialsRedirect'
import { KeepQueryRedirect } from './KeepQueryRedirect'
import { AgentSkillsPage } from './AgentSkillsPage'

// An agent's pages, under `/w/:workspace/agents/:slug`. Their own module so a
// test of the agent's addresses reads the real routes without importing every
// page in the app (router.tsx pulls in ~90 eagerly).

const AgentOverviewSection = lazySection(() =>
  import('./AgentOverviewSection').then((m) => ({ default: m.AgentOverviewSection })),
)
const AgentProjectsSection = lazySection(() =>
  import('./AgentProjectsSection').then((m) => ({ default: m.AgentProjectsSection })),
)
const AgentProjectPage = lazySection(() =>
  import('./AgentProjectPage').then((m) => ({ default: m.AgentProjectPage })),
)
const ContributorPage = lazySection(() =>
  import('./ContributorPage').then((m) => ({ default: m.ContributorPage })),
)
const ConnectGooglePage = lazySection(() =>
  import('./ConnectGooglePage').then((m) => ({ default: m.ConnectGooglePage })),
)
const AgentTasksSection = lazySection(() =>
  import('./AgentTasksSection').then((m) => ({ default: m.AgentTasksSection })),
)
const AgentTurnsSection = lazySection(() =>
  import('./AgentTurnsSection').then((m) => ({ default: m.AgentTurnsSection })),
)
const TriggersSection = lazySection(() =>
  import('./TriggersSection').then((m) => ({ default: m.TriggersSection })),
)
const AgentSettingsSection = lazySection(() =>
  import('./AgentSettingsSection').then((m) => ({ default: m.AgentSettingsSection })),
)
const AgentDefinitionSection = lazySection(() =>
  import('./AgentDefinitionSection').then((m) => ({ default: m.AgentDefinitionSection })),
)
const AgentCapabilitiesSection = lazySection(() =>
  import('./AgentCapabilitiesSection').then((m) => ({ default: m.AgentCapabilitiesSection })),
)
const AgentSkillsSection = lazySection(() =>
  import('./AgentSkillsSection').then((m) => ({ default: m.AgentSkillsSection })),
)
const AgentMailSection = lazySection(() =>
  import('./AgentMailSection').then((m) => ({ default: m.AgentMailSection })),
)
const AgentHuddlesSection = lazySection(() =>
  import('./AgentHuddlesSection').then((m) => ({ default: m.AgentHuddlesSection })),
)
const AgentLearningSection = lazySection(() =>
  import('./AgentLearningSection').then((m) => ({ default: m.AgentLearningSection })),
)
const AgentHistorySection = lazySection(() =>
  import('./AgentHistorySection').then((m) => ({ default: m.AgentHistorySection })),
)

export const agentRouteChildren: RouteObject[] = [
  // Overview is where an agent opens: what it is for, who owns it, a box to
  // ask it something, its recent sessions and what is waiting on you.
  { index: true, element: <Navigate to="overview" replace /> },
  { path: 'overview', element: <LazySection><AgentOverviewSection /></LazySection> },
  { path: 'projects', element: <LazySection><AgentProjectsSection /></LazySection> },
  { path: 'projects/:ref', element: <LazySection><AgentProjectPage /></LazySection> },
  // One contributor's page on a project: their words, their ideas (hal T69).
  { path: 'projects/:ref/people/:person', element: <LazySection><ContributorPage /></LazySection> },
  { path: 'tasks', element: <LazySection><AgentTasksSection /></LazySection> },
  // Old addresses for the same things — bookmarks and links in old emails.
  // Those that took a query keep it (an old `/items?batch=` link).
  { path: 'work', element: <KeepQueryRedirect to="../tasks" /> },
  { path: 'inbox', element: <KeepQueryRedirect to="../tasks" add={{ waiting: 'me' }} /> },
  { path: 'needs-you', element: <KeepQueryRedirect to="../tasks" add={{ waiting: 'me' }} /> },
  { path: 'items', element: <KeepQueryRedirect to="../tasks" /> },
  { path: 'work-products', element: <Navigate to="../projects" replace /> },
  { path: 'syncs', element: <Navigate to="../turns#status-reports" replace /> },
  { path: 'turns', element: <LazySection><AgentTurnsSection /></LazySection> },
  { path: 'triggers', element: <LazySection><TriggersSection /></LazySection> },
  { path: 'huddles', element: <LazySection><AgentHuddlesSection /></LazySection> },
  // What Canopy Brain found about it, or has to change in it.
  { path: 'learning', element: <LazySection><AgentLearningSection /></LazySection> },
  { path: 'mail', element: <LazySection><AgentMailSection /></LazySection> },
  // Cloud capabilities it declares, and the workspace admin's grants.
  { path: 'capabilities', element: <LazySection><AgentCapabilitiesSection /></LazySection> },
  // A stored agent's files, revisions and draft (no git repo; apps/agent_definitions).
  { path: 'definition', element: <LazySection><AgentDefinitionSection /></LazySection> },
  // Settings is tabs (`settings/security`, …); bare `settings` opens the
  // tab an old `#anchor` belongs to (settingsTabs.ts), else Overview.
  { path: 'settings', element: <LazySection><AgentSettingsSection /></LazySection> },
  { path: 'settings/:tab', element: <LazySection><AgentSettingsSection /></LazySection> },
  // Credentials lives in Settings now. Old links (and bookmarks) keep
  // working and keep their query, e.g. `?google=ok`.
  { path: 'credentials', element: <CredentialsRedirect /> },
  // A person connects their OWN Google account to the agent (a delegated
  // credential); pages link here with `?services=gmail`.
  { path: 'connect/google', element: <LazySection><ConnectGooglePage /></LazySection> },
  {
    // Skills and their history are one subject, two views.
    path: 'skills',
    element: <AgentSkillsPage />,
    children: [
      { index: true, element: <LazySection><AgentSkillsSection /></LazySection> },
      { path: 'history', element: <LazySection><AgentHistorySection /></LazySection> },
    ],
  },
  // History was its own rail entry, named after neither skills nor the
  // repo it reads. Old links keep working.
  { path: 'history', element: <Navigate to="../skills/history" replace /> },
]
