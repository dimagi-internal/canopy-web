/**
 * One descriptor per documented surface: the registry of pages, as DATA.
 *
 * The page itself says what it shows and does; a descriptor holds only what a
 * reader cannot see from the page: where the page lives (`home`, `group`,
 * `flat`), its name, and when to open it (`use`). Never restate a page's
 * contents, its labels or who may change what (a role gate is code on the page
 * and the server): prose that restates them drifts.
 *
 * Data, not prose in a wiki, because tests read it and the guide renders it.
 * guide/coverage.test.ts asserts this file covers every route and names no
 * route that does not exist; guide/surfaces.test.ts keeps `use` to one line
 * free of role gates and page contents.
 *
 * Everything else that sorts pages reads it from here: the guide's grouping
 * (`group`, `home`), the workspace switcher's fallback (`home`) and the tenancy
 * test (`flat`). A route that is not a page (a redirect, a catch-all) is in
 * coverage.ts's NOT_PAGES instead, with its own reason.
 *
 * `path` MUST match the route path in router.tsx character for character.
 *
 * Quote a UI label or control name you mention in double quotes (“Keep a copy
 * in canopy”): labels.test.tsx fails unless the described page's source
 * contains it. Unquoted words are description and are not checked.
 */
export interface SurfaceDescriptor {
  /** Exactly the route path from routeTable. */
  path: string
  /** The page a reader reaches this one from, when no menu links it: the guide
   *  files it under that page's menu, and the workspace switcher lands there
   *  when this page's section has no page of its own. */
  home?: string
  /** The guide's heading for a page in no menu at all. Wins over the menus. */
  group?: string
  /** Why this page lives outside /w/:workspace — required there, and only there
   *  (routeTenancy.test.ts). */
  flat?: string
  title: string
  /** When to open this page, one sentence: the situation, not the contents and
   *  not who may change what. */
  use: string
}

export const SURFACES: SurfaceDescriptor[] = [
  // --- Personal / global (not tenant-scoped) ---
  {
    path: '/system',
    flat: 'personal/global: the plugin catalog, read from the canopy plugin — no tenant rows',
    title: 'System',
    use: 'When you want to know what skills, agents and commands canopy can give an agent.',
  },
  {
    path: '/guide',
    flat: 'personal/global: the self-documenting route registry',
    title: 'Guide',
    use: 'When you are looking for the page that does something.',
  },
  {
    path: '/get-started',
    flat: 'personal/global: the public getting-started guide (personalised when signed in)',
    title: 'Get started',
    use: 'Your first stop with canopy agents; it works before you have an account.',
  },
  {
    path: '/sessions',
    flat: 'personal/global: YOUR shared transcripts, across your workspaces',
    title: 'Shared transcripts',
    use: 'When you want to hand someone a transcript, or manage the ones you already shared.',
  },
  {
    path: '/people/me',
    home: '/settings',
    flat: 'personal/global: what agents know about you, the subject',
    title: 'Your memory',
    use: 'When you want to see or control what agents know about you.',
  },
  {
    path: '/people/:personId/page',
    group: 'A memory page shared with an agent',
    flat: 'personal/global: a person\'s own memory page, read-only, for an agent they let see it',
    title: 'Someone’s memory page',
    use: 'When a person has let your agent see their memory page.',
  },
  {
    path: '/pulse',
    group: 'Running canopy (superusers)',
    flat: 'global: every organisation side by side, totals only, so no one workspace owns it (superusers)',
    title: 'Every organisation’s pulse',
    use: 'When you run canopy itself and want to know whether it is getting better for every organisation on it.',
  },
  {
    path: '/hcp-clients',
    group: 'The HCP service (administrators)',
    flat: 'global: the HCP service\'s client registry spans every person, not a workspace (superusers)',
    title: 'HCP service clients',
    use: 'When an application outside canopy needs approval to ask people for access to their memory.',
  },
  {
    path: '/aws-keys',
    group: 'AWS access for agents (administrators)',
    flat: 'global: the labs AWS roles every workspace\'s agents use are one account\'s, not a workspace\'s (superusers)',
    title: 'Sealed AWS keys',
    use: 'When you set up or replace the key a labs AWS role is reached with, so canopy-web only carries it sealed.',
  },
  {
    path: '/home',
    flat: 'personal/global: what is waiting on you across every workspace you are in — read once per organisation and shown side by side',
    title: 'Home',
    use: 'Your front page: your sessions and what is waiting on you, across every workspace.',
  },
  {
    path: '/supervisor',
    flat: 'personal/global: the cross-fleet Waiting on you — the fleet spans workspaces',
    title: 'Supervisor',
    use: 'When you own agents and want the whole fleet at a glance, on a phone or the menu bar.',
  },
  {
    path: '/ide',
    flat: 'personal/global: your sessions across every workspace and runner',
    title: 'Sessions',
    use: 'When you want to pick up any of your sessions, from any device, or start one.',
  },
  {
    path: '/ide/:id',
    flat: 'personal/global: one session open beside the list; the session itself names its workspace',
    title: 'One session',
    use: 'When you talk with an agent.',
  },
  {
    path: '/schedules',
    home: '/home',
    flat: 'personal/global: every schedule across your workspaces (tenant twin: /w/:workspace/schedules)',
    title: 'Schedules (all workspaces)',
    use: 'When you want to see what recurring agent work will run, across your workspaces.',
  },
  {
    path: '/activity',
    home: '/home',
    flat: 'personal/global: every run across your workspaces (tenant twin: /w/:workspace/activity)',
    title: 'Activity (all workspaces)',
    use: 'When you want to check whether a triggered run actually happened, across your workspaces.',
  },
  {
    path: '/settings',
    flat: 'personal/global: your own account, the same in every workspace',
    title: 'Settings',
    use: 'When you want to change something about you, the same in every workspace.',
  },
  {
    path: '/settings/:section',
    home: '/settings',
    flat: 'personal/global: one section of your settings',
    title: 'Settings — one section',
    use: 'When a link names one section of your settings.',
  },
  {
    path: '/new-workspace',
    group: 'Your first workspace',
    flat: 'pre-tenant: the create-a-workspace form',
    title: 'Create a workspace',
    use: 'When you have no workspace yet, or want another.',
  },

  // --- Public viewers (under their workspace; self-enforce visibility) ---
  {
    path: '/w/:workspace/walkthrough/:id',
    home: '/w/:workspace/walkthroughs',
    group: 'Shared by link',
    title: 'Walkthrough viewer',
    use: 'When someone sent you a link to a recorded demo.',
  },
  {
    path: '/w/:workspace/connections/:id/connected',
    home: '/w/:workspace/settings/connections',
    title: 'Connected',
    use: 'Where a sign-in to Salesforce, Google or Descript lands.',
  },
  {
    path: '/w/:workspace/connections/:id',
    home: '/w/:workspace/settings/connections',
    title: 'A connector',
    use: 'When you want to see or change which teams, agents and computers use a connector you set up.',
  },
  {
    path: '/w/:workspace/connections/:provider/allow',
    home: '/w/:workspace/settings/connections',
    title: 'Allow an account for a while',
    use: 'When a page or app asks you to allow your Salesforce for it and you choose for how long.',
  },
  {
    path: '/w/:workspace/review/:id',
    home: '/w/:workspace/agents',
    group: 'Shared by link',
    title: 'Review link (forwards to the storyboard)',
    use: 'When someone sent you a link to a narrative review.',
  },
  {
    path: '/beta-requests',
    group: 'Requests for access to Canopy',
    flat: 'personal/global: requests for access to Canopy itself name no workspace',
    title: 'Requests for access to Canopy',
    use: 'When you receive requests for access to canopy and want to see them all.',
  },
  {
    path: '/beta-requests/:requestId',
    group: 'Requests for access to Canopy',
    flat: 'personal/global: one request for access to Canopy itself',
    title: 'Request for access to Canopy',
    use: 'When the notification email links you to one request for access.',
  },
  {
    path: '/invite/:token',
    group: 'Shared by link',
    flat: 'pre-tenant: an invitee has no membership yet, so there is no tenant to scope it under',
    title: 'Accept invite',
    use: 'When you were invited to a workspace and have the link.',
  },
  {
    path: '/pair/:code',
    group: 'Approving a new runner',
    flat: 'pre-tenant: a runner pairing has no workspace until the person approving it picks one',
    title: 'Pair a computer as your runner',
    use: 'Right after installing Canopy Runner, which opens this page.',
  },
  {
    path: '/listen',
    group: 'Recording a meeting from your phone',
    flat: 'personal/global: your phone and your own laptop, in no workspace',
    title: 'Canopy Listen',
    use: 'When you want to record a meeting on your phone or in a browser and have your own laptop transcribe it.',
  },
  {
    path: '/listen/voice',
    group: 'Recording a meeting from your phone',
    flat: 'personal/global: your phone and your own laptop; the agent named in the address says where the chat lands',
    title: 'Voice assistant: a voice note to an agent',
    use: 'When you want to start a chat with an agent by talking to your phone; your laptop reads it.',
  },
  {
    path: '/ext/panel',
    group: 'The browser extension',
    flat: 'personal/global: the browser extension\'s side panel lists your apps for a tab across every workspace you are in',
    title: 'Canopy side panel',
    use: 'Opened by the Dimagi Canopy browser extension beside a tab, to use or pick one of your apps there.',
  },
  {
    path: '/ext/signed-in',
    group: 'The browser extension',
    flat: 'personal/global: the end of the side panel\'s sign-in, in no workspace',
    title: 'Signed in from the side panel',
    use: 'Where signing in from the browser extension\'s side panel lands, before you go back to the panel.',
  },
  {
    path: '/approvals/:approvalId',
    group: 'Letting an agent act as you',
    flat: 'personal/global: a request addressed to YOU alone (an agent asking to act as you), from any workspace, yours or not',
    title: 'Approval request for you',
    use: 'When an agent in a run you started asks to use canopy as you.',
  },
  {
    path: '/alerts/:alertId',
    home: '/home',
    flat: 'personal/global: one alert addressed to YOU, opened from an email or push; the alert itself names its workspace',
    title: 'Alert',
    use: 'When a push or email asks you to answer one alert.',
  },
  {
    path: '/confirm/page-permission/:grantId',
    group: 'Letting an agent act as you',
    flat: 'personal/global: a permission to act as YOU, on a page of any site you use',
    title: 'Confirm a page’s act-as-you permission',
    use: 'When a page panel sends you to the browser to confirm the agent’s access.',
  },

  // --- Tenant-scoped surfaces under /w/:workspace ---
  {
    path: '/w/:workspace/settings',
    title: 'Workspace settings',
    use: 'When you want to configure the workspace.',
  },
  {
    path: '/w/:workspace/settings/members',
    title: 'Members',
    use: 'When you want to see who is in the workspace or invite someone.',
  },
  {
    path: '/w/:workspace/settings/member-tree',
    home: '/w/:workspace/settings/members',
    title: 'Members across workspaces',
    use: 'When you want everyone across this workspace and the ones below it in one table.',
  },
  {
    path: '/w/:workspace/settings/teams',
    title: 'Teams',
    use: 'When a few people and agents need a space nobody else can see into.',
  },
  {
    path: '/w/:workspace/team',
    home: '/w/:workspace/settings/teams',
    title: 'A team',
    use: 'When you want who is in a team and the machines its agents run on.',
  },
  {
    path: '/w/:workspace/members/:userId',
    home: '/w/:workspace/settings/members',
    title: 'A member',
    use: 'When you want one member of the workspace.',
  },
  {
    path: '/w/:workspace/settings/access-requests',
    title: 'Access requests',
    use: 'When people have asked to be invited to the workspace.',
  },
  {
    path: '/w/:workspace/settings/access-requests/:requestId',
    title: 'Access request',
    use: 'When the notification email links you to one request to join.',
  },
  {
    path: '/w/:workspace/runner-invitations/:invitationId',
    home: '/w/:workspace/agents',
    group: 'Approving a new runner',
    title: 'Approve a new cloud runner',
    use: 'When a new cloud box or runner fleet asks to pair and its setup script gave you this link.',
  },
  {
    path: '/w/:workspace/runner-fleet-trees/:treeId',
    home: '/w/:workspace/agents',
    group: 'Approving a new runner',
    title: 'Approve a runner fleet for this workspace',
    use: 'When someone offers their runner fleet to a workspace tree you administer and sent you this link.',
  },
  {
    path: '/w/:workspace/sign-offs/:signOffId',
    home: '/w/:workspace/agents',
    group: 'Approving a site sign-off',
    title: 'Approve a site sign-off',
    use: 'When a host site asks you to approve an action.',
  },
  {
    path: '/w/:workspace/settings/host-sites',
    title: 'Host sites',
    use: 'When you connect a website to canopy, to put this workspace\'s agents on it.',
  },
  {
    path: '/w/:workspace/settings/connections',
    title: 'Connectors',
    use: 'When you set up how the workspace connects Salesforce, Google and Descript.',
  },
  {
    path: '/w/:workspace/settings/secrets',
    title: 'Secrets',
    use: 'When you want to know where this workspace keeps its secrets.',
  },
  {
    path: '/w/:workspace/settings/retention',
    title: 'Retention',
    use: 'When you decide how long conversation content is kept.',
  },
  {
    path: '/w/:workspace/settings/tasks',
    title: 'Task settings',
    use: 'When you want the workspace\'s tasks to read differently.',
  },
  {
    path: '/w/:workspace/settings/admission-rules',
    title: 'Admission rules',
    use: 'When you decide which runs are refused before they start, or which act on their own.',
  },
  {
    path: '/w/:workspace/settings/roles',
    title: 'Agent roles',
    use: 'When you decide what people may do with the workspace\'s agents.',
  },
  {
    path: '/w/:workspace/settings/inbound',
    title: 'Inbound email push',
    use: 'When you set up email that wakes an agent.',
  },
  {
    path: '/w/:workspace/settings/email',
    title: 'Email',
    use: 'When you bring your own domain\'s email to canopy.',
  },
  {
    path: '/w/:workspace/health',
    title: 'Health',
    use: 'When something seems off and you want to know what is not set up right.',
  },
  {
    path: '/w/:workspace/pulse',
    title: 'Pulse',
    use: 'When you want to see, in one glance, whether Canopy is getting better or worse for this workspace.',
  },
  {
    path: '/w/:workspace/products/:slug',
    home: '/w/:workspace/pulse',
    title: 'A product’s problems',
    use: 'When you want to know what is going wrong in a product, who has it, and whether canopy hears from it at all.',
  },
  {
    path: '/w/:workspace/products/:slug/learning',
    home: '/w/:workspace/pulse',
    title: 'What was learned about a product',
    use: 'When you want what Canopy Brain found has to change in a product, part by part.',
  },
  {
    path: '/w/:workspace/machines',
    home: '/w/:workspace/health',
    title: 'Machines',
    use: 'When you want to know how the cloud machines are doing and which runs are heavy on them.',
  },
  {
    path: '/w/:workspace/machines/:key',
    home: '/w/:workspace/health',
    title: 'A machine',
    use: 'When you want to see what ran on one machine and what each run held.',
  },
  {
    path: '/w/:workspace/analytics',
    home: '/w/:workspace/health',
    title: 'Analytics',
    use: 'When you want to know how the workspace is used.',
  },
  {
    path: '/w/:workspace/usage',
    home: '/w/:workspace/health',
    title: 'Usage',
    use: 'When you want to know who used how many tokens, and what that costs at list price.',
  },
  {
    path: '/w/:workspace/brain',
    home: '/w/:workspace/health',
    title: 'Learning',
    use: 'When you want to know what canopy learning holds for this workspace and what its runs found.',
  },
  {
    path: '/w/:workspace/network',
    home: '/w/:workspace/health',
    title: 'Network',
    use: 'When you want to see who works with whom, and how people, agents, sessions and projects relate.',
  },
  {
    path: '/w/:workspace/settings/topology',
    title: 'Fleet map',
    use: 'When you want the fleet as one picture.',
  },
  {
    path: '/w/:workspace/settings/topology/runners',
    title: 'Runner topology',
    use: 'When you want to know which runner each agent\'s runs land on.',
  },
  {
    path: '/w/:workspace/settings/topology/fleets',
    title: 'Runner fleets',
    use: 'When you want to see the cloud machines you run, or change how they are replaced.',
  },
  {
    path: '/w/:workspace/settings/topology/fleets/:fleetId',
    title: 'Runner fleet',
    use: 'When you want to replace a machine, or see how the last replacements went.',
  },
  {
    path: '/w/:workspace/settings/topology/fleets/:fleetId/machines/:instanceId',
    title: 'Fleet machine',
    use: 'When a machine is being replaced and you want to know what it still waits for.',
  },
  {
    path: '/w/:workspace/runners/:runnerId',
    home: '/w/:workspace/settings/topology/runners',
    title: 'Runner',
    use: 'When you want one runner and everything you can do with it.',
  },
  {
    path: '/w/:workspace/runners/:runnerId/:tab',
    home: '/w/:workspace/settings/topology/runners',
    title: 'Runner tab',
    use: 'When a link names one tab of a runner.',
  },
  {
    path: '/w/:workspace/vaults/:vaultId',
    home: '/w/:workspace/settings/secrets',
    title: 'Vault',
    use: 'When you want one workspace vault.',
  },
  {
    path: '/w/:workspace/vaults/:vaultId/:tab',
    home: '/w/:workspace/settings/secrets',
    title: 'Vault section',
    use: 'When a link opens one section of a vault.',
  },
  {
    path: '/w/:workspace/people/:userId/confirm-vault-key',
    home: '/w/:workspace/settings/secrets',
    title: 'Confirm a new vault key',
    use: 'When someone made a new vault key and waits for it to be confirmed as really theirs.',
  },
  {
    path: '/w/:workspace/settings/topology/agents',
    title: 'Agent topology',
    use: 'When you want to know which agent can send which other agent work.',
  },
  {
    path: '/w/:workspace/settings/slack',
    title: 'Slack',
    use: 'When you connect the workspace to Slack.',
  },
  {
    path: '/w/:workspace/timeline',
    title: 'Timeline',
    use: 'When you want to follow what happened across the workspace.',
  },
  {
    path: '/w/:workspace/shareouts',
    title: 'Shareouts',
    use: 'When you want to catch up on what the team shipped.',
  },
  {
    path: '/w/:workspace/shareouts/:period',
    title: 'Shareout (one period)',
    use: 'When someone links you to one period\'s briefing.',
  },
  {
    path: '/w/:workspace/walkthroughs',
    title: 'Walkthroughs',
    use: 'When you are looking for a recorded demo.',
  },
  {
    path: '/w/:workspace/storyboards',
    title: 'Storyboards',
    use: 'When you are looking for a set of demos shared as one link.',
  },
  {
    path: '/w/:workspace/views',
    title: 'Views',
    use: 'When you want the screens generated for the workspace.',
  },
  {
    path: '/w/:workspace/recipes',
    title: 'Recipes',
    use: 'When you want to see how a piece of repeatable AI work has been iterated, or run it again.',
  },
  {
    path: '/w/:workspace/recipes/:slug',
    home: '/w/:workspace/recipes',
    title: 'Recipe',
    use: 'When you want one recipe\'s runs, how its numbers moved, and what each version changed.',
  },
  {
    path: '/w/:workspace/recipes/:slug/runs/:extId',
    home: '/w/:workspace/recipes',
    title: 'Recipe run',
    use: 'When you want to see what one run of a recipe was given, did and produced, or start the next one from it.',
  },
  {
    path: '/w/:workspace/apps',
    title: 'Apps',
    use: 'When you want the workspace\'s apps, or the ones that are yours.',
  },
  {
    path: '/w/:workspace/apps/store',
    home: '/w/:workspace/apps',
    title: 'App in the store',
    use: 'When you are deciding whether to install an app from the catalog.',
  },
  {
    path: '/w/:workspace/meetings',
    title: 'Meetings',
    use: 'When you want to find or add meeting notes.',
  },
  {
    path: '/w/:workspace/meetings/:id',
    home: '/w/:workspace/meetings',
    title: 'Meeting',
    use: 'When you want one meeting.',
  },
  {
    path: '/w/:workspace/apps/personal/:key',
    home: '/w/:workspace/apps',
    title: 'Personal app',
    use: 'When you are deciding whether to install an unreleased app for yourself, or already have.',
  },
  {
    path: '/w/:workspace/apps/personal/review/:id',
    home: '/w/:workspace/apps',
    title: 'Personal app submission',
    use: 'When you review a version submitted for the store, or submitted it.',
  },
  {
    path: '/w/:workspace/apps/:appKey/:page?',
    home: '/w/:workspace/apps',
    title: 'App',
    use: 'When you use an app the workspace runs.',
  },
  {
    path: '/w/:workspace/apps/:appKey/customize',
    home: '/w/:workspace/apps',
    title: 'Customize an app',
    use: 'When you want to change an installed app without a developer.',
  },
  {
    path: '/w/:workspace/apps/:appKey/customize/email',
    home: '/w/:workspace/apps',
    title: "An app's email",
    use: 'When an app writes to people: read and allow each message, release what is held, or stop it.',
  },
  {
    path: '/w/:workspace/app/:appKey/:page?',
    home: '/w/:workspace/apps',
    title: 'Public app page',
    use: 'When an app publishes a page for the public.',
  },
  {
    path: '/w/:workspace/app/:appKey/l/:token',
    home: '/w/:workspace/apps',
    title: 'Private app link',
    use: 'When an app emailed you a signed link to one record.',
  },
  {
    path: '/w/:workspace/views/:id',
    home: '/w/:workspace/views',
    title: 'View',
    use: 'When you want to open one generated screen.',
  },
  {
    path: '/w/:workspace/agents',
    title: 'Agents',
    use: 'When you want to see the workspace\'s agents.',
  },
  {
    path: '/w/:workspace/tasks',
    title: 'Tasks',
    use: 'When you want to see the work, yours or anyone\'s.',
  },
  {
    path: '/w/:workspace/mail',
    title: 'Mail',
    use: 'When you read or send mail from your address on the workspace\'s domain.',
  },
  {
    path: '/w/:workspace/tasks/:taskKey',
    home: '/w/:workspace/tasks',
    title: 'Task',
    use: 'When you want one task.',
  },
  {
    path: '/w/:workspace/approvals/:approvalId',
    home: '/w/:workspace/tasks',
    title: 'Approval request',
    use: 'When a push, message, email or alert asks you to approve something.',
  },
  {
    path: '/w/:workspace/triage',
    title: 'Triage',
    use: 'When you decide what agents suggested or people proposed.',
  },
  {
    path: '/w/:workspace/projects',
    title: 'Projects',
    use: 'When you want to see the workspace\'s projects.',
  },
  {
    path: '/w/:workspace/projects/:handle',
    home: '/w/:workspace/projects',
    title: 'Project',
    use: 'When you want one project.',
  },
  {
    path: '/w/:workspace/projects/:handle/tasks',
    home: '/w/:workspace/projects',
    title: 'Project tasks',
    use: 'When you want one project\'s tasks.',
  },
  {
    path: '/w/:workspace/projects/:handle/learning',
    home: '/w/:workspace/projects',
    title: 'Project learning',
    use: 'When you want what Canopy Brain found about one project, or to turn it on there.',
  },
  {
    path: '/w/:workspace/projects/:handle/views',
    home: '/w/:workspace/projects',
    title: 'Project views',
    use: 'When you want the screens made from one project\'s data.',
  },
  {
    path: '/w/:workspace/projects/:handle/ideas',
    home: '/w/:workspace/projects',
    title: 'Project ideas',
    use: 'When you want to see or add what people want one project to do.',
  },
  {
    path: '/w/:workspace/projects/:handle/meetings',
    home: '/w/:workspace/projects',
    title: 'Project meetings',
    use: 'When you want one project\'s meeting notes and check-ins.',
  },
  {
    path: '/w/:workspace/projects/:handle/tools',
    home: '/w/:workspace/projects',
    title: 'Project files and tools',
    use: 'When you want one project\'s skills, files, tools and vaults.',
  },
  {
    path: '/w/:workspace/projects/:handle/settings',
    home: '/w/:workspace/projects',
    title: 'Project settings',
    use: 'When you want to change what one project is, who is on it or who publishes.',
  },
  {
    path: '/w/:workspace/projects/:handle/kb',
    home: '/w/:workspace/projects',
    title: 'Knowledge',
    use: 'When you want to see where a project\'s knowledge comes from and how it changed.',
  },
  {
    path: '/w/:workspace/mcp',
    home: '/w/:workspace/projects',
    title: 'MCP servers',
    use: 'When you want to add a workspace project\'s tools as an MCP server.',
  },
  {
    path: '/w/:workspace/agents/new',
    title: 'New agent',
    use: 'When you create an agent.',
  },
  {
    path: '/w/:workspace/schedules',
    title: 'Schedules',
    use: 'When you want to see this workspace\'s recurring schedules.',
  },
  {
    path: '/w/:workspace/investigations/:id',
    home: '/w/:workspace/agents',
    title: 'One failure investigation',
    use: 'When a message of yours failed, or a problem was handed to you, and you want to know what to do.',
  },
  {
    path: '/w/:workspace/activity',
    title: 'Activity',
    use: 'When you want to check whether a triggered run in this workspace happened.',
  },
  {
    path: '/w/:workspace/huddles',
    title: 'Huddles',
    use: 'When you follow how the fleet works as a team.',
  },
  {
    path: '/w/:workspace/huddles/:id',
    title: 'Huddle',
    use: 'When you want one huddle.',
  },
  {
    path: '/w/:workspace/threads/:id',
    home: '/w/:workspace/huddles',
    title: 'Agent conversation',
    use: 'When you follow a conversation between agents.',
  },
  {
    path: '/w/:workspace/agents/:slug/overview',
    group: 'Agent workspace',
    title: 'Agent overview',
    use: 'Where an agent opens: when you meet an agent or want to ask it something.',
  },
  {
    path: '/w/:workspace/agents/:slug/projects',
    group: 'Agent workspace',
    title: 'Agent projects',
    use: 'When you want the projects this agent leads or works on.',
  },
  {
    path: '/w/:workspace/agents/:slug/projects/:ref',
    group: 'Agent workspace',
    title: 'Project (agent link)',
    use: 'When an old or agent-board link names a project.',
  },
  {
    path: '/w/:workspace/agents/:slug/projects/:ref/people/:person',
    group: 'Agent workspace',
    title: 'Contributor page',
    use: 'When you want one person\'s page on one project.',
  },
  {
    path: '/w/:workspace/agents/:slug/tasks',
    group: 'Agent workspace',
    title: 'Agent tasks',
    use: 'When you want this agent\'s tasks.',
  },
  {
    path: '/w/:workspace/agents/:slug/turns',
    group: 'Agent workspace',
    title: 'Agent activity',
    use: 'When you want to know what this agent has done.',
  },
  {
    path: '/w/:workspace/agents/:slug/huddles',
    group: 'Agent workspace',
    title: 'Agent huddles',
    use: 'When you want the huddles this agent took part in.',
  },
  {
    path: '/w/:workspace/agents/:slug/learning',
    group: 'Agent workspace',
    title: 'Agent learning',
    use: 'When you want what Canopy Brain found about this agent.',
  },
  {
    path: '/w/:workspace/agents/:slug/triggers',
    group: 'Agent workspace',
    title: 'Agent triggers',
    use: 'When you want to know what starts this agent on its own.',
  },
  {
    path: '/w/:workspace/agents/:slug/mail',
    group: 'Agent workspace',
    title: 'Agent mail',
    use: 'When you want to read this agent\'s email or write as it.',
  },
  {
    path: '/w/:workspace/agents/:slug/skills',
    group: 'Agent workspace',
    title: 'Agent skills',
    use: 'When you want the skills this agent has.',
  },
  {
    path: '/w/:workspace/agents/:slug/skills/history',
    group: 'Agent workspace',
    title: 'Agent skill history',
    use: 'When you want to see how this agent\'s skills changed over time.',
  },
  {
    path: '/w/:workspace/agents/:slug/definition',
    group: 'Agent workspace',
    title: 'Agent definition',
    use: 'When you want to read, publish or roll back the files canopy keeps for a stored agent.',
  },
  {
    path: '/w/:workspace/agents/:slug/capabilities',
    group: 'Agent workspace',
    title: 'Cloud capabilities',
    use: 'When you want the cloud capabilities this agent declares and whether they are granted.',
  },
  {
    path: '/w/:workspace/agents/:slug/connect/google',
    group: 'Agent workspace',
    title: 'Connect your Google account',
    use: 'When you connect your own Google account for the agent to use on your behalf.',
  },
  {
    path: '/w/:workspace/agents/:slug/settings/:tab',
    group: 'Agent workspace',
    title: 'Agent settings',
    use: 'When you configure this agent.',
  },
  {
    path: '/w/:workspace/ddd',
    title: 'DDD narratives',
    use: 'When you build or review a demo.',
  },
  {
    path: '/w/:workspace/ddd/:narrative',
    title: 'DDD narrative',
    use: 'When you want one narrative and its runs.',
  },
  {
    path: '/w/:workspace/ddd/:narrative/:runId',
    title: 'DDD run package',
    use: 'When you want one run\'s full package.',
  },

  // --- Public, chrome-less routes (mounted outside the app shell) ---
  {
    path: '/w/:workspace/share/:token',
    home: '/w/:workspace/agents',
    group: 'Shared by link',
    title: 'Shared session (public)',
    use: 'When someone sent you a link to a shared transcript.',
  },
  {
    path: '/w/:workspace/ddd-release/:narrative/:runId',
    home: '/w/:workspace/ddd',
    group: 'Shared by link',
    title: 'DDD run release (public)',
    use: 'When someone sent you a link to a finished demo.',
  },
  {
    path: '/w/:workspace/recipe-share/:token',
    home: '/w/:workspace/recipes',
    group: 'Shared by link',
    title: 'Recipe run (public)',
    use: 'When someone sent you a link to one run of a recipe.',
  },
  {
    path: '/w/:workspace/storyboard/:slug',
    home: '/w/:workspace/storyboards',
    group: 'Shared by link',
    title: 'Storyboard (public)',
    use: 'When someone sent you a link to a storyboard.',
  },
  {
    path: '/w/:workspace/narrative/:slug',
    home: '/w/:workspace/storyboards',
    group: 'Shared by link',
    title: 'Narrative (public)',
    use: 'When someone sent you a link to a narrative.',
  },
  {
    path: '/about',
    group: 'The public site',
    flat: 'personal/global: the public explainer',
    title: 'About Canopy (public)',
    use: 'The page to send someone outside the team who asks what canopy is.',
  },
  {
    path: '/about/brain',
    group: 'The public site',
    flat: 'personal/global: the public explainer',
    title: 'How Canopy Brain learns (public)',
    use: 'The page to send someone who asks how canopy learns from its use, and how we know it works.',
  },
]

export function describedPaths(): Set<string> {
  return new Set(SURFACES.map((s) => s.path))
}
