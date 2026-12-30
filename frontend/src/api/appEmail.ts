/** API client for a workspace app's email: its screen, its outbox and the yes canopy asks for (docs/architecture/app-email.md). */
import { apiV2 } from "./client.v2";
import type { components } from "./generated";
import { ApiError, unwrap } from "./problem";

type S = components["schemas"];
export type AppEmailScreen = S["AppEmailScreenOut"];
export type AppMessage = S["AppMessageOut"];
export type AppEmailRow = S["AppEmailOut"];
export type EmailActResult = S["EmailActResult"];

/** One email as an action's own result and a record's history tell it (`outbox.shown`). */
export interface EmailOutcome {
  type: string;
  id?: number;
  name?: string;
  to?: string;
  state?: string;
  status?: string;
}

/** What a 409 `confirm-email` carries: who this would email and what it says. Nothing was done yet. */
export interface EmailAsk {
  token: string;
  count: number;
  to: string[];
  name: string;
  sample: { to: string; subject: string; body: string };
  held: number;
}

export function emailAsk(e: unknown): EmailAsk | null {
  return e instanceof ApiError && e.status === 409 && e.code === "confirm-email" ? (e.extras as unknown as EmailAsk) : null;
}

const path = (workspace: string, key: string) => ({ workspace, key });

export async function getAppEmail(workspace: string, key: string): Promise<AppEmailScreen> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/email", { params: { path: path(workspace, key) } });
  return unwrap(res, "Failed to load the app's email") as unknown as AppEmailScreen;
}

export async function updateAppEmail(workspace: string, key: string, body: Partial<S["AppEmailPatch"]>): Promise<AppEmailScreen> {
  const res = await apiV2.PATCH("/api/workspace-apps/{workspace}/{key}/email", {
    params: { path: path(workspace, key) }, body: { approve: [], ...body },
  });
  return unwrap(res, "The change was not saved") as unknown as AppEmailScreen;
}

export async function updateAppMessage(workspace: string, key: string, m: Pick<AppMessage, "action" | "effect">,
                                       body: S["AppMessagePatch"]): Promise<AppEmailScreen> {
  const res = await apiV2.PATCH("/api/workspace-apps/{workspace}/{key}/email/messages/{action}/{effect}", {
    params: { path: { ...path(workspace, key), action: m.action, effect: m.effect } }, body,
  });
  return unwrap(res, "The change was not saved") as unknown as AppEmailScreen;
}

export async function testAppMessage(workspace: string, key: string, m: Pick<AppMessage, "action" | "effect">): Promise<EmailActResult> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/email/test", {
    params: { path: path(workspace, key) }, body: { action: m.action, effect: m.effect },
  });
  return unwrap(res, "The test was not sent");
}

export async function listAppEmails(workspace: string, key: string, state: string, before?: number): Promise<AppEmailRow[]> {
  const res = await apiV2.GET("/api/workspace-apps/{workspace}/{key}/email/outbox", {
    params: { path: path(workspace, key), query: { state, before, limit: 100 } },
  });
  return unwrap(res, "Failed to load the emails") as unknown as AppEmailRow[];
}

export async function actOnAppEmails(workspace: string, key: string, ids: number[], what: "release" | "discard"): Promise<EmailActResult[]> {
  const res = await apiV2.POST("/api/workspace-apps/{workspace}/{key}/email/outbox", {
    params: { path: path(workspace, key) }, body: { ids, do: what },
  });
  return unwrap(res, "That did not work") as unknown as EmailActResult[];
}

export async function setWorkspaceAppEmail(workspace: string, on: boolean): Promise<void> {
  const res = await apiV2.PATCH("/api/workspace-app-email/{workspace}", { params: { path: { workspace } }, body: { on } });
  unwrap(res, "The change was not saved");
}

export type ServerEmail = S["ServerEmailOut"];

/** App email on this whole server: a canopy admin's (`User.is_superuser`). */
export async function getServerEmail(): Promise<ServerEmail> {
  return unwrap(await apiV2.GET("/api/app-email-server", {}), "Failed to load app email's state") as unknown as ServerEmail;
}

export async function setServerEmail(on: boolean): Promise<ServerEmail> {
  const res = await apiV2.PATCH("/api/app-email-server", { body: { on, workspace: "", key: "" } });
  return unwrap(res, "The change was not saved") as unknown as ServerEmail;
}

/** One email to the mail provider's own bouncing address, never to a person: proof that a bounce reaches canopy. */
export async function checkServerEmail(): Promise<EmailActResult> {
  return unwrap(await apiV2.POST("/api/app-email-server/probe", {}), "The check was not sent") as unknown as EmailActResult;
}
