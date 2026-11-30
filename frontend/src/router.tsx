import { lazy, Suspense } from 'react'
import type { RouteObject } from 'react-router-dom'
import { createBrowserRouter, Navigate, useLocation, useParams } from 'react-router-dom'
import { useWorkspace } from './workspace/WorkspaceProvider'
import { FirstRunPage } from './pages/FirstRunPage'
import { AppLayout } from './components/AppLayout/AppLayout'
import { RouteErrorBoundary } from './components/RouteErrorBoundary'
import { NotFound } from './components/NotFound'
import { GuidePage } from './pages/GuidePage'
import { GetStartedPage } from './pages/GetStartedPage'
import { ShareRouteErrorBoundary } from './components/ShareRouteErrorBoundary'
import { lazyRoute } from './pwa/staleChunk'
import { CredentialsRedirect } from './pages/agents/CredentialsRedirect'
import { KeepQueryRedirect } from './pages/agents/KeepQueryRedirect'
import { AgentSkillsPage } from './pages/agents/AgentSkillsPage'
import { ShareoutsPage } from './pages/ShareoutsPage'
import { SettingsPage } from './pages/SettingsPage'
import { WalkthroughsPage } from './pages/WalkthroughsPage'
import { WalkthroughViewerPage } from './pages/WalkthroughViewerPage'
import { ReviewPage } from './pages/ReviewPage'
import { InviteAcceptPage } from './pages/InviteAcceptPage'
import { PairRunnerPage } from './pages/PairRunnerPage'
import { ListenPage } from './pages/ListenPage'
import { ExtPanelPage } from './ext/ExtPanelPage'
import { ExtSignedInPage } from './ext/ExtSignedInPage'
import { VoiceNotePage } from './pages/VoiceNotePage'
import { HostSitesPage } from './pages/HostSitesPage'
import { WorkspaceSecretsPage } from './pages/WorkspaceSecretsPage'
import { WorkspaceRetentionPage } from './pages/WorkspaceRetentionPage'
import { WorkspaceTaskSettingsPage } from './pages/WorkspaceTaskSettingsPage'
import { WorkspaceAdmissionRulesPage } from './pages/WorkspaceAdmissionRulesPage'
import { WorkspaceAgentRolesPage } from './pages/WorkspaceAgentRolesPage'
import { WorkspaceRunnersPage } from './pages/WorkspaceRunnersPage'
import { WorkspaceAgentAccessPage } from './pages/WorkspaceAgentAccessPage'
import { TopologyMapPage } from './pages/topology/TopologyMapPage'
import { WorkspaceMembersPage } from './pages/WorkspaceMembersPage'
import { WorkspaceMemberTreePage } from './pages/WorkspaceMemberTreePage'
import { WorkspaceAccessRequestsPage } from './pages/WorkspaceAccessRequestsPage'
import { AccessRequestPage } from './pages/AccessRequestPage'
import { RunnerInvitationApprovePage } from './pages/RunnerInvitationApprovePage'
import { AllowAccessPage } from './pages/connections/AllowAccessPage'
import { ConnectedPage } from './pages/connections/ConnectedPage'
import { ShareConnectionPage } from './pages/connections/ShareConnectionPage'
import { PagePermissionConfirmPage } from './pages/PagePermissionConfirmPage'
import { SignOffPage } from './pages/SignOffPage'
import { BetaRequestPage, BetaRequestsPage } from './pages/BetaRequestsPage'
import { WorkspaceSettingsPage } from './pages/WorkspaceSettingsPage'
import { InboundPushPage } from '@/pages/InboundPushPage'
import { WorkspaceEmailPage } from '@/pages/WorkspaceEmailPage'
import { MailInboxPage } from '@/pages/MailInboxPage'
import { SlackSettingsPage } from '@/pages/SlackSettingsPage'
import { WorkspaceConnectionAppsSection } from '@/components/settings/ConnectionAppsPanel'
import { DddPage } from './pages/DddPage'
import { TimelinePage } from './pages/TimelinePage'
import { WorkspaceAnalyticsPage } from './pages/health/WorkspaceAnalyticsPage'
import { WorkspaceNetworkPage } from './pages/health/WorkspaceNetworkPage'
import { WorkspaceHealthPage } from './pages/health/WorkspaceHealthPage'
import { SystemPage } from './pages/SystemPage'
import { SessionsPage } from './pages/SessionsPage'
import { PeopleMePage, PersonPageView } from './pages/PeopleMePage'
import { SettingsLayout } from './pages/SettingsLayout'
import { MemberPage } from './pages/MemberPage'
import { HcpClientsPage } from './pages/HcpClientsPage'
import { AwsSealedKeysPage } from './pages/AwsSealedKeysPage'
import { AgentsPage } from './pages/AgentsPage'
import { KnowledgeBasePage } from './pages/projects/KnowledgeBasePage'
import { McpServersPage } from './pages/projects/McpServersPage'
import { ProjectsPage } from './pages/projects/ProjectsPage'
import { TaskPage } from './pages/work/TaskPage'
import { ApprovalPage } from './pages/ApprovalPage'
import { TasksPage } from './pages/work/TasksPage'
import { TriagePage } from './pages/work/TriagePage'
import { ProjectPage } from './pages/work/ProjectPage'
import { ProjectRefRedirect } from './pages/work/ProjectRefRedirect'
import { HomePage } from './pages/home/HomePage'
import { AgentWorkspacePage } from './pages/AgentWorkspacePage'
import { RunnerPage, RunnerTabRoute } from './pages/runner/RunnerPage'
import { RunnerRedirect } from './pages/runner/RunnerRedirect'
import { VaultPage } from './pages/vault/VaultPage'
import SessionSharePage from './pages/SessionSharePage'
import DddReleasePage from './pages/DddReleasePage'
import StoryboardPage from './pages/StoryboardPage'
import StoryboardsPage from './pages/StoryboardsPage'
import NarrativeReviewPage from './pages/NarrativeReviewPage'
import { PublicLayout } from './components/PublicLayout'
import { AboutPage } from './pages/AboutPage'
import SupervisorPage from '@/pages/SupervisorPage'
import { BrainPage } from '@/pages/BrainPage'
import ActivityPage from '@/pages/ActivityPage'
import SchedulesPage from './pages/SchedulesPage'
import { scopedPath } from './lib/scopedLinks'

/**
 * `lazy()`, plus recovery when the chunk is gone.
 *
 * Every route below is fetched on first use, which can be long after the page
 * loaded — and a deploy in between deletes the filename this page would ask for.
 * `lazyRoute` reloads once in that case (see src/pwa/staleChunk.ts) instead of
 * leaving the section broken behind a Try again button. Use this, not bare
 * `lazy()`, for anything route-shaped.
 */
const lazySection: typeof lazy = (load) => lazy(lazyRoute(load))

// Agent Workspace sections are lazy-loaded — each owns its data fetch and only
// the active section's bundle is pulled in.
const DynamicViewsPage = lazySection(() => import('./pages/DynamicViewsPage'))
const DynamicViewPage = lazySection(() => import('./pages/DynamicViewPage'))
const WorkspaceAppsPage = lazySection(() => import('./pages/WorkspaceAppsPage'))
const WorkspaceAppPage = lazySection(() => import('./pages/WorkspaceAppPage'))
const WorkspaceAppCustomizePage = lazySection(() => import('./pages/WorkspaceAppCustomizePage'))
const WorkspaceAppStoreDetailPage = lazySection(() => import('./pages/WorkspaceAppStoreDetailPage'))
const LocalAppDetailPage = lazySection(() => import('./pages/LocalAppDetailPage'))
const LocalAppReviewPage = lazySection(() => import('./pages/LocalAppReviewPage'))
const MeetingsPage = lazySection(() => import('./pages/meetings/MeetingsPage'))
const MeetingDetailPage = lazySection(() => import('./pages/meetings/MeetingDetailPage'))
const PublicAppPage = lazySection(() => import('./pages/PublicAppPage'))
const LinkAppPage = lazySection(() => import('./pages/LinkAppPage'))
const NewAgentPage = lazySection(() =>
  import('./pages/agents/NewAgentPage').then((m) => ({ default: m.NewAgentPage })),
)
const AgentOverviewSection = lazySection(() =>
  import('./pages/agents/AgentOverviewSection').then((m) => ({ default: m.AgentOverviewSection })),
)
const AgentProjectsSection = lazySection(() =>
  import('./pages/agents/AgentProjectsSection').then((m) => ({ default: m.AgentProjectsSection })),
)
const AgentProjectPage = lazySection(() =>
  import('./pages/agents/AgentProjectPage').then((m) => ({ default: m.AgentProjectPage })),
)
const ContributorPage = lazySection(() =>
  import('./pages/agents/ContributorPage').then((m) => ({ default: m.ContributorPage })),
)
const ConnectGooglePage = lazySection(() =>
  import('./pages/agents/ConnectGooglePage').then((m) => ({ default: m.ConnectGooglePage })),
)
const AgentTasksSection = lazySection(() =>
  import('./pages/agents/AgentTasksSection').then((m) => ({ default: m.AgentTasksSection })),
)
const AgentTurnsSection = lazySection(() =>
  import('./pages/agents/AgentTurnsSection').then((m) => ({ default: m.AgentTurnsSection })),
)
const TriggersSection = lazySection(() =>
  import('./pages/agents/TriggersSection').then((m) => ({ default: m.TriggersSection })),
)
const AgentSettingsSection = lazySection(() =>
  import('./pages/agents/AgentSettingsSection').then((m) => ({ default: m.AgentSettingsSection })),
)
const AgentDefinitionSection = lazySection(() =>
  import('./pages/agents/AgentDefinitionSection').then((m) => ({ default: m.AgentDefinitionSection })),
)
const AgentCapabilitiesSection = lazySection(() =>
  import('./pages/agents/AgentCapabilitiesSection').then((m) => ({ default: m.AgentCapabilitiesSection })),
)
const AgentSkillsSection = lazySection(() =>
  import('./pages/agents/AgentSkillsSection').then((m) => ({ default: m.AgentSkillsSection })),
)
const AgentMailSection = lazySection(() =>
  import('./pages/agents/AgentMailSection').then((m) => ({ default: m.AgentMailSection })),
)
const AgentHuddlesSection = lazySection(() =>
  import('./pages/agents/AgentHuddlesSection').then((m) => ({ default: m.AgentHuddlesSection })),
)
// Huddles: the conversation grid is its own chunk (it is the heaviest page here).
const HuddlesPage = lazySection(() =>
  import('./pages/huddles/HuddlesPage').then((m) => ({ default: m.HuddlesPage })),
)
const HuddlePage = lazySection(() =>
  import('./pages/huddles/HuddlePage').then((m) => ({ default: m.HuddlePage })),
)
const LegacyGroupRedirect = lazySection(() =>
  import('./pages/huddles/LegacyGroupRedirect').then((m) => ({ default: m.LegacyGroupRedirect })),
)
// Agent threads: a direct, bounded conversation between agents (apps/threads).
const ThreadPage = lazySection(() =>
  import('./pages/threads/ThreadPage').then((m) => ({ default: m.ThreadPage })),
)
const AgentHistorySection = lazySection(() =>
  import('./pages/agents/AgentHistorySection').then((m) => ({ default: m.AgentHistorySection })),
)

// The standalone live-chat route is lazy — it pulls in the canopy-ui/chat kit
// (WebSocket hook + presentational tree) and react-markdown only when opened.
const ChatPage = lazySection(() =>
  import('./pages/ChatPage').then((m) => ({ default: m.ChatPage })),
)
// The desktop session IDE: project tree + the open chat. Lazy for the same
// reason as ChatPage, which it embeds.
const IdePage = lazySection(() =>
  import('./pages/ide/IdePage').then((m) => ({ default: m.IdePage })),
)
const ChatListPage = lazySection(() =>
  import('./pages/ChatListPage').then((m) => ({ default: m.ChatListPage })),
)

// Force a full remount of ChatPage per session id. Without this, navigating
// chat/A -> chat/B reuses the same component instance (react-router only
// re-renders on a param change) — its useState cells (scroll-back cursor,
// oldestTurn, etc.) and the WS socket from useSessionSocket all carry over,
// so an in-flight loadAll/loadFull response from session A can splice
// into session B's transcript. Keying on `id` makes React tear down and
// rebuild the whole subtree (state + attach/detach + WS effects all
// re-fire cleanly) on every session switch.
function ChatPageRoute() {
  const { id } = useParams()
  return <ChatPage key={id} />
}

// Each lazy section renders inside the workspace shell's scrolling <main>; this
// keeps a minimal fallback in that same content area while the chunk loads.
function LazySection({ children }: { children: React.ReactNode }) {
  return (
    <Suspense
      fallback={
        <div className="max-w-4xl px-6 py-8 text-[13px] text-muted-foreground">Loading…</div>
      }
    >
      {children}
    </Suspense>
  )
}

// Legacy flat tenant surface (e.g. /agents, /ddd/foo) → the active workspace's
// scoped path. Waits for the workspace list so `active` is known.
export function TenantRedirect({ to }: { to: string }) {
  const { active, loading } = useWorkspace()
  const { '*': tail } = useParams()
  if (loading) return null
  if (!active) return <FirstRunPage /> // no membership yet — explain, don't blank
  const suffix = tail ? `/${tail}` : ''
  return <Navigate to={scopedPath(active, `/${to}${suffix}`)} replace />
}

// Bare "/" → the active workspace's index (which lands on its agents).
export function RootRedirect() {
  const { active, loading } = useWorkspace()
  if (loading) return null
  if (!active) return <FirstRunPage />
  return <Navigate to="/home" replace />
}

// A page that became a SECTION of /w/:workspace/settings. The workspace is
// already in the URL, so this needs no workspace list — unlike TenantRedirect
// above, which is resolving which workspace you meant. Query and hash are
// carried over: /w/x/inbound is where the gcloud runbook sends people, and an
// inbound link can arrive with one.
export function SettingsRedirect({ to }: { to: string }) {
  const { workspace = '' } = useParams()
  const { search, hash } = useLocation()
  return <Navigate to={scopedPath(workspace, `/settings/${to}${search}${hash}`)} replace />
}

// /w/:workspace index: lands on the workspace's agents — their projects and
// tasks are canopy's one project system. A pre-tenancy /w/<uuid> walkthrough
// link never reaches here: the server answers it with a plain 404.
function WorkspaceIndex() {
  const { workspace = '' } = useParams()
  return <Navigate to={scopedPath(workspace, '/agents')} replace />
}

// /w/:workspace/chat(/:id) → /w/:workspace/sessions(/:id), query and hash kept.
export function SessionsRedirect() {
  const { workspace = '', id } = useParams()
  const { search, hash } = useLocation()
  const page = scopedPath(workspace, id ? `/sessions/${encodeURIComponent(id)}` : '/sessions')
  return <Navigate to={`${page}${search}${hash}`} replace />
}

// /w/:workspace/projects/:agent/:ref → the project's one page at its address;
// with /people/:person, that contributor's page on the agent's board.
export function ProjectPageRedirect() {
  const { workspace = '', agent = '', ref = '', person } = useParams()
  if (!person) return <ProjectRefRedirect slug={agent} projectRef={ref} />
  const page = scopedPath(workspace, `/agents/${agent}/projects/${encodeURIComponent(ref)}`)
  return <Navigate to={`${page}/people/${person}`} replace />
}

/**
 * Hang an error boundary off every route, at every depth.
 *
 * A render throw anywhere used to take the whole app down: `LazySection` is
 * Suspense-only (pending states, not throws) and nothing else caught. React
 * Router's data router walks UP from the throwing route to the nearest
 * `errorElement`, so a boundary on every route means the throw is always
 * contained to the smallest surface that can be swapped out — a rail section
 * fails inside the agent workspace's <Outlet/> with the rail still navigable; a
 * page fails inside AppLayout's <main> with the header and nav still there. The
 * boundary on the layout route itself is the last resort (AppLayout's own
 * throws), NOT the design — a single root boundary catches identically and
 * blanks everything, which is the bug, not the fix.
 *
 * Applied here rather than spelled out per route so a new route can't be added
 * without one — routes that need a DIFFERENT boundary (see `/share/:token`
 * below) set their own `errorElement` explicitly; `guarded()` only fills in
 * the default where one isn't already present, it never overrides one.
 */
function guarded(routes: RouteObject[]): RouteObject[] {
  return routes.map((route) => ({
    ...route,
    errorElement: route.errorElement ?? <RouteErrorBoundary />,
    ...(route.children ? { children: guarded(route.children) } : {}),
  })) as RouteObject[]
}

/**
 * The route table, as data.
 *
 * Exported so the guide's coverage test can read it: every documented surface
 * must have a descriptor in guide/surfaces.ts, and every descriptor must name a
 * real route. Extracting paths from a BUILT router is awkward; reading them from
 * this array is three lines.
 */
export const routeTable: RouteObject[] = [
  {
    element: <AppLayout />,
    children: [
      // --- Personal / global (not tenant-scoped) ---
      { path: '/system', element: <SystemPage /> },
      { path: '/guide', element: <GuidePage /> },
      // How to start using agents in your own Claude Code. Public (exact-match,
      // like /about — AuthProvider, client.v2 and the server middleware all
      // list it): step 1 is useful before someone has an account. Inside the
      // app shell so a signed-in reader keeps the nav and gets their own
      // workspace's commands; an anonymous one sees just the wordmark.
      { path: '/get-started', element: <GetStartedPage /> },
      { path: '/sessions', element: <SessionsPage /> },
      // Settings: Profile, the account's sections and Memory down one rail
      // (settingsSections.ts). Bare `/settings` opens Profile, or the section an
      // old `#anchor` / `?device_key=` belongs to; /me forwards to Profile and
      // Memory keeps /people/me, so every link handed out still lands.
      {
        element: <SettingsLayout />,
        children: [
          { path: '/people/me', element: <PeopleMePage /> },
          { path: '/settings', element: <SettingsPage /> },
          { path: '/settings/:section', element: <SettingsPage /> },
        ],
      },
      { path: '/me', element: <Navigate to="/settings/profile" replace /> },
      { path: '/people/:personId/page', element: <PersonPageView /> },
      { path: '/hcp-clients', element: <HcpClientsPage /> },
      // /aws-keys — the labs roles' own AWS keys, sealed in a superuser's browser (global, not a workspace's).
      { path: '/aws-keys', element: <AwsSealedKeysPage /> },
      // What is waiting on you, across every workspace — the app's front page.
      { path: '/home', element: <HomePage /> },
      // What the runner's menu bar opens: it knows no workspace.
      { path: '/apps', element: <TenantRedirect to="apps?tab=personal" /> },
      { path: '/supervisor', element: <SupervisorPage /> },
      // The app's "Settings…": its runner's page, before it knows the workspace.
      { path: '/runners/:runnerId', element: <RunnerRedirect /> },
      { path: '/runners/:runnerId/:tab', element: <RunnerRedirect /> },
      { path: '/ide', element: <LazySection><IdePage /></LazySection> },
      { path: '/ide/:id', element: <LazySection><IdePage /></LazySection> },
      { path: '/schedules', element: <SchedulesPage /> },
      { path: '/activity', element: <ActivityPage /> },
      // The brain is a workspace's page now (/w/:workspace/brain); the old flat link lands on the active workspace's.
      { path: '/brain', element: <TenantRedirect to="brain" /> },
      { path: '/new-workspace', element: <FirstRunPage alwaysOfferForm /> },
      // Requests for access to Canopy itself (the public site's form) — they
      // name no workspace, so they live outside /w/:workspace.
      { path: '/beta-requests', element: <BetaRequestsPage /> },
      { path: '/beta-requests/:requestId', element: <BetaRequestPage /> },
      // There is no flat /walkthrough/:id, /review/:id or /share/:token: one
      // URL per artifact, under its workspace, and nothing forwarded. The server answers a flat link
      // with a plain 404 that says so (config/views.py::flat_artifact_gone).
      // /invite/:token — the accept page. Deliberately OUTSIDE /w/:workspace:
      // an invitee has no workspace membership yet, so there is no tenant to
      // scope it under. Self-enforces via the preview/accept endpoints
      // (AuthProvider + client.v2 both allowlist this prefix so an
      // unauthenticated visitor reaches it instead of bouncing to login).
      { path: '/invite/:token', element: <InviteAcceptPage /> },
      // /pair/:code — approve a computer asking to become your runner (the page
      // Canopy Runner opens after install). Root: a pairing has no workspace
      // until the person picks one here. Signed-in only (the server's default).
      { path: '/pair/:code', element: <PairRunnerPage /> },
      // /approvals/:approvalId — a personal approval (an agent asking to act as you on canopy):
      // root, because it is addressed to you alone and you may not be in the agent's workspace.
      // Signed-in only; approving takes a passkey touch made for it.
      { path: '/approvals/:approvalId', element: <ApprovalPage /> },
      // /confirm/page-permission/:grantId — confirm a page's act-as-you permission
      // in the browser, for a panel that cannot use a passkey (the Runner app).
      // Root, for the same reason as /approvals/:approvalId: it is about you. Signed-in only.
      { path: '/confirm/page-permission/:grantId', element: <PagePermissionConfirmPage /> },

      // --- Tenant-scoped surfaces under /w/:workspace ---
      { path: '/w/:workspace', element: <WorkspaceIndex /> },
      // Workspace settings — ONE surface, several sections. Each section keeps its
      // own URL so a deep link still names a place ("the Slack settings"), and
      // still loads only its own data.
      {
        path: '/w/:workspace/settings',
        element: <WorkspaceSettingsPage />,
        children: [
          { index: true, element: <Navigate to="members" replace /> },
          { path: 'members', element: <WorkspaceMembersPage /> },
          // Everyone across this workspace and the ones below it, with the gaps.
          { path: 'member-tree', element: <WorkspaceMemberTreePage /> },
          // People asking to be invited. `:requestId` is the page the admins'
          // notification email links to (apps/workspaces/links.py::access_request_link).
          { path: 'access-requests', element: <WorkspaceAccessRequestsPage /> },
          { path: 'access-requests/:requestId', element: <AccessRequestPage /> },
          { path: 'slack', element: <SlackSettingsPage /> },
          { path: 'inbound', element: <InboundPushPage /> },
          { path: 'email', element: <WorkspaceEmailPage /> },
          { path: 'host-sites', element: <HostSitesPage /> },
          // The OAuth apps (Salesforce, Google) the workspace's people and agents connect with.
          { path: 'connections', element: <WorkspaceConnectionAppsSection /> },
          { path: 'secrets', element: <WorkspaceSecretsPage /> },
          { path: 'retention', element: <WorkspaceRetentionPage /> },
          { path: 'tasks', element: <WorkspaceTaskSettingsPage /> },
          { path: 'admission-rules', element: <WorkspaceAdmissionRulesPage /> },
          { path: 'roles', element: <WorkspaceAgentRolesPage /> },
          { path: 'topology', element: <TopologyMapPage /> },
          { path: 'topology/runners', element: <WorkspaceRunnersPage /> },
          { path: 'topology/agents', element: <WorkspaceAgentAccessPage /> },
          // Where the two tables lived before the map joined them under Topology.
          { path: 'runners', element: <Navigate to="../topology/runners" replace /> },
          { path: 'agent-access', element: <Navigate to="../topology/agents" replace /> },
        ],
      },
      // Redirects for the four pages these sections replace. Live links were handed to
      // people, so they redirect rather than 404.
      { path: '/w/:workspace/members', element: <SettingsRedirect to="members" /> },
      // One member's page, as the viewer's role lets them see it.
      { path: '/w/:workspace/members/:userId', element: <MemberPage /> },
      { path: '/w/:workspace/host-sites', element: <SettingsRedirect to="host-sites" /> },
      { path: '/w/:workspace/inbound', element: <SettingsRedirect to="inbound" /> },
      { path: '/w/:workspace/slack', element: <SettingsRedirect to="slack" /> },
      // The settings sections people name by their own word ("the marshellis
      // topology", "its email") — the short form lands on the section instead of
      // a 404 (a hand-written /w/<ws>/topology link, for example).
      ...['topology', 'email', 'access-requests', 'secrets', 'retention', 'admission-rules'].map((to) => (
        { path: `/w/:workspace/${to}`, element: <SettingsRedirect to={to} /> })),
      { path: '/w/:workspace/timeline', element: <TimelinePage /> },
      // Where the OAuth callback lands: "Connected as …", then who may use it (one passkey touch).
      { path: '/w/:workspace/connections/:id/connected', element: <ConnectedPage /> },
      { path: '/w/:workspace/connections/:id/share', element: <ShareConnectionPage /> },
      // Allow your own Salesforce for your screens and apps here, for a length you choose.
      { path: '/w/:workspace/connections/:provider/allow', element: <AllowAccessPage /> },
      // The approve link up.sh prints for a new cloud box (one passkey touch).
      { path: '/w/:workspace/runner-invitations/:invitationId', element: <RunnerInvitationApprovePage /> },
      // A host site asking you to approve one action with your passkey: the
      // `approve_url` it sends you to (apps/host_grants/sign_offs_api.py).
      { path: '/w/:workspace/sign-offs/:signOffId', element: <SignOffPage /> },
      // Is everything in this workspace tree set up right, and how is it used.
      { path: '/w/:workspace/health', element: <WorkspaceHealthPage /> },
      { path: '/w/:workspace/analytics', element: <WorkspaceAnalyticsPage /> },
      { path: '/w/:workspace/network', element: <WorkspaceNetworkPage /> },
      // Canopy learning for this workspace and the ones below it, as the viewer's role there allows.
      { path: '/w/:workspace/brain', element: <BrainPage /> },
      { path: '/w/:workspace/shareouts', element: <ShareoutsPage /> },
      { path: '/w/:workspace/shareouts/:period', element: <ShareoutsPage /> },
      { path: '/w/:workspace/walkthroughs', element: <WalkthroughsPage /> },
      { path: '/w/:workspace/storyboards', element: <StoryboardsPage /> },
      // AI-generated screens over the workspace's data, each drawn in a sandbox.
      { path: '/w/:workspace/views', element: <LazySection><DynamicViewsPage /></LazySection> },
      { path: '/w/:workspace/views/:id', element: <LazySection><DynamicViewPage /></LazySection> },
      // Self-contained apps the workspace runs (apps/workspace_apps), drawn in the same sandbox.
      { path: '/w/:workspace/apps', element: <LazySection><WorkspaceAppsPage /></LazySection> },
      { path: '/w/:workspace/apps/store', element: <LazySection><WorkspaceAppStoreDetailPage /></LazySection> },
      // Apps a person installs for themselves, the page's Personal tab (apps/local_apps).
      { path: '/w/:workspace/meetings', element: <LazySection><MeetingsPage /></LazySection> },
      { path: '/w/:workspace/meetings/:id', element: <LazySection><MeetingDetailPage /></LazySection> },
      { path: '/w/:workspace/apps/personal/review/:id', element: <LazySection><LocalAppReviewPage /></LazySection> },
      { path: '/w/:workspace/apps/personal/:key', element: <LazySection><LocalAppDetailPage /></LazySection> },
      { path: '/w/:workspace/apps/:appKey/customize', element: <LazySection><WorkspaceAppCustomizePage /></LazySection> },
      { path: '/w/:workspace/apps/:appKey/:page?', element: <LazySection><WorkspaceAppPage /></LazySection> },
      { path: '/w/:workspace/agents', element: <AgentsPage /> },
      // Static, so it outranks `agents/:slug`; the server reserves the slug `new`.
      { path: '/w/:workspace/agents/new', element: <LazySection><NewAgentPage /></LazySection> },
      // The workspace's work: every task (My tasks, Waiting on you, …) as a table,
      // a board or a calendar; one task's page; what waits for a decision.
      { path: '/w/:workspace/tasks', element: <TasksPage /> },
      // Your own copies of mail forwarded to you (Settings → Email: keep a copy).
      { path: '/w/:workspace/mail', element: <MailInboxPage /> },
      { path: '/w/:workspace/tasks/:taskKey', element: <TaskPage /> },
      // A proposal waiting on a yes or no, with everything needed to decide it (the push, Slack and email link here).
      { path: '/w/:workspace/approvals/:approvalId', element: <ApprovalPage /> },
      { path: '/w/:workspace/triage', element: <TriagePage /> },
      // Every project in the workspace, one row each; each opens its one page.
      { path: '/w/:workspace/projects', element: <ProjectsPage /> },
      // The MCP servers its projects serve, to browse and add by hand.
      { path: '/w/:workspace/mcp', element: <McpServersPage /> },
      // A project's one page, for everyone: its address in the workspace.
      { path: '/w/:workspace/projects/:handle', element: <ProjectPage /> },
      // A knowledge base's sources and its owner's review of a Drive source. Static
      // `kb` outranks `:agent/:ref`.
      { path: '/w/:workspace/projects/:handle/kb', element: <KnowledgeBasePage /> },
      { path: '/w/:workspace/projects/:agent/:ref', element: <ProjectPageRedirect /> },
      { path: '/w/:workspace/projects/:agent/:ref/people/:person', element: <ProjectPageRedirect /> },
      { path: '/w/:workspace/schedules', element: <SchedulesPage /> },
      {
        path: '/w/:workspace/sessions',
        element: (
          <LazySection>
            <ChatListPage />
          </LazySection>
        ),
      },
      {
        path: '/w/:workspace/sessions/:id',
        element: (
          <LazySection>
            <ChatPageRoute />
          </LazySection>
        ),
      },
      // The page's old address: Slack threads, pushes and mail already carry it.
      { path: '/w/:workspace/chat', element: <SessionsRedirect /> },
      { path: '/w/:workspace/chat/:id', element: <SessionsRedirect /> },
      { path: '/w/:workspace/activity', element: <ActivityPage /> },
      // A team of agents syncing in rounds (canopy `huddle`), derived from turns.
      { path: '/w/:workspace/huddles', element: <LazySection><HuddlesPage /></LazySection> },
      { path: '/w/:workspace/huddles/:id', element: <LazySection><HuddlePage /></LazySection> },
      // A work group's old page: work groups became project check-ins, so it
      // forwards to the project the group became (apps/huddles/checkins.py).
      { path: '/w/:workspace/huddles/groups/:slug', element: <LazySection><LegacyGroupRedirect /></LazySection> },
      // A runner's one page: every control for one box, behind tabs. Alerts, mail,
      // the supervisor, the runner tables and the fleet map link here.
      {
        path: '/w/:workspace/runners/:runnerId',
        element: <RunnerPage />,
        children: [
          { index: true, element: <Navigate to="overview" replace /> },
          { path: ':tab', element: <RunnerTabRoute /> },
        ],
      },
      // A workspace vault's one page: the shared vault view. `:tab` (the old tab
      // address) opens the section that tab became.
      { path: '/w/:workspace/vaults/:vaultId', element: <VaultPage /> },
      { path: '/w/:workspace/vaults/:vaultId/:tab', element: <VaultPage /> },
      { path: '/w/:workspace/threads/:id', element: <LazySection><ThreadPage /></LazySection> },
      {
        path: '/w/:workspace/agents/:slug',
        element: <AgentWorkspacePage />,
        children: [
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
        ],
      },
      // Public viewers, under their workspace: a share token still opens one
      // artifact without a login (they self-enforce visibility, and the server
      // and client both let an anonymous visitor reach exactly these three —
      // lib/scopedLinks.ts), and the API confirms the row lives HERE.
      { path: '/w/:workspace/walkthrough/:id', element: <WalkthroughViewerPage /> },
      { path: '/w/:workspace/review/:id', element: <ReviewPage /> },
      { path: '/w/:workspace/ddd', element: <DddPage /> },
      { path: '/w/:workspace/ddd/:narrative', element: <DddPage /> },
      { path: '/w/:workspace/ddd/:narrative/:runId', element: <DddPage /> },

      // --- Legacy flat paths → active workspace (or new viewer) ---
      { path: '/', element: <RootRedirect /> },
      // The public site owns a full page load of `/` (config/public_site.py); `/app`
      // is the server-loadable way into the app — the site's Sign in, and where a
      // login with no `next` lands.
      { path: '/app', element: <RootRedirect /> },
      { path: '/timeline', element: <TenantRedirect to="timeline" /> },
      { path: '/shareouts/*', element: <TenantRedirect to="shareouts" /> },
      { path: '/walkthroughs', element: <TenantRedirect to="walkthroughs" /> },
      { path: '/storyboards', element: <TenantRedirect to="storyboards" /> },
      { path: '/huddles/*', element: <TenantRedirect to="huddles" /> },
      { path: '/agents/*', element: <TenantRedirect to="agents" /> },
      { path: '/ddd/*', element: <TenantRedirect to="ddd" /> },
      { path: '/ddd-plans', element: <Navigate to="/" replace /> },
      { path: '/reviews', element: <Navigate to="/" replace /> },
      // The Insights feed was retired (superseded by agent tasks/items); old
      // bookmarks land on the home page rather than the not-found screen.
      { path: '/insights', element: <Navigate to="/" replace /> },
      // Same for the retired workbench Projects page (it was the workspace index).
      { path: '/projects', element: <Navigate to="/" replace /> },

      // Catch-all (LAST): an unmatched path is a bad URL OR a browser still on
      // a pre-deploy bundle (PWA precache) whose router lacks a route this
      // deploy added. NotFound reloads once to self-heal the latter, then shows
      // a real 404 — so a new route never surfaces as the RouteErrorBoundary.
      { path: '*', element: <NotFound /> },
    ],
  },
  // /listen — record a meeting on this phone for your laptop to transcribe. A phone
  // screen, so OUTSIDE AppLayout (no app chrome), but signed-in: AuthProvider sends a
  // signed-out phone to sign in. The server serves its shell to anyone so the page can
  // lift the pairing secret out of `#pair=` before that bounce (pairLink.ts).
  { path: '/listen', element: <ListenPage /> },
  // A voice note to an agent (the account menu's Voice assistant, from the app of that name):
  // the paired laptop reads it, then it opens a chat. Same phone screen as /listen.
  { path: '/listen/voice', element: <VoiceNotePage /> },
  // The browser extension's side panel (src/ext/): framed by the extension, chrome-less, and
  // reachable signed out so it can offer its own sign-in (a framed Google sign-in is refused).
  // The server serves it framable only by the allowed extension origins (apps/embedding/extension.py).
  { path: '/ext/panel', element: <ExtPanelPage /> },
  // Where the panel's sign-in tab lands; signed in like any page, never framed.
  { path: '/ext/signed-in', element: <ExtSignedInPage /> },
  // Public, chrome-less route — mounted OUTSIDE AppLayout so anonymous
  // visitors aren't bounced to login by the app shell's authed calls. Carries
  // its own light-themed `errorElement` (see `ShareRouteErrorBoundary`) so
  // `guarded()` below leaves it alone instead of hanging the dark, "back to
  // Canopy"-linking app boundary off a page anonymous visitors can't log
  // into.
  { path: '/w/:workspace/share/:token', element: <SessionSharePage />, errorElement: <ShareRouteErrorBoundary /> },
  // The clean, shareable DDD run RELEASE page — also mounted OUTSIDE AppLayout,
  // in a chrome-less PublicLayout, so a `?t=<share_token>` viewer with no Dimagi
  // login is served (the release API self-enforces token-or-member access). The
  // operator console at /w/:ws/ddd/:narrative/:runId is a different page.
  //
  // These three live under their workspace like every artifact, and there is
  // no flat /ddd-release/, /storyboard/ or /narrative/ : the server answers a flat link with a plain
  // 404 (config/views.py::flat_artifact_gone). Each page passes `ws` so the API
  // 404s a row from another workspace.
  {
    element: <PublicLayout />,
    errorElement: <ShareRouteErrorBoundary />,
    children: [
      { path: '/w/:workspace/ddd-release/:narrative/:runId', element: <DddReleasePage /> },
      // The shared ARC — several narratives as one link. Same public shape as
      // the release page above: the API self-enforces token-or-member access.
      { path: '/w/:workspace/storyboard/:slug', element: <StoryboardPage /> },
      // One narrative, scene by scene, for an outsider. `?b=<board>` carries the
      // storyboard whose token gates it — the narrative itself has no token.
      { path: '/w/:workspace/narrative/:slug', element: <NarrativeReviewPage /> },
      // A workspace app's PUBLIC pages (e.g. a careers page) — anyone, no login.
      // The public-apps API 404s unless the app is switched on AND made public.
      { path: '/w/:workspace/app/:appKey/l/:token', element: <LazySection><LinkAppPage /></LazySection> },
      { path: '/w/:workspace/app/:appKey/:page?', element: <LazySection><PublicAppPage /></LazySection> },
      // The public explainer — anyone, no login. Mounted here (not AppLayout)
      // for the same reason as its siblings above.
      { path: '/about', element: <AboutPage /> },
    ],
  },
]

export const router = createBrowserRouter(guarded(routeTable), {
  // "/" at root, "/canopy" as a labs tenant — keeps every route + <Link> under
  // the deployment's path prefix (from Vite's import.meta.env.BASE_URL).
  basename: import.meta.env.BASE_URL.replace(/\/$/, '') || '/',
})
