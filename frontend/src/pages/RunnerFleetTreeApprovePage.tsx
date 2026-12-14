import { useEffect, useState, type JSX } from 'react'
import { useParams } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'
import { ApiError } from '@/api/problem'
import {
  approveRunnerFleetTree,
  approveRunnerFleetTreeRsaKey,
  getRunnerFleetTree,
  type RunnerFleetTreeOut,
} from '@/api/runnerFleetTrees'

const STATUS_TEXT: Record<string, string> = {
  pending: 'Waiting for approval by an admin of this workspace tree.',
  active: 'Approved: every member of the fleet runs a runner for this workspace.',
  retired: 'Withdrawn: the fleet no longer runs anything for this workspace.',
}

/**
 * Approve a runner fleet serving this workspace's tree — the link `fleet.sh up --runners`
 * prints (`/w/:workspace/runner-fleet-trees/:treeId`).
 *
 * The fleet belongs to someone who may run work at this tree's root and in its own; this
 * approval is this tree's own, by an admin of its root workspace (the fleet's owner
 * only if they are one), and makes its runners theirs. The page
 * says who runs the machines (they hold root on every member, as on any machine running
 * several runners) and asks for one passkey touch; the step-up is the API client's.
 */
export function RunnerFleetTreeApprovePage(): JSX.Element | null {
  const { treeId } = useParams()
  const [tree, setTree] = useState<RunnerFleetTreeOut | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)

  useEffect(() => {
    if (!treeId) return
    let cancelled = false
    getRunnerFleetTree(treeId)
      .then((t) => {
        if (!cancelled) setTree(t)
      })
      .catch((e: unknown) => {
        if (cancelled) return
        setLoadError(
          e instanceof ApiError && e.status === 404
            ? 'Not found. Only the fleet owner and people who may run work in this workspace can open it.'
            : e instanceof Error ? e.message : 'Failed to load',
        )
      })
    return () => {
      cancelled = true
    }
  }, [treeId])

  if (!treeId) return null
  if (loadError) {
    return (
      <div className="max-w-2xl">
        <p className="text-sm text-destructive">{loadError}</p>
      </div>
    )
  }
  if (!tree) return <div className="h-32 max-w-2xl animate-pulse rounded-lg bg-muted" />

  async function approve(rsaKey = false) {
    if (!treeId) return
    setBusy(true)
    setActionError(null)
    try {
      setTree(await (rsaKey ? approveRunnerFleetTreeRsaKey(treeId) : approveRunnerFleetTree(treeId)))
    } catch (e) {
      setActionError(e instanceof Error ? e.message : 'Something went wrong')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="max-w-2xl space-y-4">
      <section className="rounded-lg border border-border bg-card p-5" aria-label="The fleet">
        <h1 className="text-sm font-semibold text-foreground">Approve a runner fleet for {tree.workspace}</h1>
        <dl className="mt-3 grid gap-1 text-[13px] text-foreground-secondary sm:grid-cols-[9rem_1fr]">
          <dt className="font-medium text-foreground">Fleet</dt>
          <dd className="m-0 font-mono">{tree.fleet_name}</dd>
          <dt className="font-medium text-foreground">Machines run by</dt>
          <dd className="m-0" data-testid="fleet-tree-operator">{tree.fleet_owner_email}</dd>
          <dt className="font-medium text-foreground">Group</dt>
          <dd className="m-0 break-all font-mono">
            {tree.group_name} ({tree.region})
          </dd>
          <dt className="font-medium text-foreground">Instance role</dt>
          <dd className="m-0 break-all font-mono">{tree.role_arn}</dd>
          <dt className="font-medium text-foreground">Workspace</dt>
          <dd className="m-0">{tree.workspace}</dd>
          {tree.has_rsa_key && (
            <>
              <dt className="font-medium text-foreground">RSA key</dt>
              <dd className="m-0 font-mono" data-testid="fleet-tree-rsa">{tree.rsa_fingerprint}</dd>
            </>
          )}
          <dt className="font-medium text-foreground">Status</dt>
          <dd className="m-0" data-testid="fleet-tree-status">
            {STATUS_TEXT[tree.status] ?? tree.status}
            {tree.owner_email ? ` (${tree.owner_email})` : ''}
          </dd>
        </dl>
        <p className="mt-3 text-[12px] text-muted-foreground" data-testid="fleet-tree-consent">
          Approving lets every machine of this fleet run one more runner, for {tree.workspace}: yours, in this
          workspace, its own user on each machine with its own key and its own copy of your credentials, serving
          nothing until you route work to it. Another workspace&apos;s runners on the same machines can read none of
          it. The machines themselves are {tree.fleet_owner_email}&apos;s: whoever runs them can reach anything a runner
          on them holds, as on any machine running several runners. Withdraw it at any time; its runners stop at once.
          If you stop being an admin here, or {tree.fleet_owner_email} can no longer run work here, its runners stop
          taking work at once, and the fleet stops serving this workspace if that lasts a day.
        </p>
      </section>

      {tree.status === 'active' && tree.held_since && (
        <p role="status" className="rounded-md border border-border bg-muted px-3 py-2 text-sm text-foreground"
           data-testid="fleet-tree-held">
          Held since {new Date(tree.held_since).toLocaleString()}: {tree.held_reason}. Its runners take no work
          until that is put right; if it still is not by{' '}
          {tree.held_until ? new Date(tree.held_until).toLocaleString() : 'the end of the grace period'}, the fleet
          stops serving this workspace and it has to be offered and approved again.
        </p>
      )}
      {tree.status === 'active' && !tree.held_since && (
        <p role="status" className="rounded-md border border-border bg-muted px-3 py-2 text-sm text-foreground">
          Approved. Once a member has joined, open its runner for {tree.workspace} and give it its Claude
          credentials: every later member is given them by canopy-web.
        </p>
      )}
      {actionError && <p className="text-sm text-destructive">{actionError}</p>}
      {tree.status === 'pending' && (
        <Button type="button" size="sm" disabled={busy} onClick={() => void approve()}>
          {busy ? 'Approving…' : 'Approve'}
        </Button>
      )}
      {tree.status === 'active' && tree.rsa_waiting && (
        <div className="space-y-2" data-testid="fleet-tree-rsa-waiting">
          <p className="text-[13px] text-foreground">
            The fleet&apos;s stack made an RSA-4096 key for {tree.workspace}, beside its ECDH key. Compare its
            fingerprint with the one <code>fleet.sh up</code> printed from KMS, then approve it: its machines
            keep working with their ECDH key until you do.
          </p>
          <Button type="button" size="sm" disabled={busy} onClick={() => void approve(true)}>
            {busy ? 'Approving…' : 'Approve its RSA key'}
          </Button>
        </div>
      )}
    </div>
  )
}
