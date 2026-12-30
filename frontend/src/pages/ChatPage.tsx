import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Button, Loading } from 'canopy-ui/ui'
import { SessionAudienceLine } from '@/components/SessionAudienceLine'
import { useParams } from 'react-router-dom'
import {
  appResourceUpdate,
  ChatPanel,
  createAppResourceUpdates,
  PlacementBanner,
  MenuPrompt,
  useSessionSocket,
  useTurnView,
  type SecretRequestHost,
  type ToolRowsView,
} from 'canopy-ui/chat'
import { renderChatMarkdown } from '@/components/chat/renderChatMarkdown'
import { SecretSealCard } from '@/components/vault/SecretSealCard'
import { wsUrl } from '@/lib/wsUrl'
import {
  cancelMove,
  getSession,
  attachSession,
  detachSession,
  sendMessage,
  CALLER_CONVERSATION,
  appHostFor,
  declineJoinRequest,
  listJoinRequests,
  setAsideMyKeyCopy,
  type ChatSession,
  type JoinRequest,
} from '@/api/chat'
import { ChatSessionMenu } from '@/components/chat/ChatSessionMenu'
import { OwnChatNotes } from '@/components/chat/OwnChatNotes'
import { ParentSessionLink } from '@/components/chat/ParentSessionLink'
import { OpenInSlackButton } from '@/components/chat/OpenInSlackButton'
import { SlackReplyNote } from '@/components/chat/SlackReplyNote'
import { SlackThreadChip } from '@/components/chat/SlackThreadChip'
import { MessageContextMenu } from '@/components/chat/MessageContextMenu'
import { useSessionMemory } from '@/components/chat/SessionMemoryToggles'
import { TitleInput } from '@/components/chat/TitleInput'
import { SessionStatusChip } from '@/components/chat/SessionStatusChip'
import { runsInLabel } from '@/lib/vocabulary'
import { sessionTargetLabel } from '@/components/chat/sessionTargetLabel'
import { menuBlocksComposer, restToKitMessage, sendBlockReason, shouldShowLoadFull } from './chatPageLogic'
import { PRIVATE_NO_KEY, useAttachments, type PrivateFiles } from './chat/useAttachments'
import { sealedAttachmentHost, useSealedAttachments } from '@/components/chat/SealedAttachments'
import { SealedConversationBanner, sealedAppHost } from '@/components/chat/SealedConversationBanner'
import { DelayedMark } from '@/components/sessions/DelayedMark'
import { PrivateConversationNote } from '@/components/chat/PrivateConversationNote'
import { PrivateConversationGate } from '@/components/chat/PrivateConversationGate'
import { MOVE_EVENT, MoveNote } from '@/components/chat/MoveNote'
import { JoinRequests, joinRequestsFrame, type JoinRequestActions } from '@/components/chat/JoinRequests'
import { addPerson } from '@/components/chat/ChatPeople'
import { usePersonTrust } from '@/vault/PersonTrustPrompt'
import { privateTitle } from '@/components/chat/privateConversation'
import { useVaultUnlock } from '@/vault/useVaultUnlock'
import { useSealedConversation } from '@/vault/useSealedConversation'
import type { ConversationKey, SealedKey } from '@/vault/sealedChat'
import { ROTATED_EVENT, continueRotation, rotateKey, rotationPending } from '@/vault/conversationRotation'
import { useMenuAnswer } from './chat/useMenuAnswer'
import { useMessageFork } from './chat/useMessageFork'
import { useRunnerPlacement } from './chat/useRunnerPlacement'
import { useSessionActions } from './chat/useSessionActions'
import { useSessionMeta } from './chat/useSessionMeta'
import { useSlashCommands } from './chat/useSlashCommands'
import { CanopyAIButton } from '@/widget/CanopyAIButton'
import { useTranscriptPaging } from './chat/useTranscriptPaging'
import { useTailCheck } from './chat/useTailCheck'
import { COMPOSER_REFUSED, usePreviewRefusal } from './chat/usePreviewRefusal'
import { RefusalNotice } from '@/components/chat/RefusalNotice'
import { CallerConversationNote, callerConversationLabel } from '@/components/chat/CallerConversationNote'
import { useContinueAsYourself } from './chat/useContinueAsYourself'
import { ApiError } from '@/api/problem'
import { SessionLoadFailed, SessionUnavailable } from '@/components/chat/SessionUnavailable'
import { openInBrowser, passkeysWorkHere } from '@/auth/passkeyHere'
import { useAuth } from '@/auth/AuthProvider'
import { cachedMessages, rememberMessages } from './chat/sessionCache'
import { scopedPath } from '@/lib/scopedLinks'
import { setOpenSessionPath } from '@/presence/openSession'
import { readableSessionTitle, UNTITLED_SESSION } from '@/components/chat/sessionDisplayTitle'

/**
 * One session's live chat, the right pane of /ide/:id. Wires canopy's
 * WebSocket URL + REST session-meta/history/liveness + react-markdown into the
 * reusable `canopy-ui/chat` ChatPanel. All live chat state lives in
 * `useSessionSocket`; this supplies seams (attach/detach, scroll-back,
 * full backfill, running/idle) + a minimal title shell.
 *
 * `onLeave`: closing a session opens the next one in the tree instead of
 * going back. `sessionPath` is where another session opens (a fork made here).
 */
// Why Share to Slack is off in a sensitive conversation (the server refuses it too).
const SENSITIVE_NO_SHARE = 'A sensitive conversation is never shared to Slack.'

/** The chat, behind the private-conversation interstitial: a sensitive conversation
 *  is opened on purpose, and someone not in it may only ask to be added. */
export function ChatPage(props: Parameters<typeof ChatPageInner>[0] = {}) {
  const { id = '' } = useParams()
  return (
    <PrivateConversationGate key={id} sessionId={id}>
      <ChatPageInner {...props} />
    </PrivateConversationGate>
  )
}

function ChatPageInner({
  onLeave,
  sessionPath,
  editTitle = false,
  onTitleChange,
}: {
  onLeave?: (relayed: boolean) => void
  sessionPath?: (s: ChatSession) => string
  /** Open with the title already being renamed — /ide's just-created session. */
  editTitle?: boolean
  /** A rename landed, from here or anywhere else (the socket says so). */
  onTitleChange?: () => void
} = {}) {
  const { id = '' } = useParams()
  // A sensitive conversation's Views get their call input decrypted here, with the
  // conversation key once it is open (`sealed`, below).
  const sealedKeyRef = useRef<ConversationKey | null>(null)
  // A host's `resources/updated`, relayed on the socket, fanned out to the Views.
  const appUpdates = useMemo(() => createAppResourceUpdates(), [])
  // Whether the conversation key is open in this tab: a View loads again when it opens.
  const [keyOpen, setKeyOpen] = useState(false)
  // Every tool call open or closed at once, chosen from the ⋯ menu.
  const [toolRows, setToolRows] = useState<ToolRowsView>('default')
  const appHost = useMemo(
    () => sealedAppHost(appHostFor(id, appUpdates), () => sealedKeyRef.current, keyOpen), [id, appUpdates, keyOpen])
  // The agent asked for one of its secrets: a card that seals it in this
  // browser. Once stored, a value-free note tells the agent to carry on.
  const secretRequestHost = useMemo<SecretRequestHost>(() => ({
    render: (ref) => (
      <SecretSealCard key={ref.id} slug={ref.agent} name={ref.name} requestId={ref.id}
        onStored={(n) => void sendMessage(id, `${n} is stored for ${ref.agent} — sealed in my browser; `
          + 'resolve it the usual way.').catch(() => undefined)} />
    ),
  }), [id])
  const onTitleChangeRef = useRef(onTitleChange)
  onTitleChangeRef.current = onTitleChange
  // Your memory in this session lives in the ⋯ menu; null hides it.
  const memory = useSessionMemory(id)
  // Session meta seeds the scroll-back cursor (the WS `session.state` snapshot
  // doesn't carry it — it's frozen to the tail page it was built from). Called
  // once the fetch lands, after `paging` below exists.
  const { meta, setMeta, metaError, metaUnavailable, retryMeta, agentName } = useSessionMeta(id, (m) => paging.seed(m))
  // Who is asking to join this private conversation, as the socket last said.
  const [liveJoinRequests, setLiveJoinRequests] = useState<JoinRequest[] | null>(null)

  // A message refused because this is a caller's conversation (it became one after this page read the
  // preview): the words go back in the box and the preview is asked again, which offers the way on.
  const mine = useContinueAsYourself(id, sessionPath)
  const [refusedSends, setRefusedSends] = useState(0)
  const { returnWords } = mine
  const onRefused = useCallback((code: string, text: string) => {
    if (code !== CALLER_CONVERSATION) return
    returnWords(text)
    setRefusedSends((n) => n + 1)
  }, [returnWords])

  const moveReads = useRef(0)
  const readMove = useCallback(() => {
    const mine = ++moveReads.current   // two reads may answer out of order: the last asked counts
    return getSession(id).then((m) => {
      if (mine === moveReads.current) setMeta((prev) => (prev ? { ...prev, move: m.move } : prev))
    })
  }, [id, setMeta])
  // AG-UI on the wire, canopy frames in memory: `fromAgui` turns the protocol
  // back into the same `WsEvent`s the reducer has always consumed, and
  // `agui.test.ts` proves the reducer reaches identical state either way.
  const socket = useSessionSocket({
    sessionId: id,
    wsUrl,
    protocol: 'ag-ui',
    // A private conversation's draft stays in this browser until it is sent.
    localDrafts: Boolean(meta?.sensitive),
    // `app.resource_updated`: a resource a View subscribed to changed at its host.
    // `session.join_requests`: someone asked to join (or was answered), live.
    // `session.move`: a move to another machine waits, was cancelled or failed.
    onUnknownEvent: useCallback((frame: { event: string; data?: unknown }) => {
      const update = appResourceUpdate(frame)
      if (update) appUpdates.emit(update.toolCallId, update.uri)
      const asking = joinRequestsFrame(frame)
      if (asking) setLiveJoinRequests(asking)
      if (frame.event === MOVE_EVENT) readMove().catch(() => {})
    }, [appUpdates, readMove]),
    // A socket send with no receipt is resent here, under the same client_id,
    // so it cannot become a second turn (see canopy-ui's sendChat).
    resendOverHttp: useCallback(
      (text: string, clientId: string, signal: AbortSignal) => sendMessage(id, text, clientId, undefined, false, signal).catch((err: unknown) => {
        if (err instanceof ApiError) onRefused(err.code, text)
        throw err
      }),
      [id, onRefused],
    ),
    onSendRefused: useCallback(
      (refused: { code: string; text: string }) => onRefused(refused.code, refused.text), [onRefused]),
    // A rename made elsewhere (the /ide list, another tab, autotitle): the frame
    // carries the new title. A server that sends none gets the title re-read.
    onTitleUpdated: useCallback((title?: string) => {
      if (typeof title === 'string') {
        setMeta((prev) => (prev ? { ...prev, title } : prev))
      } else {
        getSession(id)
          .then((m) => setMeta((prev) => (prev ? { ...prev, title: m.title } : prev)))
          .catch(() => {})
      }
      onTitleChangeRef.current?.()
    }, [id, setMeta]),
  })

  // A sensitive conversation arrives sealed: the words are opened here, with the
  // person's vault key, and nowhere else (vault/sealedChat.ts).
  const vault = useVaultUnlock()
  // Before its key is wrapped to someone new to this browser: their fingerprint, checked.
  const personTrust = usePersonTrust()
  const sealed = useSealedConversation(
    (meta?.sealed_key ?? null) as SealedKey | null, socket.state.messages, vault.unlock)
  // Adding someone who asked is this browser's act: it wraps them the conversation key.
  const joinActions = useMemo<JoinRequestActions>(() => ({
    list: () => listJoinRequests(id),
    add: (email) => addPerson(id, email, 'editor', vault.unlock, undefined, personTrust.confirm),
    decline: declineJoinRequest,
  }), [id, vault.unlock, personTrust.confirm])
  sealedKeyRef.current = sealed.key
  // A key rotation left unfinished (this browser closed halfway, or someone else's): once
  // this browser holds both keys it carries the re-seal on, quietly (vault/conversationRotation.ts).
  const resumedFor = useRef<string | null>(null)
  const rotationKey = sealed.key
  const rotating = rotationPending((meta?.sealed_key ?? null) as SealedKey | null)
  useEffect(() => {
    if (!rotating || !rotationKey?.previous?.length || resumedFor.current === id) return
    resumedFor.current = id
    void continueRotation(id, rotationKey).catch(() => undefined)
  }, [id, rotating, rotationKey])
  // A rotation campaign wants this conversation's key changed: the first of its people to open
  // it here changes it (and re-seals its history), as People → "Rotate this conversation's key"
  // would; when the campaign requires it, nothing new is taken until then.
  const campaignFor = useRef<string | null>(null)
  const sealedKeyMeta = (meta?.sealed_key ?? null) as SealedKey | null
  const campaign = meta?.sealed_key?.campaign_rotation ?? null
  useEffect(() => {
    if (!campaign || campaign.pending || !sealedKeyMeta || !rotationKey || campaignFor.current === id) return
    campaignFor.current = id
    void rotateKey(id, sealedKeyMeta, vault.unlock, personTrust.confirm).catch(() => undefined)
  }, [id, campaign, sealedKeyMeta, vault.unlock, personTrust.confirm, rotationKey])
  // This browser rotated the key (People): read the new `sealed_key`, so new rows open here.
  useEffect(() => {
    const onRotated = (e: Event) => {
      if ((e as CustomEvent<{ sessionId?: string }>).detail?.sessionId !== id) return
      void getSession(id)
        .then((m) => setMeta((prev) => (prev ? { ...prev, sealed_key: m.sealed_key } : prev)))
        .catch(() => undefined)
    }
    window.addEventListener(ROTATED_EVENT, onRotated)
    return () => window.removeEventListener(ROTATED_EVENT, onRotated)
  }, [id, setMeta])
  // A private conversation's file is sealed here to its people (vault/sealedFiles.ts) as
  // well as uploaded for the agent's one turn; with no key to seal to, it is refused.
  const sealTarget = meta?.sensitive ? meta.sealed_key ?? null : null
  // Who you are, before the socket's snapshot says so: the transcript paints first
  // from this tab's cache or the REST tail, and with no viewer id every line you
  // wrote drew on the left as someone else's until the snapshot moved it right.
  const signedInId = useAuth().user?.user_id ?? null
  const meId = socket.state.current_user_id ?? signedInId
  const privateFiles = useMemo<PrivateFiles | null>(
    () => (sealTarget && meId != null
      ? { target: { conversation: sealTarget.conversation, public_jwk: sealTarget.public_jwk },
          userId: meId }
      : null),
    [sealTarget, meId])
  const { attachments, attach, remove: removeAttachment, clear: clearAttachments } =
    useAttachments(id, meta?.sensitive && !privateFiles ? PRIVATE_NO_KEY : undefined, privateFiles)
  // Its sent files, under the lines they went with: "Attachment" until the key opens.
  const userLines = socket.state.messages.filter((m) => m.role === 'user').length
  const sealedFiles = useSealedAttachments(id, Boolean(meta?.sensitive), userLines)
  const attachmentHost = useMemo(
    () => sealedAttachmentHost(sealedFiles, sealed.key, () => void sealed.unlock()),
    [sealedFiles, sealed.key, sealed.unlock])
  const keyIsOpen = Boolean(sealed.key)
  useEffect(() => setKeyOpen(keyIsOpen), [keyIsOpen])
  const panelState = useMemo(
    () => (sealed.messages === socket.state.messages ? socket.state : { ...socket.state, messages: sealed.messages }),
    [socket.state, sealed.messages],
  )

  const paging = useTranscriptPaging(id, socket.prependMessages, socket.state.has_more_before)
  useTailCheck(id, socket.state, socket.resyncTail)

  // Paint before the socket's snapshot lands: from this tab's last copy of the chat
  // (`sessionCache`) at once, else from the REST detail's tail as soon as it is read.
  // The snapshot then replaces either (`session.state`), so nothing here is ever the
  // record; it only fills the wait. Never for a private conversation, which reads
  // back only through its sealed path and is never cached.
  const { prependMessages } = socket
  useEffect(() => {
    const cached = cachedMessages(id)
    if (cached) prependMessages(cached)
  }, [id, prependMessages])
  // Not `!socket.connected`: the socket opens well before its snapshot (that is
  // the slow part, ~0.6s on labs against ~0.2s for the REST read), and an empty
  // transcript is what "no snapshot yet" looks like — REST and the snapshot hold the
  // same tail (tests/test_transcript_parity.py), so an empty one stays empty.
  const restTail = meta && !meta.sensitive ? meta.messages : null
  const noTranscriptYet = socket.state.messages.length === 0
  useEffect(() => {
    if (restTail?.length && noTranscriptYet) prependMessages(restTail.map(restToKitMessage))
  }, [restTail, noTranscriptYet, prependMessages])
  // …and keep that copy current for next time, once the socket has spoken for it.
  const live = socket.connected && meta !== null && !meta.sensitive
  useEffect(() => {
    if (live && socket.state.messages.length) rememberMessages(id, socket.state.messages)
  }, [id, live, socket.state.messages])
  const placement = useRunnerPlacement(id, meta, setMeta, socket.state.turn_status)
  const { boundOffline, boundRunner, boundPaused } = placement
  const fork = useMessageFork(id, meta?.runner_name, placement.fleetRunners, panelState.messages, sessionPath)
  const menuAnswer = useMenuAnswer(id, socket.state.menu, socket.state.activity)
  const { pendingAnswer, menuHidden, visibleMenu } = menuAnswer
  const actions = useSessionActions({ sessionId: id, meta, setMeta, onLeave, onTitleChange, editTitle })
  const slashCommands = useSlashCommands(
    id, meta, `${meta?.runner_name ?? ''}|${socket.state.messages.length > 0}`)

  // Attach-on-open / detach-on-unmount. The server's attach counter floors at
  // 0 rather than going negative, so a detach that lands BEFORE its paired
  // attach is silently absorbed — the attach then still increments, leaving
  // the count stuck net +1 and a runner-bound session's `stream_desired`
  // never clears. These are fire-and-forget HTTP calls with no other
  // ordering guarantee, so we chain the detach off the attach promise
  // (`.finally`, not `.then`/`.catch`, so a failed attach still detaches):
  // the detach request is never even issued until the attach one has
  // settled, which makes the wrong-order race structurally impossible.
  // React StrictMode's mount/unmount/remount double-invoke is fine here —
  // each attach/detach pair is still strictly ordered within itself.
  useEffect(() => {
    if (!id) return
    const attached = attachSession(id).catch(() => {
      /* non-fatal: a failed attach just means no bound runner to notify */
    })
    return () => {
      void attached.finally(() => {
        void detachSession(id).catch(() => {
          /* non-fatal */
        })
      })
    }
  }, [id])

  // Before you type: would the rule let you take a turn here? The preview says why
  // not and how to fix it, in the server's own words (apps/agents/refusals.py). It
  // only ever adds a refusal: if it cannot be read, the server still decides on send.
  const refusal = usePreviewRefusal(id, `${meta?.my_role}|${meta?.content_deleted_at}|${meta?.cli}|${refusedSends}`)
  // Not yours to write in, but yours to carry on: the composer starts a session of your own instead.
  const callers = refusal?.code === CALLER_CONVERSATION
  const callerLabel = callers ? callerConversationLabel(refusal.caller, agentName || 'this agent') : null

  // The composer refuses rather than queueing — see sendBlockReason.
  // A viewer was given this chat to read (canopy_sessions.access); the server
  // refuses their send with a 403, so say so here instead of letting it bounce.
  // The notice above the input says why and how to fix it; the input only points at it.
  const disabledReason = callers
    ? undefined
    : refusal
    ? COMPOSER_REFUSED
    : meta?.content_deleted_at
    ? "This session's content was permanently deleted. Start a new session to carry on."
    : meta?.my_role === 'viewer'
      ? "You were given this chat as a viewer, so you can read it but not send."
      : sendBlockReason({
          runnerName: placement.runnerName,
          boundOffline,
          paused: boundPaused,
          blockedOnMenu: menuBlocksComposer(visibleMenu),
        })
  // "Others see" lives in the ⋯ menu: an owner/editor has a composer for it to
  // describe; a viewer does not.
  const canEditTypingVisibility = actions.canManage
  const canDetachSlack = actions.canManage
  const canRename = actions.canManage

  // Until the socket's snapshot lands the transcript is not empty, it is
  // unknown: "Start the conversation" over a session still loading reads as a
  // blank chat.
  const contentDeleted = Boolean(meta?.content_deleted_at)
  const loadingTranscript = !contentDeleted && !socket.synced && socket.state.messages.length === 0
  const emptyState = useMemo(
    () =>
      contentDeleted ? (
        <div
          className="flex h-full flex-col items-center justify-center p-8 text-center text-sm text-muted-foreground"
          data-testid="chat-content-deleted"
        >
          This session's content was permanently deleted.
        </div>
      ) : loadingTranscript ? (
        <div
          className="flex h-full flex-col items-center justify-center gap-3 p-8 text-center text-sm text-muted-foreground"
          aria-busy="true"
          data-testid="chat-loading"
        >
          <span className="h-6 w-6 animate-spin rounded-full border-2 border-muted border-t-primary" aria-hidden="true" />
          <Loading inline label="Loading the conversation…" />
        </div>
      ) : refusal ? (
        // Not "type a message below": the note above the composer says why you can't, and how to fix it.
        <div className="flex h-full flex-col items-center justify-center gap-1 p-8 text-center text-sm text-muted-foreground"
          data-testid="chat-empty-refused">
          <div className="text-foreground">No messages yet</div>
        </div>
      ) : (
        <div className="flex h-full flex-col items-center justify-center gap-1 p-8 text-center text-sm text-muted-foreground">
          <div className="text-foreground">Start the conversation</div>
          <div className="text-xs">Type a message below to begin.</div>
        </div>
      ),
    [contentDeleted, loadingTranscript, refusal],
  )

  // "Load all messages" / "Load full session" live in the ⋯ menu
  // (ChatSessionMenu, below). Only the WARNING is pinned above the transcript:
  // it is a fact about what is on screen, not an action.
  const showLoadFull = shouldShowLoadFull({
    runnerName: meta?.runner_name,
    hasMoreBefore: paging.hasMoreBefore,
    historyUnavailable: paging.historyUnavailable,
  })

  const historySlot = !paging.historyUnavailable ? undefined : (
    <div className="flex flex-col items-center gap-1 border-b border-border py-2">
      <p className="rounded-md border border-warning/30 bg-warning/10 px-3 py-1.5 text-[12px] text-warning">
        Full history unavailable — {paging.historyError}. Showing the latest messages.
      </p>
    </div>
  )

  // The agent asked for a human and stopped — a permission prompt, or an idle
  // wait for input. Once you have answered, the turn reads as resuming:
  // `Notification` fires on the way IN to a wait and nothing fires on the way
  // out, so `activity` stays "blocked" until the agent's next row lands, and
  // your answer is the event that ends the wait.
  const answeredResuming = pendingAnswer !== null && !visibleMenu
  // ONE answer to "is the last turn live" (`useTurnView`), read by the header
  // chip here and by the panel (given the same inputs) for its activity line,
  // Stop and fold.
  const turn = useTurnView({
    state: panelState,
    awaitingReply: socket.awaitingReply,
    pendingAnswer: answeredResuming,
    runnerFallback: meta?.runner_name ?? null,
  })
  // Who else is here: /ide's address names no workspace, so the session says it.
  const presencePath = meta && id ? scopedPath(meta.workspace, `/sessions/${encodeURIComponent(id)}`) : null
  useEffect(() => {
    setOpenSessionPath(presencePath)
    return () => setOpenSessionPath(null)
  }, [presencePath])
  // An untitled session reads as what it is and who it is with, never "Chat".
  const title = meta?.sensitive
    ? privateTitle(meta)
    : readableSessionTitle(meta?.title) || (agentName ? `Session with ${agentName}` : UNTITLED_SESSION)

  // "with <agent>" / the project name / "no agent" — the same tag the Feed and
  // the Sessions list show per row. Waits for `meta` so it never flashes
  // "no agent" while the session is still loading.
  const targetLabel = meta ? sessionTargetLabel(agentName, meta.project) : null

  // Nothing to show and the session could not be read. A 403/404 is final: not
  // found, or private to someone else — never a spinner over a live composer.
  // Any other failure (network, a 500, an expired login) may yet succeed, so it
  // says the load failed and offers Retry instead of declaring the session gone.
  if (metaError && !meta) {
    return metaUnavailable
      ? <SessionUnavailable reason={metaError} />
      : <SessionLoadFailed reason={metaError} onRetry={retryMeta} />
  }

  return (
    <div className="flex h-full flex-col">
      {/* The header is for READING: the title and whether the agent is working.
          Actions live in ChatSessionMenu. Five buttons here once ran 145px past
          a phone screen and scrolled the whole page sideways. Everything but the
          menu sits in one column that shrinks (the status under the title on a
          phone), so no title, status or note can push the menu off the screen. */}
      <div
        className="flex items-center gap-2 border-b border-border bg-background px-3 py-1"
      >
        <div className="flex min-w-0 flex-1 flex-col md:flex-row md:items-center md:gap-2">
        <div className="flex min-w-0 items-baseline gap-1.5">
          {actions.renaming && meta && canRename ? (
            <TitleInput
              initial={meta.title ?? ''}
              onSave={actions.renameTo}
              onCancel={() => actions.setRenaming(false)}
              className="w-64 max-w-full text-[13px] font-semibold"
            />
          ) : canRename ? (
            <h1 className="truncate text-[13px] font-semibold text-foreground">
              <button
                type="button"
                onClick={() => actions.setRenaming(true)}
                title="Rename this session"
                data-testid="session-title"
                className="max-w-full truncate rounded px-0.5 text-left hover:bg-muted"
              >
                {title}
              </button>
            </h1>
          ) : (
            <h1 className="truncate text-[13px] font-semibold text-foreground">
              {title}
            </h1>
          )}
          {targetLabel && (
            <p className="truncate text-[11px] text-muted-foreground">
              · {targetLabel}
            </p>
          )}
        </div>
        <div className="flex min-w-0 items-center gap-2 md:max-w-[60%] md:shrink-0">
        <SessionStatusChip
          view={turn}
          boundRunner={meta?.runner_name}
          requestedRunner={meta?.requested_runner_name}
          runsIn={runsInLabel(meta?.runner_location, meta?.runner_owner_name)}
          fleet={meta?.runner_fleet}
        />
        {/* A fault the fleet owns, as the /ide marker says it; it opens its investigation. */}
        {id && meta?.delayed && (
          <DelayedMark id={id} workspace={meta.workspace} delayed={meta.delayed} testPrefix="session-delayed" />
        )}
        {meta?.parent_session_id && (
          <ParentSessionLink parentId={meta.parent_session_id} fork={Boolean(meta.provenance?.forked_from)} />
        )}
        {metaError && <span className="min-w-0 truncate text-xs text-muted-foreground">· {metaError}</span>}
        </div>
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 md:ml-auto">
          {actions.closeNote && <span className="text-[12px] text-muted-foreground">{actions.closeNote}</span>}
          {actions.deleteNote && <span role="alert" className="text-[12px] text-destructive">{actions.deleteNote}</span>}
          {actions.resetNote && <span className="text-[12px] text-muted-foreground">{actions.resetNote}</span>}
          {actions.slackNote && <span className="text-[12px] text-muted-foreground">{actions.slackNote}</span>}
        </div>
        </div>
        <div className="flex shrink-0 items-center">
          {id && (
            <ChatSessionMenu
              sessionId={id}
              agentSlug={meta?.agent_slug ?? null}
              myRole={meta?.my_role ?? null}
              canAddPeople={meta?.can_add_people ?? false}
              notifyEveryCompletion={meta ? meta.notify_every_completion : undefined}
              onToggleNotify={() => void actions.toggleNotify()}
              shareDisabledReason={meta?.sensitive ? SENSITIVE_NO_SHARE : callerLabel ?? disabledReason}
              onShare={async (command) => {
                // Sent over REST like any message; `noteLocalSend` is what shows
                // the line and the working state until the transcript echoes it.
                // The SAME id rides both calls, so `QueuedRows.hideClientIds`
                // recognises the queued-turn projection as this row rather than
                // rendering the command a second time as an unowned placeholder.
                const clientId = `share-${Date.now()}`
                await sendMessage(id, command, clientId)
                socket.noteLocalSend(command, clientId)
              }}
              showLoadAll={paging.hasMoreBefore}
              onLoadAll={() => void paging.loadAll()}
              loadingAll={paging.loadingAll}
              showLoadFull={showLoadFull}
              onLoadFull={() => void paging.loadFull()}
              loadingFull={paging.loadingFull}
              onReset={() => void actions.resetFromTranscript()}
              resetting={actions.resetting}
              onClose={() => void actions.closeThisSession()}
              closing={actions.closing}
              onDeleteContent={
                meta?.can_delete_content && !meta.content_deleted_at ? () => void actions.deleteContent() : undefined
              }
              deletingContent={actions.deletingContent}
              // A viewer was given this chat to read, not to type into — the
              // control changes what a person's OWN composer shows others,
              // which a viewer has no composer for.
              slackThread={meta?.slack ?? null}
              // Same gate as the server's: an owner or editor of the session.
              onDetachSlack={canDetachSlack ? () => void actions.detachSlack() : undefined}
              detachingSlack={actions.detachingSlack}
              typingVisibility={canEditTypingVisibility ? socket.typingVisibility : undefined}
              onTypingVisibilityChange={
                canEditTypingVisibility ? socket.setTypingVisibility : undefined
              }
              workspace={meta?.workspace}
              moveTargets={actions.canMove ? actions.moveTargets : undefined}
              onMove={actions.canMove ? actions.moveToWorkspace : undefined}
              // Memory is off in a private conversation (the server refuses it too).
              memory={meta?.sensitive ? null : memory}
              toolRows={toolRows}
              onToolRowsChange={setToolRows}
              askAboutLabel={meta && !meta.sensitive ? title : undefined}
            />
          )}
        </div>
      </div>
      {callerLabel && (
        <p className="m-0 border-b border-border bg-muted/40 px-4 py-1 text-[12px] text-foreground"
          data-testid="caller-conversation-label">
          {callerLabel}
        </p>
      )}
      <SessionAudienceLine audience={meta?.audience} href={meta?.slack?.app_url || undefined} className="px-4 pb-1" />
      <MoveNote move={meta?.move} onCancel={(requestId) => cancelMove(requestId).then(readMove)} />
      {id && agentName && !meta?.sensitive && (
        <OwnChatNotes sessionId={id} agent={agentName} refresh={turn.working} />
      )}
      {meta?.sensitive && <PrivateConversationNote />}
      {meta?.sensitive && (
        <JoinRequests sessionId={id} actions={joinActions} live={liveJoinRequests}
          canDecide={meta.my_role === 'owner'} unlockElement={personTrust.element} />
      )}
      <SealedConversationBanner
        state={sealed.state}
        error={sealed.error}
        warning={sealed.warning}
        onDismissWarning={sealed.dismissWarning}
        onUnlock={() => void sealed.unlock()}
        unlockElement={vault.element}
        hasSealed={sealed.hasSealed}
        // The Runner app cannot use a passkey to unlock: read it in the browser.
        openElsewhere={passkeysWorkHere() ? undefined : (
          <Button variant="link" size="inline" onClick={() => openInBrowser(window.location.href)}>
            Read it in your browser
          </Button>
        )}
        onSetAside={sealed.copyBroken ? () => {
          void setAsideMyKeyCopy(id)
            .then(() => getSession(id))
            .then((m) => setMeta((prev) => (prev ? { ...prev, sealed_key: m.sealed_key } : prev)))
            .catch(() => undefined)
        } : undefined}
      />
      <div className="min-h-0 flex-1" onContextMenu={fork.onMessageContextMenu}>
        {fork.messageMenu && (
          <MessageContextMenu
            x={fork.messageMenu.x}
            y={fork.messageMenu.y}
            busy={fork.forking}
            error={fork.forkError}
            copyText={fork.messageMenu.copyText}
            canFork={fork.messageMenu.canFork}
            onFork={fork.forkHere}
            onDismiss={fork.closeMessageMenu}
          />
        )}
        <ChatPanel
          state={panelState}
          connected={socket.connected}
          statusSlot={meta?.slack ? <SlackThreadChip thread={meta.slack} /> : undefined}
          currentUserId={meId}
          sendAs={callers ? {
            label: mine.busy ? 'Starting…' : 'Work on this myself',
            placeholder: `What should ${agentName || 'the agent'} do for you? (optional)`,
            busy: mine.busy,
          } : undefined}
          putBack={mine.putBack}
          onSend={(body) => {
            if (callers) {
              void mine.start(body.trim())
              return
            }
            // The server consumes whatever the session is holding, so the chips
            // are spent the moment we send — leaving them would imply they will
            // ride along again on the next message.
            clearAttachments()
            socket.sendChat(body)
          }}
          onStop={socket.stopChat}
          onUnqueue={socket.unqueueChat}
          onTakeBack={socket.takeBackChat}
          awaitingReply={socket.awaitingReply}
          pendingAnswer={answeredResuming}
          attachments={attachments}
          // A file is uploaded to THIS session, so it can't go along to a new one.
          onAttach={callers ? undefined : attach}
          onRemoveAttachment={removeAttachment}
          // What you type for your own session is not shown to this one's people.
          onUpdateDraft={callers ? () => undefined : socket.updateDraft}
          // "Others see" moved into the ⋯ menu (ChatSessionMenu, above) — not
          // passed here, so the composer control disappears.
          renderMarkdown={renderChatMarkdown}
          // Keep a half-typed message across a route change or a closed tab.
          // Nothing else holds it: alone in a session the body is never
          // mirrored to the server until the moment you send.
          draftPersistKey={id}
          // MCP Apps: a host site's View for a tool result, acting as you.
          appHost={appHost}
          // The agent asking for a secret: the zero-knowledge seal card.
          secretRequestHost={secretRequestHost}
          // A private conversation's files, sealed: opened here with the conversation key.
          attachmentHost={attachmentHost}
          // The runner's model setting (opus[1m]) sizes the context meter's window.
          runnerModel={meta?.runner_model}
          slashCommands={slashCommands}
          // Copy is the kit's; Fork from here runs here (and opens the fork).
          messageActions={fork.messageActions}
          toolRows={toolRows}
          emptyState={emptyState}
          composerActions={(
            <>
              {meta?.slack && <OpenInSlackButton thread={meta.slack} />}
              <CanopyAIButton />
            </>
          )}
          historySlot={historySlot}
          // Refuse the send outright rather than queueing it at a box that
          // cannot answer — the banner above holds the ways out.
          disabledReason={disabledReason}
          banner={
            callers && (!visibleMenu || mine.error) ? (
              <CallerConversationNote caller={refusal.caller} agent={agentName || 'this agent'} error={mine.error} />
            ) : refusal && !callers ? (
              <RefusalNotice title="You can't send a message here" refusal={refusal} testId="composer-refusal" />
            ) : visibleMenu ? (
              <MenuPrompt
                menu={visibleMenu}
                busy={menuAnswer.answering}
                error={menuAnswer.answerError}
                onAnswer={menuAnswer.answer}
              />
            ) : menuHidden ? (
              // The tap's receipt, shown only while the dialog is still being
              // reported. Once it is retracted the header saying "running" is
              // the whole story.
              <div className="rounded-md border border-border bg-muted/40 px-3 py-2 text-[12px] text-muted-foreground">
                Answer sent. The agent is picking it up.
              </div>
            ) : boundOffline ? (
              <PlacementBanner
                runnerName={placement.runnerName ?? ''}
                eligibleRunners={placement.placementRunners}
                busy={placement.placing}
                error={placement.placeError}
                info={placement.placeInfo}
                onWait={placement.waitForIt}
                onPlace={placement.continueOn}
                paused={boundPaused}
                pausedNote={boundRunner?.paused_note || undefined}
                // Pause/resume is owner-only server-side; `can_manage` is the
                // row saying so. Without it, Resume would 404 and read as the
                // runner refusing to come back.
                onResume={boundPaused && boundRunner?.can_manage ? placement.resumeBoundRunner : undefined}
              />
            ) : placement.queued && (meta?.can_transfer || placement.placeInfo) ? (
              <PlacementBanner
                runnerName={placement.runnerName ?? 'its runner'}
                queued={placement.queued}
                eligibleRunners={placement.transferChoices}
                busy={placement.placing}
                error={placement.placeError}
                info={placement.placeInfo}
                onPlace={placement.transferQueued}
              />
            ) : undefined
          }
        />
      </div>
      {meta?.slack && !callers && <SlackReplyNote thread={meta.slack} className="shrink-0 px-4 pb-2" />}
    </div>
  )
}

export default ChatPage
