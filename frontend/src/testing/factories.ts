/**
 * Complete API rows for tests, typed against the generated schema (no casts).
 *
 * Each factory returns a whole, plausible row with every required field, then applies the
 * test's overrides. A test names only the fields its behaviour depends on; when the server
 * adds a required field, `tsc` fails HERE, once, instead of in every test's hand-written row.
 *
 * A file that needs a different baseline wraps one:
 * `const runner = (over: Partial<RunnerOut> = {}) => makeRunner({ name: 'cloud-ec2-1', kind: 'cloud', ...over })`.
 */
import type { AgentOut } from '@/api/agents'
import type { ChatSession } from '@/api/chat'
import type { MeOut } from '@/api/me'
import type { RunnerOut } from '@/api/harness'
import type { WorkspaceOut } from '@/api/workspaces'

const AT = '2026-10-01T12:00:00Z'

/** A runner the caller owns and manages: an online, ready laptop in `dimagi`. */
export function makeRunner(over: Partial<RunnerOut> = {}): RunnerOut {
  return {
    id: 'r1', name: 'jj-mbp', paired_as: 'jj-mbp', display_name: '', kind: 'emdash', engine: 'emdash',
    platform: '', machine: '', host: '', instance_id: '', power: 'on',
    status: 'online', status_note: '', ready: true, ready_note: '', remedy: '', key_waiting: '',
    paused: false, paused_note: '', paused_at: null, last_heartbeat_at: AT,
    capabilities: {}, agent_clis: {},
    code_branch: '', code_version: '', code_sha: '', expected_code_sha: '',
    code_committed_at: 0, expected_code_committed_at: 0, expected_canopy_version: '', sync_version: 0,
    workspace: 'dimagi', owner_email: 'jj@dimagi.com', can_manage: true, can_administer: true, can_check: true,
    repo_workspaces: {}, open_sessions: 0, roots: ['dimagi'], spans_trees: false,
    flags: [], known_flags: ['sensitive_data'], private: false, only_agents: [], directed: false,
    egress_locked: false, egress_allow: [], egress_forced: false, box_features: {},
    fleet_name: '', fleet_workspace: '', fleet_tree: '', machine_state: '', leaving: false,
    ...over,
  }
}

/** An agent from the agents list: Hal, a repo agent that asks first. */
export function makeAgent(over: Partial<AgentOut> = {}): AgentOut {
  const name = over.name ?? 'Hal'
  return {
    id: 1, slug: 'hal', name, display_name: name, description: '', persona: '',
    email: '', google_account: '', avatar_url: '', created_at: AT, updated_at: AT,
    turn_mode: 'manual', clis: [], slack_enabled: false, general_purpose: true, source: 'repo',
    ...over,
  }
}

/** A chat session: an idle, active session with Hal in `dimagi`, started by the caller. */
export function makeSession(over: Partial<ChatSession> = {}): ChatSession {
  return {
    id: 's1', agent_slug: 'hal', project: '', emdash_project: '', workspace: 'dimagi',
    title: 'A session', opening: '', workspace_app: '', status: 'active', origin: 'runner', origin_resource: '',
    created_at: AT, last_activity_at: AT,
    running: false, turn_in_flight: false, queued_turns: 0, subagents_running: 0, backfill_pending: false,
    runner_host: '', runner_owner_name: '', runner_signed_out: false, held_why: '', runner_model: '', runner_reported: false,
    runner_requirements: [], session_key: '', cli: '', transferring: false, can_transfer: true,
    waiting_on_you: false, close_error: '', notify_every_completion: false, sensitive: false,
    started_by_name: '', started_by_you: true, started_by_you_is_about: 'jj@dimagi.com', last_reply: '', agent_spoke_last: false,
    turn_mode: 'manual', turn_origin: '', feed_status: '', handback: '', close_when_finished: null, prompt_blocked: false,
    provenance: {}, parent_task: '', parent_claude_session: '', relation: '',
    ownership: '', handoff_reason: '', reap_state: '', activity: {},
    ...over,
  }
}

/** A workspace in the caller's list: `dimagi`, where the caller is an owner. */
export function makeWorkspace(over: Partial<WorkspaceOut> = {}): WorkspaceOut {
  return {
    slug: 'dimagi', display_name: 'Dimagi', kind: 'workspace', access_request_domains: [],
    auto_approve_role: '', role: 'owner', created_at: AT, root: 'dimagi', inherited: false,
    pinned_read_covers_descendants: false,
    ...over,
  }
}

/** The signed-in person (`/api/me/`, `AuthContext`'s user): a member with a passkey here. */
export function makeMe(over: Partial<MeOut> = {}): MeOut {
  return {
    email: 'jj@dimagi.com', name: 'JJ', avatar_url: '', can_create_workspace: true,
    memory_enabled: false, memory_paused: false, passkeys_here: true, google_only: false,
    ...over,
  }
}
