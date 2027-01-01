import type { RouteObject } from 'react-router-dom'
import {
  Navigate,
  UNSAFE_createBrowserHistory as createBrowserHistory,
  UNSAFE_createRouter as createRouter,
  UNSAFE_hydrationRouteProperties as hydrationRouteProperties,
  UNSAFE_mapRouteProperties as mapRouteProperties,
  useLocation,
  useParams,
} from 'react-router-dom'
import { teamHistory } from './lib/teamPaths'
import { useWorkspace } from './workspace/WorkspaceProvider'
import { FirstRunPage } from './pages/FirstRunPage'
import { AppLayout } from './components/AppLayout/AppLayout'
import { RouteErrorBoundary } from './components/RouteErrorBoundary'
import { NotFound } from './components/NotFound'
import { GuidePage } from './pages/GuidePage'
import { GetStartedPage } from './pages/GetStartedPage'
import { ShareRouteErrorBoundary } from './components/ShareRouteErrorBoundary'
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
import { RunnerFleetsPage } from './pages/topology/fleets/RunnerFleetsPage'
import { RunnerFleetPage } from './pages/topology/fleets/RunnerFleetPage'
import { RunnerFleetMachinePage } from './pages/topology/fleets/RunnerFleetMachinePage'
import { WorkspaceMembersPage } from './pages/WorkspaceMembersPage'
import { WorkspaceMemberTreePage } from './pages/WorkspaceMemberTreePage'
import { WorkspaceTeamsPage } from './pages/WorkspaceTeamsPage'
import { TeamPage } from './pages/TeamPage'
import { WorkspaceAccessRequestsPage } from './pages/WorkspaceAccessRequestsPage'
import { AccessRequestPage } from './pages/AccessRequestPage'
import { RunnerInvitationApprovePage } from './pages/RunnerInvitationApprovePage'
import { RunnerFleetTreeApprovePage } from './pages/RunnerFleetTreeApprovePage'
import { AllowAccessPage } from './pages/connections/AllowAccessPage'
import { ConnectedPage } from './pages/connections/ConnectedPage'
import { ConnectionPage, ShareConnectionRedirect } from './pages/connections/ConnectionPage'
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
import { WorkspaceUsagePage } from './pages/health/WorkspaceUsagePage'
import { PulsePage } from './pages/pulse/PulsePage'
import { SystemPulsePage } from './pages/pulse/SystemPulsePage'
import { MachinePage } from './pages/health/machines/MachinePage'
import { MachinesPage } from './pages/health/machines/MachinesPage'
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
import { AlertPage } from './pages/AlertPage'
import { ApprovalPage } from './pages/ApprovalPage'
import { TasksPage } from './pages/work/TasksPage'
import { TriagePage } from './pages/work/TriagePage'
import { ProjectOverviewRoute, ProjectPage } from './pages/work/ProjectPage'
import { ProjectSettingsTab } from './pages/work/ProjectSettingsTab'
import { ProjectIdeasTab, ProjectMeetingsTab, ProjectTasksTab, ProjectToolsTab, ProjectViewsTab } from './pages/work/ProjectTabs'
import { ProjectLearningTab } from './pages/work/ProjectLearning'
import { ProjectRefRedirect } from './pages/work/ProjectRefRedirect'
import { HomePage } from './pages/home/HomePage'
import { useAuth } from './auth/AuthProvider'
import { AgentWorkspacePage } from './pages/AgentWorkspacePage'
import { RunnerPage, RunnerTabRoute } from './pages/runner/RunnerPage'
import { RunnerRedirect } from './pages/runner/RunnerRedirect'
import { VaultPage } from './pages/vault/VaultPage'
import { ConfirmVaultKeyPage } from './pages/vault/ConfirmVaultKeyPage'
import SessionSharePage from './pages/SessionSharePage'
import DddReleasePage from './pages/DddReleasePage'
import StoryboardPage from './pages/StoryboardPage'
import StoryboardsPage from './pages/StoryboardsPage'
import NarrativeReviewPage from './pages/NarrativeReviewPage'
import { PublicLayout } from './components/PublicLayout'
import { AboutPage } from './pages/AboutPage'
import { AboutBrainPage } from './pages/AboutBrainPage'
import SupervisorPage from '@/pages/SupervisorPage'
import { InvestigationPage } from '@/pages/InvestigationPage'
import { ProductPage } from '@/pages/products/ProductPage'
import { BrainPage } from '@/pages/BrainPage'
import ActivityPage from '@/pages/ActivityPage'
import SchedulesPage from './pages/SchedulesPage'
import { scopedPath } from './lib/scopedLinks'
import { agentRouteChildren } from './pages/agents/agentRoutes'
import { lazySection, LazySection } from './components/LazySection'

// Agent Workspace sections are lazy-loaded — each owns its data fetch and only
// the active section's bundle is pulled in.
const DynamicViewsPage = lazySection(() => import('./pages/DynamicViewsPage'))
const RecipesPage = lazySection(() => import('./pages/recipes/RecipesPage'))
const RecipePage = lazySection(() => import('./pages/recipes/RecipePage'))
const RecipeRunPage = lazySection(() => import('./pages/recipes/RecipeRunPage'))
const RecipeSharePage = lazySection(() => import('./pages/recipes/RecipeSharePage'))
const DynamicViewPage = lazySection(() => import('./pages/DynamicViewPage'))
const WorkspaceAppsPage = lazySection(() => import('./pages/WorkspaceAppsPage'))
const WorkspaceAppPage = lazySection(() => import('./pages/WorkspaceAppPage'))
const WorkspaceAppCustomizePage = lazySection(() => import('./pages/WorkspaceAppCustomizePage'))
const WorkspaceAppEmailPage = lazySection(() => import('./pages/WorkspaceAppEmailPage'))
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

// Your sessions: the tree beside the open chat. Lazy — it pulls in the canopy-ui/chat
// kit (WebSocket hook + presentational tree) and react-markdown only when opened.
const IdePage = lazySection(() =>
  import('./pages/ide/IdePage').then((m) => ({ default: m.IdePage })),
)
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

// Bare "/" → Home, or the one app a person is in when that is all they are in (the
// server decides: `MeOut.landing`, apps/workspaces/services.py::app_landing).
export function RootRedirect() {
  const { active, loading } = useWorkspace()
  const landing = useAuth().user?.landing
  if (landing) return <Navigate to={landing} replace />
  if (loading) return null
  if (!active) return <FirstRunPage />
  return <Navigate to="/home" replace />
}

// /home → Home, or, like "/", the one app a person is in when that is all they are in.
export function HomeRoute() {
  const landing = useAuth().user?.landing
  if (landing) return <Navigate to={landing} replace />
  return <HomePage />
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

// /w/:workspace/sessions(/:id), and its older name /chat(/:id) → /ide(/:id), where every
// session opens. Query and hash kept: `?agent=` narrows the list to one agent.
export function SessionsRedirect() {
  const { id } = useParams()
  const { search, hash } = useLocation()
  return <Navigate to={`${id ? `/ide/${encodeURIComponent(id)}` : '/ide'}${search}${hash}`} replace />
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
// A route whose page only redirects (and may wait on a fetch first, as TenantRedirect does
// for the workspace list) is never a page view: the page it lands on is (lib/uiAnalytics.ts).
const REDIRECT = { analytics: 'redirect' } as const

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
      // /pulse — every organisation's pulse, totals only (superusers; global, not a workspace's).
      { path: '/pulse', element: <SystemPulsePage /> },
      // What is waiting on you, across every workspace — the app's front page.
      { path: '/home', element: <HomeRoute /> },
      // What the runner's menu bar opens: it knows no workspace.
      { path: '/apps', handle: REDIRECT, element: <TenantRedirect to="apps?tab=personal" /> },
      { path: '/supervisor', element: <SupervisorPage /> },
      // The app's "Settings…": its runner's page, before it knows the workspace.
      { path: '/runners/:runnerId', handle: REDIRECT, element: <RunnerRedirect /> },
      { path: '/runners/:runnerId/:tab', handle: REDIRECT, element: <RunnerRedirect /> },
      { path: '/ide', element: <LazySection><IdePage /></LazySection> },
      { path: '/ide/:id', element: <LazySection><IdePage /></LazySection> },
      { path: '/schedules', element: <SchedulesPage /> },
      { path: '/activity', element: <ActivityPage /> },
      // The brain is a workspace's page now (/w/:workspace/brain); the old flat link lands on the active workspace's.
      { path: '/brain', handle: REDIRECT, element: <TenantRedirect to="brain" /> },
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
      // /alerts/:alertId — one alert and its buttons: where a question sent to a person opens. Root:
      // it is addressed to them, whichever workspace it is about.
      { path: '/alerts/:alertId', element: <AlertPage /> },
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
          { path: 'teams', element: <WorkspaceTeamsPage /> },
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
          { path: 'topology/fleets', element: <RunnerFleetsPage /> },
          { path: 'topology/fleets/:fleetId', element: <RunnerFleetPage /> },
          { path: 'topology/fleets/:fleetId/machines/:instanceId', element: <RunnerFleetMachinePage /> },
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
      // One team: its people, agents and the machines they run on (apps/agents/api_team.py).
      { path: '/w/:workspace/team', element: <TeamPage /> },
      { path: '/w/:workspace/timeline', element: <TimelinePage /> },
      // Where the OAuth callback lands: "Connected as …", then who may use it (one passkey touch).
      { path: '/w/:workspace/connections/:id/connected', element: <ConnectedPage /> },
      // A connection's one page: who it is shared with, and what only a connection has.
      { path: '/w/:workspace/connections/:id', element: <ConnectionPage /> },
      // Its old sharing address, which emailed links still carry.
      { path: '/w/:workspace/connections/:id/share', element: <ShareConnectionRedirect /> },
      // Allow your own Salesforce for your screens and apps here, for a length you choose.
      { path: '/w/:workspace/connections/:provider/allow', element: <AllowAccessPage /> },
      // The approve link up.sh prints for a new cloud box (one passkey touch).
      { path: '/w/:workspace/runner-invitations/:invitationId', element: <RunnerInvitationApprovePage /> },
      // The approve link `fleet.sh up --runners` prints for a person of another workspace tree.
      { path: '/w/:workspace/runner-fleet-trees/:treeId', element: <RunnerFleetTreeApprovePage /> },
      // A host site asking you to approve one action with your passkey: the
      // `approve_url` it sends you to (apps/host_grants/sign_offs_api.py).
      { path: '/w/:workspace/sign-offs/:signOffId', element: <SignOffPage /> },
      // Is everything in this workspace tree set up right, and how is it used.
      { path: '/w/:workspace/health', element: <WorkspaceHealthPage /> },
      { path: '/w/:workspace/machines', element: <MachinesPage /> },
      { path: '/w/:workspace/machines/:key', element: <MachinePage /> },
      { path: '/w/:workspace/analytics', element: <WorkspaceAnalyticsPage /> },
      { path: '/w/:workspace/usage', element: <WorkspaceUsagePage /> },
      { path: '/w/:workspace/pulse', element: <PulsePage /> },
      { path: '/w/:workspace/products/:slug', element: <ProductPage /> },
      { path: '/w/:workspace/products/:slug/learning', element: <ProductPage tab="learning" /> },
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
      // One-off AI work made repeatable (apps/recipes): its versions and scored runs.
      { path: '/w/:workspace/recipes', element: <LazySection><RecipesPage /></LazySection> },
      { path: '/w/:workspace/recipes/:slug', element: <LazySection><RecipePage /></LazySection> },
      { path: '/w/:workspace/recipes/:slug/runs/:extId', element: <LazySection><RecipeRunPage /></LazySection> },
      // Self-contained apps the workspace runs (apps/workspace_apps), drawn in the same sandbox.
      { path: '/w/:workspace/apps', element: <LazySection><WorkspaceAppsPage /></LazySection> },
      { path: '/w/:workspace/apps/store', element: <LazySection><WorkspaceAppStoreDetailPage /></LazySection> },
      // Apps a person installs for themselves, the page's Personal tab (apps/local_apps).
      { path: '/w/:workspace/meetings', element: <LazySection><MeetingsPage /></LazySection> },
      { path: '/w/:workspace/meetings/:id', element: <LazySection><MeetingDetailPage /></LazySection> },
      { path: '/w/:workspace/apps/personal/review/:id', element: <LazySection><LocalAppReviewPage /></LazySection> },
      { path: '/w/:workspace/apps/personal/:key', element: <LazySection><LocalAppDetailPage /></LazySection> },
      { path: '/w/:workspace/apps/:appKey/customize', element: <LazySection><WorkspaceAppCustomizePage /></LazySection> },
      { path: '/w/:workspace/apps/:appKey/customize/email', element: <LazySection><WorkspaceAppEmailPage /></LazySection> },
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
      // Its tabs are static paths, which outrank `:agent/:ref` below.
      {
        path: '/w/:workspace/projects/:handle',
        element: <ProjectPage />,
        children: [
          { index: true, element: <ProjectOverviewRoute /> },
          { path: 'tasks', element: <ProjectTasksTab /> },
          { path: 'learning', element: <ProjectLearningTab /> },
          { path: 'views', element: <ProjectViewsTab /> },
          { path: 'ideas', element: <ProjectIdeasTab /> },
          { path: 'meetings', element: <ProjectMeetingsTab /> },
          { path: 'tools', element: <ProjectToolsTab /> },
          { path: 'settings', element: <ProjectSettingsTab /> },
        ],
      },
      // A knowledge base's sources and its owner's review of a Drive source. Static
      // `kb` outranks `:agent/:ref`.
      { path: '/w/:workspace/projects/:handle/kb', element: <KnowledgeBasePage /> },
      { path: '/w/:workspace/projects/:agent/:ref', handle: REDIRECT, element: <ProjectPageRedirect /> },
      { path: '/w/:workspace/projects/:agent/:ref/people/:person', handle: REDIRECT, element: <ProjectPageRedirect /> },
      { path: '/w/:workspace/schedules', element: <SchedulesPage /> },
      // One failure investigation, in words: the session's delayed marker,
      // the Supervisor's failure alert and a stuck-message email open it.
      { path: '/w/:workspace/investigations/:id', element: <InvestigationPage /> },
      // A session's workspace address: Slack threads, pushes, mail and join links carry it.
      { path: '/w/:workspace/sessions', handle: REDIRECT, element: <SessionsRedirect /> },
      { path: '/w/:workspace/sessions/:id', handle: REDIRECT, element: <SessionsRedirect /> },
      { path: '/w/:workspace/chat', handle: REDIRECT, element: <SessionsRedirect /> },
      { path: '/w/:workspace/chat/:id', handle: REDIRECT, element: <SessionsRedirect /> },
      { path: '/w/:workspace/activity', element: <ActivityPage /> },
      // A team of agents syncing in rounds (canopy `huddle`), derived from turns.
      { path: '/w/:workspace/huddles', element: <LazySection><HuddlesPage /></LazySection> },
      { path: '/w/:workspace/huddles/:id', element: <LazySection><HuddlePage /></LazySection> },
      // A work group's old page: work groups became project check-ins, so it
      // forwards to the project the group became (apps/huddles/checkins.py).
      { path: '/w/:workspace/huddles/groups/:slug', handle: REDIRECT, element: <LazySection><LegacyGroupRedirect /></LazySection> },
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
      // A person whose vault key changed: confirm it, and grant every vault they wait in at once.
      { path: '/w/:workspace/people/:userId/confirm-vault-key', element: <ConfirmVaultKeyPage /> },
      { path: '/w/:workspace/threads/:id', element: <LazySection><ThreadPage /></LazySection> },
      {
        path: '/w/:workspace/agents/:slug',
        element: <AgentWorkspacePage />,
        children: agentRouteChildren,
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
      { path: '/', handle: REDIRECT, element: <RootRedirect /> },
      // The public site owns a full page load of `/` (config/public_site.py); `/app`
      // is the server-loadable way into the app — the site's Sign in, and where a
      // login with no `next` lands.
      { path: '/app', handle: REDIRECT, element: <RootRedirect /> },
      { path: '/timeline', handle: REDIRECT, element: <TenantRedirect to="timeline" /> },
      { path: '/shareouts/*', handle: REDIRECT, element: <TenantRedirect to="shareouts" /> },
      { path: '/walkthroughs', handle: REDIRECT, element: <TenantRedirect to="walkthroughs" /> },
      { path: '/storyboards', handle: REDIRECT, element: <TenantRedirect to="storyboards" /> },
      { path: '/huddles/*', handle: REDIRECT, element: <TenantRedirect to="huddles" /> },
      { path: '/agents/*', handle: REDIRECT, element: <TenantRedirect to="agents" /> },
      { path: '/ddd/*', handle: REDIRECT, element: <TenantRedirect to="ddd" /> },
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
      // One recipe run shared by link: the token is the path; the API returns no session or prompt.
      { path: '/w/:workspace/recipe-share/:token', element: <LazySection><RecipeSharePage /></LazySection> },
      // A workspace app's PUBLIC pages (e.g. a careers page) — anyone, no login.
      // The public-apps API 404s unless the app is switched on AND made public.
      { path: '/w/:workspace/app/:appKey/l/:token', element: <LazySection><LinkAppPage /></LazySection> },
      { path: '/w/:workspace/app/:appKey/:page?', element: <LazySection><PublicAppPage /></LazySection> },
      // The public explainer — anyone, no login. Mounted here (not AppLayout)
      // for the same reason as its siblings above.
      { path: '/about', element: <AboutPage /> },
      { path: '/about/brain', element: <AboutBrainPage /> },
    ],
  },
]

// "/" at root, "/canopy" as a labs tenant — keeps every route + <Link> under
// the deployment's path prefix (from Vite's import.meta.env.BASE_URL).
const basename = import.meta.env.BASE_URL.replace(/\/$/, '') || '/'

// createBrowserRouter, with the browser history wrapped so a team's pages show
// at `/w/<workspace>/teams/<key>/…` while every route still reads the team's
// slug as `:workspace` (lib/teamPaths.ts).
export const router = createRouter({
  basename,
  history: teamHistory(createBrowserHistory(), basename),
  routes: guarded(routeTable),
  mapRouteProperties,
  hydrationRouteProperties,
}).initialize()
