/** API client for local apps, programs from Canopy's store that run on a person's own computer: /api/local-apps. */
import { apiV2 } from "./client.v2";
import type { components } from "./generated";
import { ensureOk, unwrap } from "./problem";

export type LocalAppStore = components["schemas"]["LocalAppStoreOut"];
export type LocalAppListing = components["schemas"]["LocalAppListingOut"];
export type LocalAppDetail = components["schemas"]["LocalAppDetailOut"];
export type LocalAppInstallation = components["schemas"]["LocalAppInstallationOut"];
export type LocalAppRun = components["schemas"]["LocalAppRunOut"];
export type LocalAppReview = components["schemas"]["LocalAppReviewOut"];
export type LocalAppSubmission = components["schemas"]["LocalAppSubmissionOut"];

/** One entry of a manifest's `settings`; the schema types these as open objects. */
export interface LocalAppSetting {
  type: "agent" | "text" | "longtext" | "bool";
  label: string;
  help: string;
  required: boolean;
  default?: unknown;
}
export type LocalAppSettingsSpec = Record<string, LocalAppSetting>;
export type LocalAppSettingValue = string | boolean;

/** `facts` on a submission: what a reviewer should look at first. */
export interface LocalAppFacts {
  files: { path: string; size: number }[];
  network: Record<string, string[]>;
  process: Record<string, string[]>;
  risky: Record<string, string[]>;
  unparsed: string[];
}

/** One file of a submission's `diff`: unified diff lines, cut off at the server's limit. */
export interface LocalAppFileDiff {
  path: string;
  status: "added" | "removed" | "changed";
  lines: string[];
  truncated: boolean;
}

export function settingsSpecOf(raw: LocalAppDetail["settings"] | LocalAppInstallation["settings_spec"]): LocalAppSettingsSpec {
  // Sorted by `order` because the database doesn't keep a JSON object's key order.
  const entries = Object.entries(raw as unknown as Record<string, LocalAppSettingsSpec[string] & { order?: number }>);
  entries.sort(([, a], [, b]) => (a.order ?? 0) - (b.order ?? 0));
  return Object.fromEntries(entries) as LocalAppSettingsSpec;
}

export function factsOf(review: LocalAppReview): LocalAppFacts {
  const f = review.facts as unknown as Partial<LocalAppFacts>;
  return { files: f.files ?? [], network: f.network ?? {}, process: f.process ?? {}, risky: f.risky ?? {}, unparsed: f.unparsed ?? [] };
}

export function diffOf(review: LocalAppReview): LocalAppFileDiff[] {
  return review.diff as unknown as LocalAppFileDiff[];
}

export async function getLocalAppStore(): Promise<LocalAppStore> {
  const res = await apiV2.GET("/api/local-apps/store/");
  return unwrap(res, "Failed to load the apps") as unknown as LocalAppStore;
}

export async function getLocalApp(key: string): Promise<LocalAppDetail> {
  const res = await apiV2.GET("/api/local-apps/store/apps/{key}", { params: { path: { key } } });
  return unwrap(res, "Failed to load the app") as unknown as LocalAppDetail;
}

export async function installLocalApp(
  key: string,
  install: { runner_id: string; settings: Record<string, LocalAppSettingValue>; accept_digest: string },
): Promise<LocalAppInstallation> {
  const res = await apiV2.POST("/api/local-apps/store/apps/{key}/install", {
    params: { path: { key } },
    body: install,
  });
  return unwrap(res, "Failed to install the app") as unknown as LocalAppInstallation;
}

export type LocalAppMenu = components["schemas"]["LocalAppMenuOut"];
export type LocalAppMenuItem = components["schemas"]["LocalAppMenuEntryOut"];
export type LocalAppMenuAgent = components["schemas"]["LocalAppMenuAgentOut"];

/** What this person's apps add to their account menu (the items they turned on). */
export async function getLocalAppMenu(): Promise<LocalAppMenu> {
  const res = await apiV2.GET("/api/local-apps/menu/");
  return unwrap(res, "Failed to load your apps' menu") as LocalAppMenu;
}

/** Every agent this person may use, to choose which ones a menu item lists. */
export async function getLocalAppMenuAgents(): Promise<LocalAppMenuAgent[]> {
  const res = await apiV2.GET("/api/local-apps/menu/agents/");
  return (unwrap(res, "Failed to load your agents") as { agents: LocalAppMenuAgent[] }).agents;
}

/** Which agents one menu item lists, in order; an empty list goes back to all of them. */
export async function setLocalAppMenuAgents(
  app: string,
  item: string,
  agents: { workspace: string; slug: string }[],
): Promise<LocalAppMenu> {
  const res = await apiV2.PUT("/api/local-apps/menu/{app}/{item}/agents", {
    params: { path: { app, item } },
    body: { agents },
  });
  return unwrap(res, "Failed to save your agents") as LocalAppMenu;
}

/** A workspace app you can open, from any of your workspaces, and whether it is in your menu. */
export type MenuWorkspaceApp = components["schemas"]["MenuWorkspaceAppOut"];

/** Every workspace app you can add to your account menu, across your workspaces. */
export async function listMenuWorkspaceApps(): Promise<MenuWorkspaceApp[]> {
  const res = await apiV2.GET("/api/local-apps/menu/workspace-apps/");
  return Array.from(unwrap(res, "Failed to load the apps you can add")) as MenuWorkspaceApp[];
}

/** Add a workspace app to your account menu; answers with the whole menu. */
export async function addWorkspaceAppToMenu(workspace: string, key: string): Promise<LocalAppMenu> {
  const res = await apiV2.PUT("/api/local-apps/menu/workspace-apps/{workspace}/{key}", { params: { path: { workspace, key } } });
  return unwrap(res, "Failed to add the app to your menu") as LocalAppMenu;
}

/** Take a workspace app out of your account menu; answers with the whole menu. */
export async function removeWorkspaceAppFromMenu(workspace: string, key: string): Promise<LocalAppMenu> {
  const res = await apiV2.DELETE("/api/local-apps/menu/workspace-apps/{workspace}/{key}", { params: { path: { workspace, key } } });
  return unwrap(res, "Failed to take the app out of your menu") as LocalAppMenu;
}

/** Is this workspace app in the menu? */
export function inMenu(menu: LocalAppMenu | null, workspace: string, key: string): boolean {
  return !!menu?.items.some((i) => i.kind === 'workspace' && i.app === `${workspace}/${key}`)
}

/** Where a menu item goes: its page, with the agent it was opened for when it asks for one. */
export function menuItemHref(item: LocalAppMenuItem, agent?: LocalAppMenuAgent): string {
  if (!agent) return item.path;
  const q = new URLSearchParams({ agent: agent.slug, workspace: agent.workspace });
  return `${item.path}?${q.toString()}`;
}

/** This person's installations, on all their computers. */
export async function listMyLocalApps(): Promise<LocalAppInstallation[]> {
  const res = await apiV2.GET("/api/local-apps/installations/");
  return Array.from(unwrap(res, "Failed to load your installed apps")) as LocalAppInstallation[];
}

export async function configureLocalApp(id: number, settings: Record<string, LocalAppSettingValue>): Promise<LocalAppInstallation> {
  const res = await apiV2.PATCH("/api/local-apps/installations/{installation_id}", {
    params: { path: { installation_id: id } },
    body: { settings },
  });
  return unwrap(res, "Failed to save the settings") as unknown as LocalAppInstallation;
}

export async function acceptLocalAppChanges(id: number, digest: string): Promise<LocalAppInstallation> {
  const res = await apiV2.POST("/api/local-apps/installations/{installation_id}/accept", {
    params: { path: { installation_id: id } },
    body: { digest },
  });
  return unwrap(res, "Failed to accept the changes") as unknown as LocalAppInstallation;
}

export async function removeLocalApp(id: number): Promise<void> {
  const res = await apiV2.DELETE("/api/local-apps/installations/{installation_id}", {
    params: { path: { installation_id: id } },
  });
  ensureOk(res, "Failed to remove the app");
}

export async function stopLocalAppRun(runId: string): Promise<LocalAppRun> {
  const res = await apiV2.POST("/api/local-apps/runs/{run_id}/stop", { params: { path: { run_id: runId } } });
  return unwrap(res, "Failed to stop the app") as unknown as LocalAppRun;
}

export async function getLocalAppSubmission(id: number): Promise<LocalAppReview> {
  const res = await apiV2.GET("/api/local-apps/submissions/{submission_id}", { params: { path: { submission_id: id } } });
  return unwrap(res, "Failed to load the submission") as unknown as LocalAppReview;
}

export async function revokeLocalAppVersion(id: number, reason: string): Promise<LocalAppSubmission> {
  const res = await apiV2.POST("/api/local-apps/submissions/{submission_id}/revoke", {
    params: { path: { submission_id: id } },
    body: { reason },
  });
  return unwrap(res, "Failed to revoke the version") as unknown as LocalAppSubmission;
}
