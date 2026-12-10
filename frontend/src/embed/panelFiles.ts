/**
 * Files in the embedded panel, through the frame's own delegated-token client.
 *
 * The panel runs in the person's browser, in canopy's own frame, so its requests are
 * `Sec-Fetch-Site: same-origin` — the mark canopy-web uses to tell the person's browser
 * from the site's backend holding the same token (`sensitivity.request_is_panel_browser`).
 * A private conversation's file is attached, and its sealed copy stored, only from here
 * or canopy's chat page (apps/canopy_sessions/private_attachments.py).
 */
import type { CanopyRest } from 'canopy-client'

import type { Attachment, SealedAttachment } from '@/api/chat'
import type { SealedFilesApi } from '@/components/chat/SealedAttachments'
import { storeSealedCopy, type AttachmentApi, type PrivateFiles } from '@/pages/chat/useAttachments'
import type { SealedKey } from '@/vault/sealedChat'

type Rest = Pick<CanopyRest, 'raw' | 'json'>

/** Why a file picked on the start screen could not go with the opening question of a
 *  private conversation: there is no key in this browser to seal it to yet. */
export const OPENING_FILES_NO_KEY =
  "This conversation is private and has no key to seal files to yet. Send your question first, then attach the file."

/**
 * The files picked on the start screen, uploaded to the conversation just created and
 * BEFORE its opening send: the send sweeps up whatever the session holds
 * (`services.claim_pending_attachments`), so they ride with the first message. Before
 * this the start screen had no attach button at all: an upload needs a session, and the
 * session only existed once the first message had gone.
 *
 * One at a time, in the order picked (the server hands them to the runner in upload
 * order). A private conversation's file is also sealed here to its people, as
 * `useAttachments` does in the chat; a file that cannot be is not left behind for the
 * agent. Throws on the first failure, so nothing is sent without a file the person
 * expected to go with it.
 */
export async function uploadOpeningFiles(rest: Rest, sessionId: string, files: File[]): Promise<void> {
  if (files.length === 0) return
  const api = panelAttachmentApi(rest)
  const detail = await rest.json<{ sealed_key?: SealedKey | null; sensitive?: boolean }>(
    `/api/canopy-sessions/${encodeURIComponent(sessionId)}`)
  let privateFiles: PrivateFiles | null = null
  if (detail.sensitive || detail.sealed_key) {
    const key = detail.sealed_key
    const userId = key?.keyset?.user_id
    if (!key || userId == null) throw new Error(OPENING_FILES_NO_KEY)
    privateFiles = { target: { conversation: key.conversation, public_jwk: key.public_jwk as { x?: string; y?: string } },
                     userId }
  }
  for (const file of files) {
    const saved = await api.upload(sessionId, file)
    if (!privateFiles) continue
    try {
      await storeSealedCopy(saved, file, privateFiles, api)
    } catch (e) {
      void api.remove(String(saved.id)).catch(() => undefined)
      throw e
    }
  }
}

/** `fetch` that lets the browser write a multipart body's own Content-Type: canopy-client
 *  labels every request with a body as JSON, which would break a FormData upload. */
export function formDataSafeFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  if (init?.body instanceof FormData && init.headers && !(init.headers instanceof Headers) && !Array.isArray(init.headers)) {
    const { 'Content-Type': _json, ...headers } = init.headers as Record<string, string>
    void _json
    return fetch(input, { ...init, headers })
  }
  return fetch(input, init)
}

async function ok(r: Response, what: string): Promise<Response> {
  if (r.ok) return r
  const problem = await r.json().catch(() => undefined) as { detail?: string } | undefined
  throw new Error(problem?.detail || `${what} failed (${r.status})`)
}

export function panelAttachmentApi(rest: Rest): AttachmentApi {
  return {
    async upload(sessionId, file) {
      const body = new FormData()
      body.append('file', file)
      const r = await ok(await rest.raw(`/api/canopy-sessions/${encodeURIComponent(sessionId)}/attachments`,
        { method: 'POST', body }), 'upload')
      return (await r.json()) as Attachment
    },
    async uploadSealed(attachmentId, sealedName, blob) {
      const body = new FormData()
      body.append('sealed_name', sealedName)
      body.append('file', new Blob([blob as Uint8Array<ArrayBuffer>], { type: 'application/octet-stream' }), 'sealed')
      await ok(await rest.raw(`/api/canopy-sessions/attachments/${encodeURIComponent(attachmentId)}/sealed`,
        { method: 'POST', body }), 'sealing')
    },
    async remove(attachmentId) {
      const r = await rest.raw(`/api/canopy-sessions/attachments/${encodeURIComponent(attachmentId)}`,
        { method: 'DELETE' })
      if (!r.ok && r.status !== 404) await ok(r, 'delete')
    },
  }
}

export function panelSealedFilesApi(rest: Rest): SealedFilesApi {
  return {
    list: (sessionId) => rest.json<SealedAttachment[]>(
      `/api/canopy-sessions/${encodeURIComponent(sessionId)}/sealed-attachments`),
    async fetch(attachmentId) {
      const r = await ok(await rest.raw(`/api/canopy-sessions/attachments/${encodeURIComponent(attachmentId)}/sealed`),
        'fetching the file')
      return new Uint8Array(await r.arrayBuffer())
    },
  }
}
