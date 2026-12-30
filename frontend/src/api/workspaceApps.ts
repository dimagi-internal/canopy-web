/** API client for workspace apps: /api/workspace-apps (members) and /api/public-apps (anyone). */
import { batches, type AppVersionFiles } from "@/workspaceApps/versionFiles";
import { apiV2 } from "./client.v2";
import { apiUrl, getCsrfToken } from "./base";
import type { components } from "./generated";
import { unwrap } from "./problem";
import { asRows, type AppOp, type Rows } from "../dynamicViews/protocol";

export type StoreApp = components["schemas"]["StoreAppOut"];
export type StoreAppDetail = components["schemas"]["StoreAppDetailOut"];
export type InstalledAppSummary = components["schemas"]["InstallationSummaryOut"];
export type InstalledApp = components["schemas"]["InstallationOut"];
export type PublicApp = components["schemas"]["PublicAppOut"];
export type AppPage = components["schemas"]["PageOut"];
export type AppVersionRow = components["schemas"]["VersionOut"];
export type AppGrant = components["schemas"]["GrantOut"];
export type AppMaintainer = components["schemas"]["MaintainerOut"];
export type MaintainerLevel = "content" | "permissions";

export interface ReviewChange {
  id: string;
  op: string;
  summary: string;
  intent: string;
  by: string;
  at: string;
  new: boolean;
  risk: string | null;
}
export interface Review {
  changes: ReviewChange[];
  risks: ReviewChange[];
  quarantine: { id: string; summary: string; intent: string; reason: string }[];
  /** `risks`: what the update itself changes about who can see or do what; any one needs an admin. */
  template_change: { from: string; to: string; changelog: string; risks: string[] } | null;
  forked_pages: string[];
  /** What the publisher should know about the pages' code: near the size limit, or shortened. */
  warnings?: string[];
  checks: { ok?: boolean; ran_at?: string; quarantined?: number; results?: { name: string; ok: boolean; error?: string; origin: string }[] };
}
export type AppDraft = Omit<components["schemas"]["DraftOut"], "review"> & { review: Review };
/** A page source naming one of the app's own collections (the rest are dynamic-view catalog reads). */
export type CollectionSource = { alias: string; collection: string; where?: Record<string, unknown>; order?: string; limit?: number };

const P = (workspace: string, key: string) => ({ workspace, key });

export async function listAppStore(workspace: string): Promise<StoreApp[]> {
  const res = await apiV2.GET("/api/workspace-app-store/{workspace}/", { params: { path: { workspace } } });
  return Array.from(unwrap(res, "Failed to load the app store"));
}

export async function getAppStoreDetail(workspace: string, template: string): Promise<StoreAppDetail> {
  const res = await apiV2.GET("/api/workspace-app-store/{workspace}/detail", {
    params: { path: { workspace }, query: { template } },
  });
  return unwrap(res, "Failed to load the app") as unknown as StoreAppDetail;
}

/** Remove one of the workspace's own apps, installed nowhere, from its store. `confirm` repeats its key. */
export async function removeStoreApp(workspace: string, template: string, confirm: string): Promise<void> {
  const res = await apiV2.DELETE("/api/workspace-app-store/{workspace}/detail", {
    params: { path: { workspace }, query: { template, confirm } },
  });
  if (!res.response.ok) unwrap(res, "Could not remove the app");
}

/** A store app's screenshot, as a URL an <img> can load (same-origin, the session's cookie). */
export function appStoreScreenshotUrl(workspace: string, template: string, file: string): string {
  const q = new URLSearchParams({ template, file });
  return apiUrl(`/api/workspace-app-store/${encodeURIComponent(workspace)}/screenshot?${q}`);
}

export async function listInstalledApps(workspace: string): Promise<InstalledAppSummary[]> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/", { params: { path: { workspace } } });
  return Array.from(unwrap(res, "Failed to load the workspace's apps"));
}

/** The made-up copy of an app a page runs on instead of the live one: a draft's, or the viewer's own practice. */
export type TestCopy = { draft: number } | { practice: number };

/** `code`: the slug of the one page whose code to send (the rest say `code_left_out`, and there is no manifest). */
export async function getInstalledApp(workspace: string, key: string, copy?: TestCopy | null, code?: string): Promise<InstalledApp> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}", {
    params: { path: P(workspace, key), query: { ...copy, code } },
  });
  return unwrap(res, "Failed to load the app") as unknown as InstalledApp;
}

export async function installApp(workspace: string, template: string): Promise<InstalledApp> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/", {
    params: { path: { workspace } },
    body: { template, manifest: null, enabled: true },
  });
  return unwrap(res, "Failed to install the app") as unknown as InstalledApp;
}

export async function updateInstalledApp(workspace: string, key: string, patch: { enabled?: boolean; public?: boolean }): Promise<InstalledApp> {
  const res = await apiV2.PATCH("/api/workspace-apps/{workspace}/{key}", {
    params: { path: P(workspace, key) },
    body: { enabled: patch.enabled ?? null, public: patch.public ?? null },
  });
  return unwrap(res, "Failed to change the app") as unknown as InstalledApp;
}

export async function uninstallApp(workspace: string, key: string): Promise<void> {
  const res = await apiV2.DELETE("/api/workspace-apps/{workspace}/{key}", { params: { path: P(workspace, key) } });
  if (res.error) unwrap(res, "Failed to remove the app");
}

// --- the key of an app's encrypted collections (vault/appVault.ts) ---------------------------

export type AppVault = components["schemas"]["AppVaultOut"];
type Json<K extends keyof components["schemas"]> = components["schemas"][K];

export async function getAppVault(workspace: string, key: string): Promise<AppVault> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/vault", { params: { path: P(workspace, key) } });
  return unwrap(res, "Failed to load the app's key") as AppVault;
}

export async function enableAppVault(workspace: string, key: string, body: Json<"ZkEnableIn">): Promise<AppVault> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/vault/enable", { params: { path: P(workspace, key) }, body });
  return unwrap(res, "Could not set up the encryption") as AppVault;
}

export async function addAppVaultWraps(workspace: string, key: string, body: Json<"ZkWrapsIn">): Promise<AppVault> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/vault/wraps", { params: { path: P(workspace, key) }, body });
  return unwrap(res, "Could not let them in") as AppVault;
}

export async function rotateAppVault(workspace: string, key: string, body: Json<"ZkRotateIn">): Promise<AppVault> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/vault/rotate", { params: { path: P(workspace, key) }, body });
  return unwrap(res, "Could not change the key") as AppVault;
}

export async function approveAppVersion(workspace: string, key: string, body: Json<"ZkValuesIn">): Promise<AppVault> {
  const res = await apiV2.PUT("/api/workspace-apps/{workspace}/{key}/vault/approved-version", { params: { path: P(workspace, key) }, body });
  return unwrap(res, "Could not approve the version") as AppVault;
}

export async function getAppReseal(workspace: string, key: string, after = 0): Promise<Json<"AppToResealOut">[]> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/vault/reseal", { params: { path: P(workspace, key), query: { after } } });
  return Array.from(unwrap(res, "Could not read the records to encrypt")) as Json<"AppToResealOut">[];
}

export async function postAppReseal(workspace: string, key: string,
                                    body: { records: { id: number; input: Record<string, unknown> }[] }): Promise<Json<"AppResealOut">> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/vault/reseal", { params: { path: P(workspace, key) }, body });
  return unwrap(res, "Could not encrypt the records");
}

// --- the life cycle --------------------------------------------------------------------------

export async function getDraft(workspace: string, key: string): Promise<AppDraft | null> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/draft", { params: { path: P(workspace, key) } });
  if (res.response.status === 404) return null;
  return unwrap(res, "Failed to load the draft") as unknown as AppDraft;
}

export async function startDraft(workspace: string, key: string, opts: { upgrade?: boolean; note?: string } = {}): Promise<AppDraft> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/draft", {
    params: { path: P(workspace, key) },
    body: { upgrade: opts.upgrade ?? false, note: opts.note ?? "" },
  });
  return unwrap(res, "Failed to start a draft") as unknown as AppDraft;
}

/** Open a whole new version of the workspace's own app as a draft with its own test copy. Its bundle files go
 *  first, a few at a time, so no request is over the body limit. */
export async function startVersionDraft(workspace: string, key: string, version: AppVersionFiles): Promise<AppDraft> {
  const files: { path: string; sha256: string }[] = [];
  for (const batch of batches(version.files, 1_500_000)) {
    const res = await apiV2.POST("/api/workspace-app-bundles/{workspace}/blobs", {
      params: { path: { workspace } },
      body: { files: batch.map((f) => ({ path: f.path, content_base64: f.base64 })) },
    });
    files.push(...Array.from(unwrap(res, "Could not send the app's files")).map((b) => ({ path: b.path, sha256: b.sha256 })));
  }
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/draft", {
    params: { path: P(workspace, key) },
    body: { upgrade: false, note: "", manifest: version.manifest, files: files.length ? files : null },
  });
  return unwrap(res, "Could not open this version") as unknown as AppDraft;
}

export async function discardDraft(workspace: string, key: string): Promise<void> {
  const res = await apiV2.DELETE("/api/workspace-apps/{workspace}/{key}/draft", { params: { path: P(workspace, key) } });
  if (res.error) unwrap(res, "Failed to discard the draft");
}

export async function addChange(workspace: string, key: string, op: Record<string, unknown>): Promise<AppDraft> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/draft/ops", {
    params: { path: P(workspace, key) },
    body: op as never,
  });
  return unwrap(res, "That change could not be made") as unknown as AppDraft;
}

export async function removeChange(workspace: string, key: string, opId: string): Promise<AppDraft> {
  const res = await apiV2.DELETE("/api/workspace-apps/{workspace}/{key}/draft/ops/{op_id}", {
    params: { path: { ...P(workspace, key), op_id: opId } },
  });
  return unwrap(res, "Failed to remove the change") as unknown as AppDraft;
}

export async function runChecks(workspace: string, key: string): Promise<AppDraft> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/draft/checks", { params: { path: P(workspace, key) } });
  return unwrap(res, "Failed to run the checks") as unknown as AppDraft;
}

/** Open the live version on made-up records of the viewer's own (`empty`: on none), ending the practice they had. */
export async function startPractice(workspace: string, key: string, empty = false): Promise<number> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/practice", {
    params: { path: P(workspace, key) }, body: { empty },
  });
  return unwrap(res, "Could not start practising").id;
}

/** Leave a practice: everything in it is deleted. */
export async function endPractice(workspace: string, key: string, id: number): Promise<void> {
  const res = await apiV2.DELETE("/api/workspace-apps/{workspace}/{key}/practice/{practice_id}", {
    params: { path: { ...P(workspace, key), practice_id: id } },
  });
  if (res.error) unwrap(res, "Could not end the practice");
}

/** `digest`: the draft the person looked at. One changed since is refused rather than published in their name. */
export async function publishDraft(workspace: string, key: string, digest: string): Promise<InstalledApp> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/draft/publish", {
    params: { path: P(workspace, key), query: { digest } },
  });
  return unwrap(res, "Could not publish") as unknown as InstalledApp;
}

export async function listVersions(workspace: string, key: string): Promise<AppVersionRow[]> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/versions", { params: { path: P(workspace, key) } });
  return Array.from(unwrap(res, "Failed to load the versions") as unknown as AppVersionRow[]);
}

export async function rollbackTo(workspace: string, key: string, number: number): Promise<InstalledApp> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/rollback", {
    params: { path: P(workspace, key) },
    body: { number },
  });
  return unwrap(res, "Could not roll back") as unknown as InstalledApp;
}

export async function listGrants(workspace: string, key: string): Promise<AppGrant[]> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/grants", { params: { path: P(workspace, key) } });
  return Array.from(unwrap(res, "Failed to load who has which role"));
}

export async function addGrant(workspace: string, key: string, email: string, role: string): Promise<AppGrant> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/grants", {
    params: { path: P(workspace, key) },
    body: { email, team: "", role },
  });
  return unwrap(res, "Could not give the role");
}

/** Give one of the app's roles to a team the caller is in: each of its people who is a member of the workspace holds it. */
export async function addTeamGrant(workspace: string, key: string, team: string, role: string): Promise<AppGrant> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/grants", {
    params: { path: P(workspace, key) },
    body: { email: "", team, role },
  });
  return unwrap(res, "Could not give the role");
}

/** Who may publish new versions of this app, and at which level (admins only). */
export async function listMaintainers(workspace: string, key: string): Promise<AppMaintainer[]> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/maintainers", { params: { path: P(workspace, key) } });
  return Array.from(unwrap(res, "Failed to load who can publish new versions"));
}

/** Let a workspace member (a person, or an agent's own login) publish new versions; naming them again changes the level. */
export async function setMaintainer(workspace: string, key: string, email: string, level: MaintainerLevel): Promise<AppMaintainer> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/maintainers", {
    params: { path: P(workspace, key) },
    body: { email, agent: "", level },
  });
  return unwrap(res, "Could not let them publish new versions");
}

export async function removeMaintainer(workspace: string, key: string, grantId: number): Promise<void> {
  const res = await apiV2.DELETE("/api/workspace-apps/{workspace}/{key}/maintainers/{grant_id}", {
    params: { path: { ...P(workspace, key), grant_id: grantId } },
  });
  if (res.error) unwrap(res, "Could not take the right back");
}

export type AppHelper = components["schemas"]["HelperOut"];
export type AppSetup = components["schemas"]["SetupOut"];

export async function listHelpers(workspace: string, key: string): Promise<AppHelper[]> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/helpers", { params: { path: P(workspace, key) } });
  return Array.from(unwrap(res, "Failed to load the agents you could ask"));
}

/** Let an agent work on the open draft (change, test, check — never publish). */
export async function addHelper(workspace: string, key: string, agent: string): Promise<AppHelper[]> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/draft/helpers", {
    params: { path: P(workspace, key) },
    body: { agent },
  });
  return Array.from(unwrap(res, "Could not let the agent work on the draft"));
}

export async function getSetup(workspace: string, key: string): Promise<AppSetup> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/setup", { params: { path: P(workspace, key) } });
  return unwrap(res, "Failed to load the setup list") as unknown as AppSetup;
}

export async function updateSetup(workspace: string, key: string, body: { step?: string; done?: boolean; hidden?: boolean }): Promise<AppSetup> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/setup", {
    params: { path: P(workspace, key) },
    body: { step: body.step ?? null, done: body.done ?? true, hidden: body.hidden ?? null },
  });
  return unwrap(res, "Could not update the setup list") as unknown as AppSetup;
}

export async function removeGrant(workspace: string, key: string, grantId: number): Promise<void> {
  const res = await apiV2.DELETE("/api/workspace-apps/{workspace}/{key}/grants/{grant_id}", {
    params: { path: { ...P(workspace, key), grant_id: grantId } },
  });
  if (res.error) unwrap(res, "Could not take the role back");
}

// --- answering an app page's calls --------------------------------------------------------------

function whereParam(where?: Record<string, unknown>): string {
  return where && Object.keys(where).length ? JSON.stringify(where) : "";
}

// Kept as a raw fetch: a multipart upload (the typed client would need a bodySerializer per
// call) with the form built from the page's bytes. The CSRF header is added by hand.
async function postFile(url: string, op: Extract<AppOp, { op: "upload" }>): Promise<unknown> {
  const form = new FormData();
  form.append("collection", op.collection);
  form.append("field", op.field);
  form.append("file", new Blob([op.bytes], { type: op.type || "application/octet-stream" }), op.name);
  const res = await fetch(apiUrl(url), {
    method: "POST", body: form, credentials: "same-origin", headers: { "X-CSRFToken": getCsrfToken() },
  });
  const body = await res.json().catch(() => null);
  if (!res.ok) throw new Error((body && (body.detail || body.title)) || `upload failed (${res.status})`);
  return body;
}

// Kept as a raw fetch: the response is a binary blob opened in a new tab, which the typed
// client (JSON-first) does not model.
async function openFile(url: string): Promise<null> {
  const res = await fetch(apiUrl(url), { credentials: "same-origin" });
  if (!res.ok) throw new Error(`could not open the file (${res.status})`);
  const blob = await res.blob();
  window.open(URL.createObjectURL(blob), "_blank", "noopener");
  return null;
}

/**
 * Answer a LINK page's call: the holder of a private link may only run that
 * link's actions, on its one record; there is nothing else to read.
 */
async function callLink(workspace: string, key: string, token: string, op: AppOp): Promise<unknown> {
  if (op.op !== "act") throw new Error("not available on this page");
  const res = await apiV2.POST("/api/public-apps/{workspace}/{key}/link/{token}/actions/{action}", {
    params: { path: { ...P(workspace, key), token, action: op.action } },
    body: { input: op.input ?? {}, params: {}, confirm_email: "" },
  });
  return unwrap(res, "That did not work");
}

/** A list answer with what its headers say beside it (apps/workspace_apps/paging.py). */
function rowsOf(res: Parameters<typeof unwrap>[0] & { response: Response }, fallback: string): Rows {
  const rows = Array.from(unwrap(res, fallback) as readonly Record<string, unknown>[]);
  const count = res.response.headers.get("X-Canopy-Count");
  return asRows(rows, {
    more: res.response.headers.get("X-Canopy-More") === "true",
    next: res.response.headers.get("X-Canopy-Next"),
    count: count === null ? undefined : Number(count),
  });
}

/**
 * Answer a page's task call: the ONE project the app declares, as the viewer. Live work only —
 * never on a public or link page, and never in a test copy (its records are made up; the
 * project's tasks are real).
 */
async function callTasks(workspace: string, key: string, op: Extract<AppOp, { op: "tasks_query" | "tasks_act" }>,
                         surface: "member" | "preview" | "public", copy?: TestCopy | null): Promise<unknown> {
  if (surface !== "member") throw new Error("not available on a public page");
  if (copy) throw new Error("a test copy never reaches the app's tasks: they are live work");
  const path = P(workspace, key);
  if (op.op === "tasks_query") {
    const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/tasks", {
      params: { path, query: { ...(op.filters ?? {}) } },
    });
    return rowsOf(res, "Could not read the tasks");
  }
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/tasks/actions/{name}", {
    params: { path: { ...path, name: op.name } }, body: { key: op.key ?? null, input: op.input ?? {} },
  });
  return unwrap(res, "That did not work");
}

/**
 * Answer an app page's call. `surface`:
 * - `member`: as the viewer, on the live app or (with `copy`) a test copy;
 * - `preview`: a public page previewed by a maintainer on a draft's test copy,
 *   with the visitor's rules (`as_public`);
 * - `public`: an anonymous visitor on the live public page.
 * - `link`: the holder of a private link, running that link's actions on its one record.
 */
export async function callApp(workspace: string, key: string, op: AppOp,
                              surface: "member" | "preview" | "public" | "link", copy?: TestCopy | null,
                              token?: string, confirmEmail?: string): Promise<unknown> {
  if (surface === "link") return callLink(workspace, key, token ?? "", op);
  if (op.op === "tasks_query" || op.op === "tasks_act") return callTasks(workspace, key, op, surface, copy);
  if (op.op === "ai") {
    if (surface !== "member") throw new Error("AI is not available on a public page");
    const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/ai/complete", {
      params: { path: P(workspace, key), query: { ...copy } },
      body: op.request as never,
    });
    return unwrap(res, "The AI call failed");
  }
  const path = P(workspace, key);
  const isPublic = surface === "public";
  const asPublic = surface === "preview" ? true : undefined;
  const base = isPublic ? `/api/public-apps/${encodeURIComponent(workspace)}/${encodeURIComponent(key)}`
    : `/api/workspace-apps/${encodeURIComponent(workspace)}/${encodeURIComponent(key)}`;
  if (op.op === "query") {
    const query = { collection: op.collection, where: whereParam(op.where), order: op.order ?? "-created_at", limit: op.limit ?? 100,
      ...(op.after ? { after: op.after } : {}), ...(op.count ? { count: true } : {}) };
    const res = isPublic
      ? await apiV2.GET("/api/public-apps/{workspace}/{key}/query", { params: { path, query } })
      : await apiV2.GET("/api/workspace-apps/{workspace}/{key}/query", { params: { path, query: { ...query, ...copy, as_public: asPublic } } });
    return rowsOf(res, "The read failed");
  }
  if (op.op === "act") {
    const body = { record: op.record ?? null, input: op.input ?? {}, params: op.params ?? {}, confirm_email: confirmEmail ?? "" };
    const res = isPublic
      ? await apiV2.POST("/api/public-apps/{workspace}/{key}/actions/{action}", { params: { path: { ...path, action: op.action } }, body })
      : await apiV2.POST("/api/workspace-apps/{workspace}/{key}/actions/{action}", {
        params: { path: { ...path, action: op.action }, query: { ...copy, as_public: asPublic } }, body,
      });
    return unwrap(res, "The action failed");
  }
  const q = copy ? `?${new URLSearchParams(Object.entries(copy).map(([k, v]) => [k, String(v)])).toString()}` : "";
  if (op.op === "upload") return postFile(`${base}/files${isPublic ? "" : q}`, op);
  if (isPublic || surface === "preview") throw new Error("not available on a public page");
  if (op.op === "bulk") {
    const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/actions/{action}/bulk", {
      params: { path: { ...path, action: op.action }, query: { ...copy } },
      body: { records: op.records, input: op.input ?? {}, params: op.params ?? {}, confirm_email: confirmEmail ?? "" },
    });
    return unwrap(res, "The bulk action failed");
  }
  if (op.op === "create_many") {
    const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/actions/{action}/create-many", {
      params: { path: { ...path, action: op.action }, query: { ...copy } },
      body: { inputs: op.inputs, params: op.params ?? {} },
    });
    return unwrap(res, "The records were not saved");
  }
  if (op.op === "link") {
    if (copy && "practice" in copy) throw new Error("a private link opens a real record, so practice makes none");
    const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/links/{link}/{record_id}", {
      params: { path: { ...path, link: op.link, record_id: op.record }, query: { ...copy } },
    });
    return unwrap(res, "Could not make the link");
  }
  if (op.op === "open_file") return openFile(`${base}/files/${op.id}${q}`);
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/records/{record_id}/history", {
    params: { path: { ...path, record_id: op.record }, query: { ...copy } },
  });
  return unwrap(res, "Failed to load the history");
}

export async function getPublicApp(workspace: string, key: string): Promise<PublicApp> {
  const res = await apiV2.GET("/api/public-apps/{workspace}/{key}", { params: { path: P(workspace, key) } });
  return unwrap(res, "This page is not available") as unknown as PublicApp;
}

export type LinkPage = components["schemas"]["LinkPageOut"];

export async function getLinkPage(workspace: string, key: string, token: string): Promise<LinkPage> {
  const res = await apiV2.GET("/api/public-apps/{workspace}/{key}/link/{token}", {
    params: { path: { ...P(workspace, key), token } },
  });
  return unwrap(res, "This link is not valid") as unknown as LinkPage;
}

/** A public collection's JobPosting entries (Google for Jobs structured data). */
export async function getPublicFeed(workspace: string, key: string, collection: string): Promise<Record<string, unknown>[]> {
  const res = await apiV2.GET("/api/public-apps/{workspace}/{key}/feed/{collection}.json", {
    params: { path: { ...P(workspace, key), collection } },
  });
  return res.response.ok && res.data ? Array.from(res.data) : [];
}

// The retention routes answer untyped dicts in the schema, so the rule's shape is ours.
export interface RetentionRule {
  name: string; label: string; collection: string; does: "anonymize" | "delete"; count: number;
  examples: { id: number; title: unknown }[];
}

export async function retentionPreview(workspace: string, key: string): Promise<RetentionRule[]> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/retention", { params: { path: P(workspace, key) } });
  return Array.from(unwrap(res, "Could not read the retention rules")) as unknown as RetentionRule[];
}

export async function retentionApply(workspace: string, key: string): Promise<Record<string, number>> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/retention", { params: { path: P(workspace, key) } });
  return unwrap(res, "Could not run the rules") as Record<string, number>;
}

export async function subjectExport(workspace: string, key: string, email: string): Promise<unknown> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/subject-export", {
    params: { path: P(workspace, key), query: { email } },
  });
  return unwrap(res, "Could not export");
}

/** One app page the browser extension's panel may show beside a tab (`GET /api/browser/apps`). */
export type BrowserApp = components["schemas"]["BrowserAppOut"];

/** Your apps, across your workspaces, with a page declared for this tab's URL. */
export async function listBrowserApps(url: string): Promise<BrowserApp[]> {
  const res = await apiV2.GET("/api/browser/apps", { params: { query: { url } } });
  return unwrap(res, "Failed to load the apps for this tab") as unknown as BrowserApp[];
}

export type BrowserHomeApp = components["schemas"]["BrowserHomeAppOut"];

/** Your apps, across your workspaces, that the extension's panel can show, whatever the tab. */
export async function listBrowserHome(): Promise<BrowserHomeApp[]> {
  const res = await apiV2.GET("/api/browser/home");
  return unwrap(res, "Failed to load your apps") as unknown as BrowserHomeApp[];
}

export type PageHealth = components["schemas"]["PageHealthOut"];

/** Count one opening of a page, or one error in it. Never throws: a total not counted is no fault of the page's. */
export async function reportAppPage(workspace: string, key: string, isPublic: boolean,
  body: components["schemas"]["PageReportIn"]): Promise<void> {
  const params = { path: { workspace, key } };
  try {
    if (isPublic) await apiV2.POST("/api/public-apps/{workspace}/{key}/opened", { params, body });
    else await apiV2.POST("/api/workspace-apps/{workspace}/{key}/opened", { params, body });
  } catch { /* offline, or signed out: the page itself will say so */ }
}

export async function getPageHealth(workspace: string, key: string): Promise<PageHealth> {
  return unwrap(await apiV2.GET("/api/workspace-apps/{workspace}/{key}/page-health", { params: { path: { workspace, key } } }),
    "Couldn’t read how the pages are doing") as unknown as PageHealth;
}
