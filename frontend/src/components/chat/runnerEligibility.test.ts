import { describe, expect, it } from "vitest";
import {
  isDirectedOnly,
  isSessionCapable,
  findBoundRunner,
  onlineSessionCapableRunners,
  parkedReason,
  parkedSummary,
  partitionByRunnerReachability,
  repoChoices,
  runnerOptionLabel,
  satisfiesRequirements,
} from "./runnerEligibility";
import type { RunnerOut } from "@/api/harness";

function runner(overrides: Partial<RunnerOut> = {}): RunnerOut {
  return {
    id: "r1",
    name: "Runner One",
    paired_as: "Runner One",
    kind: "emdash",
    engine: "emdash",
    platform: "",
    status: "online",
    status_note: "",
    ready: true,
    ready_note: "", remedy: "", key_waiting: "",
    paused: false,
    paused_note: "",
    paused_at: null,
    last_heartbeat_at: null,
    capabilities: { sessions: true }, agent_clis: {},
    host: "host",
    machine: "",
    code_branch: "main",
    code_version: "",
    code_sha: "",
    code_committed_at: 0,
    expected_code_committed_at: 0,
    expected_canopy_version: '', sync_version: 0,
    expected_code_sha: "",
    workspace: null,
    owner_email: null,
    can_manage: true,
    can_administer: true,
    repo_workspaces: {},
    open_sessions: 0,
    flags: [],
    known_flags: ['sensitive_data'],
    private: false,
    private_runner_id: null,
    only_agents: [],
    directed: false,
    egress_locked: false,
    egress_allow: [],
    egress_forced: false,
    fleet_name: '', display_name: '',
    fleet_id: null,
    fleet_workspace: '',
    fleet_tree: '',
    leaving: false,
    instance_id: '',
    power: 'on',
    roots: ['dimagi'], spans_trees: false,
    ...overrides,
  };
}

describe("isSessionCapable", () => {
  it("is true when capabilities.sessions is exactly true", () => {
    expect(isSessionCapable(runner({ capabilities: { sessions: true } }))).toBe(true);
  });

  it("is false when capabilities.sessions is missing", () => {
    expect(isSessionCapable(runner({ capabilities: {} }))).toBe(false);
  });

  it("is false for a truthy-but-not-boolean-true value", () => {
    expect(isSessionCapable(runner({ capabilities: { sessions: "yes" } }))).toBe(false);
  });
});

describe("onlineSessionCapableRunners", () => {
  it("keeps only online + session-capable runners", () => {
    const fleet = [
      runner({ id: "a", status: "online", capabilities: { sessions: true } }),
      runner({ id: "b", status: "offline", capabilities: { sessions: true } }),
      runner({ id: "c", status: "online", capabilities: {} }),
      runner({ id: "d", status: "online", capabilities: { sessions: true } }),
    ];
    expect(onlineSessionCapableRunners(fleet).map((r) => r.id)).toEqual(["a", "d"]);
  });

  it("returns an empty array for an empty fleet", () => {
    expect(onlineSessionCapableRunners([])).toEqual([]);
  });

  it("offers only runners declaring every flag the conversation requires", () => {
    const fleet = [
      runner({ id: "plain", flags: [] }),
      runner({ id: "sensitive", flags: ["sensitive_data"] }),
      runner({ id: "sensitive-offline", status: "offline", flags: ["sensitive_data"] }),
    ];
    expect(onlineSessionCapableRunners(fleet, ["sensitive_data"]).map((r) => r.id)).toEqual(["sensitive"]);
    // No requirement: nothing narrows.
    expect(onlineSessionCapableRunners(fleet, []).map((r) => r.id)).toEqual(["plain", "sensitive"]);
    // A requirement no runner can declare (a malformed stored value) offers nothing.
    expect(onlineSessionCapableRunners(fleet, ["__malformed__"])).toEqual([]);
  });
});

describe("satisfiesRequirements", () => {
  it("is true only when every requirement is among the runner's flags", () => {
    expect(satisfiesRequirements({ flags: ["sensitive_data"] }, ["sensitive_data"])).toBe(true);
    expect(satisfiesRequirements({ flags: [] }, ["sensitive_data"])).toBe(false);
    expect(satisfiesRequirements({ flags: [] }, [])).toBe(true);
    expect(satisfiesRequirements({ flags: [] }, undefined)).toBe(true);
  });
});

describe("parkedReason", () => {
  it("is null for a reachable runner", () => {
    expect(parkedReason({ runner_online: true, runner_status: "online" })).toBeNull();
  });

  it("is null when there is no binding — nothing to be offline", () => {
    // A web chat that has never sent has no runner yet and gets one when it
    // does; treating it as parked would hide a chat the moment you made it.
    expect(parkedReason({})).toBeNull();
    expect(parkedReason({ runner_online: null, runner_status: null })).toBeNull();
  });

  it("names a pause as a pause, not as generic offline", () => {
    expect(parkedReason({ runner_online: false, runner_status: "paused" })).toBe("paused");
  });

  it("calls every other unreachable state offline", () => {
    for (const status of ["stale", "degraded", "disconnected", "retired"]) {
      expect(parkedReason({ runner_online: false, runner_status: status })).toBe("offline");
    }
    // An older payload carries no runner_status at all; the bool still decides.
    expect(parkedReason({ runner_online: false })).toBe("offline");
  });
});

describe("partitionByRunnerReachability", () => {
  it("splits live from parked and preserves order within each side", () => {
    const rows = [
      { id: "a", runner_online: true },
      { id: "b", runner_online: false, runner_status: "paused" },
      { id: "c" },
      { id: "d", runner_online: false, runner_status: "stale" },
    ];
    const { live, parked } = partitionByRunnerReachability(rows);
    expect(live.map((r) => r.id)).toEqual(["a", "c"]);
    expect(parked.map((r) => r.id)).toEqual(["b", "d"]);
  });
});

describe("parkedSummary", () => {
  it("is empty when nothing is held back", () => {
    expect(parkedSummary([])).toBe("");
  });

  it("names the reason when they agree", () => {
    expect(
      parkedSummary([
        { runner_online: false, runner_status: "paused" },
        { runner_online: false, runner_status: "paused" },
      ]),
    ).toBe("2 hidden — runner paused");
  });

  it("stays generic when a pause and a dead box are both in there", () => {
    expect(
      parkedSummary([
        { runner_online: false, runner_status: "paused" },
        { runner_online: false, runner_status: "disconnected" },
      ]),
    ).toBe("2 hidden — runner unavailable");
  });
});

describe("findBoundRunner", () => {
  const fleet = [runner({ id: "r1", name: "Alpha" }), runner({ id: "r2", name: "Beta" })];

  it("returns the fleet row matching the session's runner name", () => {
    expect(findBoundRunner("Beta", fleet)?.id).toBe("r2");
  });

  it("is null when the session names no runner", () => {
    expect(findBoundRunner(null, fleet)).toBeNull();
    expect(findBoundRunner("", fleet)).toBeNull();
  });

  it("is null when the runner is not in the caller's fleet", () => {
    // Retired, or owned by someone else — either way there is no id to act on
    // and no permission to act with, which is what the caller does with null.
    expect(findBoundRunner("Gamma", fleet)).toBeNull();
    expect(findBoundRunner("Alpha", [])).toBeNull();
  });
});

describe("parkedSummary — the hidden ones that are waiting", () => {
  it("names them, so a whole-list waiting count is followable", () => {
    // The heading counts "N waiting on you" over every session while this
    // filter hides part of the list. Without a summary the phone said
    // something was pending and showed nothing pending, with no next move.
    expect(
      parkedSummary([
        { runner_online: false, runner_status: "paused", waiting_on_you: true },
        { runner_online: false, runner_status: "paused" },
      ]),
    ).toBe("2 hidden — runner paused · 1 waiting on you");
  });

  it("stays quiet when nothing hidden is waiting", () => {
    expect(
      parkedSummary([{ runner_online: false, runner_status: "offline" }]),
    ).toBe("1 hidden — runner offline");
  });
});

describe("directed-only boxes", () => {
  it("reads the runner's directed setting, not what the box declares", () => {
    expect(isDirectedOnly(runner({ directed: true, capabilities: { sessions: true } }))).toBe(true);
    expect(isDirectedOnly(runner({ directed: false, capabilities: { sessions: true, directed: true } as never }))).toBe(false);
  });

  it("treats a private runner as directed only — it takes no routed work", () => {
    expect(isDirectedOnly(runner({ private: true, capabilities: { sessions: true } }))).toBe(true);
    expect(isDirectedOnly(runner({ private: false, capabilities: { sessions: true } }))).toBe(false);
  });

  it("is still offered for a chat — a chat started on it binds to it", () => {
    const box = runner({ id: "t", directed: true, capabilities: { sessions: true } });
    expect(onlineSessionCapableRunners([box]).map((r) => r.id)).toEqual(["t"]);
  });

  it("is labelled directed only wherever it is offered", () => {
    expect(runnerOptionLabel(runner({ name: "cloud-ec2-test", directed: true, capabilities: { sessions: true } })))
      .toBe("cloud-ec2-test · directed only");
    expect(runnerOptionLabel(runner({ name: "jj-mbp", private: true, capabilities: { sessions: true } })))
      .toBe("jj-mbp · directed only");
    expect(runnerOptionLabel(runner({ name: "cloud-ec2-2", capabilities: { sessions: true } }))).toBe("cloud-ec2-2");
  });
});

describe('repoChoices', () => {
  const box = (over: Partial<RunnerOut>) => runner({ capabilities: { sessions: true }, status: 'online', ...over })

  it('offers each repo in the workspaces the server says you can start it in, not everything a box holds', () => {
    const choices = repoChoices([
      box({ capabilities: { sessions: true, projects: ['bailey', 'commcare-hq'] }, repo_workspaces: { bailey: ['marshellis'] } }),
    ])
    expect(choices).toEqual([{ slug: 'bailey', workspace: 'marshellis' }])
  })

  it('offers a repo once per workspace, and nothing from an offline box', () => {
    expect(repoChoices([
      box({ repo_workspaces: { acme: ['a', 'b'] } }),
      box({ repo_workspaces: { acme: ['a'] } }),
      box({ status: 'offline', repo_workspaces: { other: ['a'] } }),
    ])).toEqual([{ slug: 'acme', workspace: 'a' }, { slug: 'acme', workspace: 'b' }])
  })
})
