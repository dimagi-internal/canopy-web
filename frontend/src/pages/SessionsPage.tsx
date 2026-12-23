import { useCallback, useEffect, useState } from "react";
import { useCopy } from "canopy-ui/lib";

import { Button, confirmAction } from 'canopy-ui/ui';
import { PageHeader } from '@/components/PageHeader';
import {
  deleteSession,
  listMySessions,
  rotateSessionToken,
  setSessionVisibility,
  shareUrl,
} from "../api/sessions";
import type { SessionListItem } from "../api/sessions";

export function SessionsPage() {
  const [sessions, setSessions] = useState<SessionListItem[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    listMySessions()
      .then(setSessions)
      .catch(() => setError("Failed to load sessions"));
  }, []);

  useEffect(load, [load]);

  const { copied, copy } = useCopy();

  const onRotate = async (slug: string) => {
    await rotateSessionToken(slug);
    load();
  };

  const onToggle = async (s: SessionListItem) => {
    await setSessionVisibility(
      s.slug,
      s.visibility === "link" ? "private" : "link",
    );
    load();
  };

  const onDelete = async (slug: string) => {
    if (!(await confirmAction({ title: 'Delete this shared session?', body: 'The link will stop working.', action: 'Delete', destructive: true }))) return;
    await deleteSession(slug);
    load();
  };

  if (error) return <div className="p-6 text-destructive">{error}</div>;
  if (sessions === null) return <div className="p-6 text-muted-foreground">Loading…</div>;

  return (
    <div className="max-w-4xl">
      <PageHeader
        title="Shared sessions"
        subtitle={<>Claude Code transcripts shared by you, your agents, and teammates. Run{" "}
        <code className="rounded bg-muted px-1">/canopy:share-session</code> to
        add one.</>}
      />

      {sessions.length === 0 ? (
        <p className="mt-8 text-muted-foreground">No shared sessions yet.</p>
      ) : (
        <ul className="mt-6 divide-y divide-border rounded-lg border border-border">
          {sessions.map((s) => (
            <li key={s.slug} className="flex flex-col gap-3 p-4 sm:flex-row sm:items-center sm:gap-4">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <span className="truncate font-medium text-foreground">
                    {s.title || "Claude session"}
                  </span>
                  <span
                    className={`rounded-full px-2 py-0.5 text-xs ${
                      s.visibility === "link"
                        ? "bg-success/10 text-success"
                        : "bg-muted text-muted-foreground"
                    }`}
                  >
                    {s.visibility === "link" ? "link" : "private"}
                  </span>
                  {s.redaction_count > 0 && (
                    <span className="rounded-full bg-warning/10 px-2 py-0.5 text-xs text-warning">
                      {s.redaction_count} redacted
                    </span>
                  )}
                </div>
                <div className="mt-0.5 text-xs text-muted-foreground">
                  {s.message_count} messages ·{" "}
                  {new Date(s.created_at).toLocaleString()}
                  {s.project_slug ? ` · ${s.project_slug}` : ""}
                  {!s.is_owner ? ` · ${s.owner_email}` : ""}
                </div>
              </div>
              <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 text-sm">
                {s.visibility === "link" && s.share_token && shareUrl(s.share_token, s.workspace) && (
                  <>
                    <a
                      className="text-muted-foreground underline-offset-2 hover:underline"
                      href={shareUrl(s.share_token, s.workspace)!}
                      target="_blank"
                      rel="noreferrer"
                    >
                      Open
                    </a>
                    <Button
                      variant="link-muted" size="inline"
                      onClick={() => void copy(shareUrl(s.share_token!, s.workspace)!, s.share_token!)}
                    >
                      {copied === s.share_token ? "Copied!" : "Copy link"}
                    </Button>
                    {s.is_owner && (
                      <Button
                        variant="link-muted" size="inline"
                        onClick={() => onRotate(s.slug)}
                        title="Invalidate the current link and mint a new one"
                      >
                        Rotate
                      </Button>
                    )}
                  </>
                )}
                {s.is_owner && (
                  <>
                    <Button
                      variant="link-muted" size="inline"
                      onClick={() => onToggle(s)}
                    >
                      {s.visibility === "link" ? "Make private" : "Make link"}
                    </Button>
                    <Button
                      variant="link-danger" size="inline"
                      onClick={() => onDelete(s.slug)}
                    >
                      Delete
                    </Button>
                  </>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
