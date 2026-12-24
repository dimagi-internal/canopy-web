import { useEffect, useState } from "react";
import { MoreHorizontal } from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogTitle,
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "canopy-ui/ui";
import type { ToolRowsView, TypingVisibility } from "canopy-ui/chat";
import { copyText } from "canopy-ui/lib";
import { scopedPath } from "@/lib/scopedLinks";
import { slackLabel } from "@/lib/slackLinks";
import { SlackThreadMenuItems, type SlackThread } from "./SlackThreadMenuItems";
import { AskAboutSessionPanel } from "./AskAboutSession";
import { ChatPeoplePanel } from "./ChatPeople";
import { ShareToSlackForm } from "./ShareToSlack";
import { ShareSecretForm } from "./ShareSecret";
import { MoveWorkspaceForm, type MoveTarget } from "./MoveWorkspaceForm";
import { MemoryDots, SessionMemoryPanel, memorySummary, type SessionMemoryControl } from "./SessionMemoryToggles";
import { SessionLearningPanel, useSessionLearning } from "./SessionLearning";
import { SessionInfoPanel } from "./SessionInfoPanel";
import { SessionReviewPanel, useSessionReviewOffer } from "./SessionReview";

const TYPING_LABEL: Record<TypingVisibility, string> = { live: "My text", typing: "Typing…", hidden: "Nothing" };

/** A section heading in the menu: small caps, so it reads as a heading above its items. */
function MenuSection({ children }: { children: React.ReactNode }) {
  return (
    <DropdownMenuLabel className="pl-8 pt-2 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
      {children}
    </DropdownMenuLabel>
  );
}

/**
 * Everything you can DO to a chat, behind one button.
 *
 * The chat header holds none of the actions (Every reply, People, Share to
 * Slack, Close session, Reset from transcript): on a phone they take two rows
 * and push the page sideways. None of them is
 * something you do while reading a conversation, so they live here. The header
 * keeps what you read: the title and whether the agent is working.
 *
 * "Load all messages"/"Load full session" live here for the same reason: a strip PINNED above the transcript
 * whenever the server holds more history than is loaded would show on most old
 * sessions — a bar for a control you almost never tap. The warning it can also carry (history unavailable —
 * runner offline) stays inline on the transcript, because that one is a fact
 * about what you're reading, not an action to take.
 *
 * Your memory in this conversation lives here too: a
 * chip in the header would give a setting you rarely change top billing. The item
 * carries its dots (green working, red not) so the state is one tap away.
 *
 * "Learning…" is the person's own control over canopy learning from this session:
 * remove it (or let it back in) and say which project it belongs to. It shows only
 * to a person who is in the session — the route answers anyone else 404 or 403.
 *
 * Session info sits with People: both are about the conversation rather than
 * something you do to it — who is in it, and where it came from. "Copy join
 * link" sits with them too: the chat's workspace address, which a teammate opens
 * to join live. The link is no grant — People decides who it lets in.
 *
 * Opening or closing every tool call at once lives here too: a bar
 * pinned above the transcript would take a row on a phone and is rarely used.
 *
 * Grouped under headings (see the comment in the menu); the last items, set
 * apart, cannot be undone: Reset replaces the transcript, Close deletes the emdash
 * task, and Delete removes what canopy stores of the session for good.
 */
export function ChatSessionMenu({
  sessionId,
  agentSlug,
  myRole,
  canAddPeople = false,
  notifyEveryCompletion,
  onToggleNotify,
  shareDisabledReason,
  onShare,
  showLoadAll,
  onLoadAll,
  loadingAll,
  showLoadFull,
  onLoadFull,
  loadingFull,
  onReset,
  resetting,
  onClose,
  closing,
  onDeleteContent,
  deletingContent,
  typingVisibility,
  onTypingVisibilityChange,
  slackThread,
  onDetachSlack,
  detachingSlack,
  workspace,
  moveTargets,
  onMove,
  memory,
  toolRows,
  onToolRowsChange,
  askAboutLabel,
}: {
  sessionId: string;
  /** The agent this chat is with: Share secret offers its vault for a declared name. */
  agentSlug?: string | null;
  myRole: string | null;
  canAddPeople?: boolean;
  /** Undefined until the session has loaded: the toggle is hidden until then. */
  notifyEveryCompletion?: boolean;
  onToggleNotify: () => void;
  /** Why the session cannot take a message now; sharing to Slack IS a message. */
  shareDisabledReason?: string;
  onShare: (command: string) => Promise<void>;
  /** The server holds more than is loaded — see `hasMoreBefore` in ChatPage. */
  showLoadAll?: boolean;
  onLoadAll?: () => void;
  loadingAll?: boolean;
  /** See `shouldShowLoadFull` in chatPageLogic.ts. */
  showLoadFull?: boolean;
  onLoadFull?: () => void;
  loadingFull?: boolean;
  onReset: () => void;
  resetting: boolean;
  onClose: () => void;
  closing: boolean;
  /** Permanently delete this session's stored words. Omitted unless it is yours to delete. */
  onDeleteContent?: () => void;
  deletingContent?: boolean;
  /** Both undefined for a viewer (nothing to choose) — the section hides. */
  typingVisibility?: TypingVisibility;
  onTypingVisibilityChange?: (visibility: TypingVisibility) => void;
  /** The Slack thread this session is connected to, or null/undefined when none. */
  slackThread?: SlackThread | null;
  /** Disconnect from that thread. Omitted for someone who can't act in the session. */
  onDetachSlack?: () => void;
  detachingSlack?: boolean;
  /** The workspace the session is filed in now. */
  workspace?: string;
  /** Workspaces you could move it to. "Move to workspace…" shows only when the
   *  session is yours to move AND there is somewhere else to put it. */
  moveTargets?: MoveTarget[];
  onMove?: (workspace: string) => Promise<void>;
  /** Agent memory for this session; null/undefined hides the item. */
  memory?: SessionMemoryControl | null;
  /** Every tool call open, closed, or each as you left it; both omitted hides the section. */
  toolRows?: ToolRowsView;
  onToolRowsChange?: (view: ToolRowsView) => void;
  /** The title a link to this session carries into another agent's chat; omitted hides
   *  "Ask an agent about this…" (a private conversation, or one still loading). */
  askAboutLabel?: string;
}) {
  const [panel, setPanel] = useState<
    "people" | "info" | "slack" | "secret" | "move" | "memory" | "review" | "learning" | "ask" | null
  >(null);
  const [learning, setLearning] = useSessionLearning(sessionId);
  const [reviewOffer, setReviewOffer] = useSessionReviewOffer(sessionId, myRole === "owner");
  const [copied, setCopied] = useState<"yes" | "blocked" | null>(null);
  useEffect(() => {
    if (!copied) return;
    const t = window.setTimeout(() => setCopied(null), 1500);
    return () => window.clearTimeout(t);
  }, [copied]);
  const joinUrl = workspace ? `${window.location.origin}${scopedPath(workspace, `/sessions/${sessionId}`)}` : null;
  const canMove = Boolean(onMove && workspace && moveTargets && moveTargets.some((t) => t.slug !== workspace));
  // Every item is inset to the checkbox item's gutter, so the list is one column.

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger
          data-testid="chat-session-menu"
          aria-label="Session actions"
          title="Session actions"
          className="flex min-h-11 min-w-11 items-center justify-center rounded-md border border-border bg-card text-foreground-secondary hover:bg-muted sm:min-h-8 sm:min-w-8"
        >
          <MoreHorizontal className="h-4 w-4" />
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="max-h-[calc(100dvh-5rem)] w-60 overflow-y-auto">
          {/* Sections, top to bottom: how you hear about and appear in this chat; the
              conversation itself; Slack; how the transcript is drawn; then the ones that can't be
              undone (Reset, Close, Delete), set apart and unheaded. A new item goes in the section it is about, not at the end. */}
          {(notifyEveryCompletion !== undefined || (typingVisibility != null && onTypingVisibilityChange != null)) && (
            <>
              <MenuSection>Your settings</MenuSection>
              {notifyEveryCompletion !== undefined && (
                <DropdownMenuCheckboxItem
                  data-testid="notify-every-completion"
                  checked={notifyEveryCompletion}
                  onCheckedChange={() => onToggleNotify()}
                >
                  Notify on every reply
                </DropdownMenuCheckboxItem>
              )}
              {typingVisibility != null && onTypingVisibilityChange != null && (
                <DropdownMenuSub>
                  <DropdownMenuSubTrigger inset data-testid="typing-visibility">
                    <span className="flex w-full items-center justify-between gap-2">
                      Others see while you type
                      <span className="text-[12px] text-muted-foreground">{TYPING_LABEL[typingVisibility]}</span>
                    </span>
                  </DropdownMenuSubTrigger>
                  <DropdownMenuSubContent>
                    <DropdownMenuRadioGroup
                      value={typingVisibility}
                      onValueChange={(value) => onTypingVisibilityChange(value as TypingVisibility)}
                    >
                      <DropdownMenuRadioItem value="live">My text</DropdownMenuRadioItem>
                      <DropdownMenuRadioItem value="typing">Typing…</DropdownMenuRadioItem>
                      <DropdownMenuRadioItem value="hidden">Nothing</DropdownMenuRadioItem>
                    </DropdownMenuRadioGroup>
                  </DropdownMenuSubContent>
                </DropdownMenuSub>
              )}
              <DropdownMenuSeparator />
            </>
          )}
          <MenuSection>Session</MenuSection>
          <DropdownMenuItem inset onClick={() => setPanel("people")}>People…</DropdownMenuItem>
          {joinUrl && (
            <DropdownMenuItem
              inset
              data-testid="copy-join-link"
              title="The link a teammate opens to join this session live. It lets in only the people this session is given to (People…)."
              // Stays open so the item can say it worked.
              closeOnClick={false}
              onClick={() => void copyText(joinUrl).then((ok) => setCopied(ok ? "yes" : "blocked"))}
            >
              {copied === "yes" ? "Join link copied" : copied === "blocked" ? "Clipboard blocked here" : "Copy join link"}
            </DropdownMenuItem>
          )}
          <DropdownMenuItem inset data-testid="session-info-item" onClick={() => setPanel("info")}>
            Session info…
          </DropdownMenuItem>
          {workspace && askAboutLabel && (
            <DropdownMenuItem inset data-testid="ask-about-item" onClick={() => setPanel("ask")}>
              Ask an agent about this…
            </DropdownMenuItem>
          )}
          {memory && (
            <DropdownMenuItem
              inset
              data-testid="session-memory"
              aria-label={`Memory… ${memorySummary(memory)}`}
              onClick={() => setPanel("memory")}
            >
              <span className="flex w-full items-center justify-between gap-2">
                Memory…
                <span className="text-[12px] text-muted-foreground">
                  <MemoryDots memory={memory} />
                </span>
              </span>
            </DropdownMenuItem>
          )}
          {learning && (
            <DropdownMenuItem inset data-testid="session-learning" onClick={() => setPanel("learning")}>
              <span className="flex w-full items-center justify-between gap-2">
                Learning…
                {learning.excluded && <span className="text-[12px] text-muted-foreground">removed</span>}
              </span>
            </DropdownMenuItem>
          )}
          {reviewOffer && (
            <DropdownMenuItem inset data-testid="session-review" onClick={() => setPanel("review")}>
              {reviewOffer.ask ? `${reviewOffer.name} is reviewing this…` : `Ask ${reviewOffer.name} to review this…`}
            </DropdownMenuItem>
          )}
          <DropdownMenuItem inset data-testid="share-secret" onClick={() => setPanel("secret")}>
            Secrets…
          </DropdownMenuItem>
          {canMove && (
            <DropdownMenuItem inset data-testid="move-workspace" onClick={() => setPanel("move")}>
              Move to workspace…
            </DropdownMenuItem>
          )}
          <DropdownMenuSeparator />
          <MenuSection>{slackThread ? `Slack · ${slackLabel(slackThread)}` : "Slack"}</MenuSection>
          {slackThread && (
            <SlackThreadMenuItems thread={slackThread} onDetach={onDetachSlack} detaching={detachingSlack} />
          )}
          <DropdownMenuItem
            inset
            data-testid="connect-slack"
            disabled={Boolean(shareDisabledReason)}
            title={shareDisabledReason || undefined}
            onClick={() => setPanel("slack")}
          >
            {slackThread ? "Share to another channel…" : "Connect to Slack…"}
          </DropdownMenuItem>
          {((toolRows != null && onToolRowsChange != null) || showLoadAll || showLoadFull) && (
            <>
              <DropdownMenuSeparator />
              <MenuSection>View</MenuSection>
            </>
          )}
          {/* Two switches over the rows' own open/closed state: on forces every tool call open (or
              closed); off puts the choice back to each row's own. */}
          {toolRows != null && onToolRowsChange != null && (
            <>
              <DropdownMenuCheckboxItem
                data-testid="tool-rows-all"
                checked={toolRows === "all"}
                onCheckedChange={(on) => onToolRowsChange(on ? "all" : "default")}
              >
                Expand all tool calls
              </DropdownMenuCheckboxItem>
              <DropdownMenuCheckboxItem
                data-testid="tool-rows-none"
                checked={toolRows === "none"}
                onCheckedChange={(on) => onToolRowsChange(on ? "none" : "default")}
              >
                Collapse all tool calls
              </DropdownMenuCheckboxItem>
            </>
          )}
          {showLoadAll && (
            <DropdownMenuItem inset disabled={loadingAll} onClick={onLoadAll} data-testid="menu-load-all">
              {loadingAll ? "Loading…" : "Load all messages"}
            </DropdownMenuItem>
          )}
          {showLoadFull && (
            <DropdownMenuItem inset disabled={loadingFull} onClick={onLoadFull} data-testid="menu-load-full">
              {loadingFull ? "Loading…" : "Load full session"}
            </DropdownMenuItem>
          )}
          <DropdownMenuSeparator />
          <DropdownMenuItem inset disabled={resetting} onClick={onReset} data-testid="menu-reset">
            {resetting ? "Resetting…" : "Reset from transcript"}
          </DropdownMenuItem>
          <DropdownMenuItem
            inset
            disabled={closing}
            onClick={onClose}
            className="text-destructive data-[highlighted]:text-destructive"
          >
            {closing ? "Closing…" : "Close session"}
          </DropdownMenuItem>
          {onDeleteContent && (
            <DropdownMenuItem
              inset
              data-testid="delete-session-content"
              disabled={deletingContent}
              onClick={onDeleteContent}
              className="text-destructive data-[highlighted]:text-destructive"
            >
              {deletingContent ? "Deleting…" : "Delete this session's content"}
            </DropdownMenuItem>
          )}
        </DropdownMenuContent>
      </DropdownMenu>

      <Dialog open={panel !== null} onOpenChange={(open: boolean) => !open && setPanel(null)}>
        <DialogContent className={`w-[calc(100%-2rem)] ${panel === "info" ? "max-w-2xl" : "max-w-md"} bg-card`}>
          <DialogTitle className="text-sm font-semibold text-foreground">
            {panel === "people"
              ? "People"
              : panel === "info"
                ? "Session info"
              : panel === "ask"
                ? "Ask an agent about this session"
              : panel === "memory"
                ? "Your memory in this conversation"
              : panel === "learning"
                ? "Learning from this session"
              : panel === "review"
                ? `Ask ${reviewOffer?.name ?? "a coach"} to review this`
              : panel === "secret"
                ? "Secrets"
                : panel === "move"
                  ? "Move to workspace"
                  : "Connect to Slack"}
          </DialogTitle>
          {panel === "review" && reviewOffer && (
            <SessionReviewPanel sessionId={sessionId} offer={reviewOffer} onChange={setReviewOffer} />
          )}
          {panel === "secret" && (
            <ShareSecretForm sessionId={sessionId} agentSlug={agentSlug} onDone={() => setPanel(null)} />
          )}
          {panel === "memory" && memory && (
            <div className="text-[12px]">
              <SessionMemoryPanel memory={memory} />
            </div>
          )}
          {panel === "learning" && learning && (
            <SessionLearningPanel sessionId={sessionId} workspace={workspace} state={learning} onChange={setLearning} />
          )}
          {panel === "people" && <ChatPeoplePanel sessionId={sessionId} myRole={myRole} canAddPeople={canAddPeople} />}
          {panel === "ask" && workspace && askAboutLabel && (
            <AskAboutSessionPanel
              session={{ id: sessionId, workspace }}
              label={askAboutLabel}
              onDone={() => setPanel(null)}
            />
          )}
          {panel === "info" && <SessionInfoPanel sessionId={sessionId} />}
          {panel === "move" && canMove && (
            <MoveWorkspaceForm
              current={workspace!}
              targets={moveTargets!}
              onMove={onMove!}
              onDone={() => setPanel(null)}
            />
          )}
          {panel === "slack" && (
            <>
              <p className="text-[12px] text-muted-foreground">
                The session summarizes what it's doing and posts it to the channel.
              </p>
              <ShareToSlackForm onShare={onShare} onDone={() => setPanel(null)} />
            </>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}
