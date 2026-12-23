"""Schemas for connections (`/api/connections…`, an agent's connections, a workspace's
connection apps, a turn's providers).

Nothing here carries a token.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import Field, model_serializer

from apps.agents.schemas import ZkEndorsementOut
from apps.common.schemas import StrictModel

from .choices import APP_REF


class ProviderOut(StrictModel):
    name: str = Field(description="The provider's stable key, e.g. `salesforce`: the `{provider}` in every "
                                  "connection URL.")
    title: str = Field(description="What to call it in the UI, e.g. `Salesforce`.")
    workspace: str = Field(
        default="",
        description="The workspace whose app this row connects with: the `{workspace}` in "
                    "`/auth/connections/{provider}/{workspace}/start/`. Empty on a person's row for a "
                    "provider no workspace of theirs has set up.")
    workspace_name: str = Field(default="", description="That workspace's display name.")
    configured: bool = Field(
        description="Whether the workspace has an app (client id and secret) for the provider, or canopy "
                    "registers one itself at the first connect. False "
                    "is a real state, not an error: the UI says 'not set up' instead of offering a button "
                    "that cannot work."
    )


class ScopeChoiceOut(StrictModel):
    scope: str = Field(description="The scope as the provider names it.")
    label: str = Field(description="What it allows, in words.")


class ConnectionStatementOut(StrictModel):
    version: int = Field(description="The owner's signed grant statement's version; 0 = never shared.")
    agents: list[str] = Field(default_factory=list,
                              description="Slugs of the agents the statement lends it to, sorted.")
    my_computers: list[str] = Field(
        default_factory=list,
        description="Key thumbprints of the owner's own computers it may be used on: each one's ECDH key under a "
                    "v1 statement; under a v3 one its RSA key, or its ECDH key while it has no RSA key.")
    endorsers: list[str] = Field(
        default_factory=list,
        description="Key thumbprints of the people, besides the owner, whose endorsement of a machine the "
                    "statement accepts.")


class WaitingOut(StrictModel):
    agent: str = Field(description="The slug of the agent the machine runs; empty for one of the owner's own "
                                   "computers.")
    runner: str = Field(description="The machine's runner name.")


class UnreachableOut(StrictModel):
    agent: str = Field(description="The slug of an agent the statement lends it to.")
    reason: Literal["unvouched", "share_again", "no_machine", "lapsed"] = Field(
        description="Why no machine can receive it for that agent. `unvouched`: machines run it, and nobody the "
                    "statement names vouches for one yet (re-share, trusting who vouches). `share_again`: a fleet "
                    "the owner approved for the agent's organisation runs it; sharing again with the passkey signs "
                    "that approval into the statement, and no machine needs confirming. `no_machine`: nothing "
                    "that may hold it runs the agent. `lapsed`: this grant is no longer in force.")


class NeedsUpdateOut(StrictModel):
    runner: str = Field(description="The runner's name.")
    version: str = Field(description="The canopy CLI it last reported; empty when it reported none.")
    needs: str = Field(description="The canopy CLI it needs to read the statement.")
    last_heard_at: datetime | None = Field(description="When it was last heard from; null if never.")
    offline: bool = Field(description="Not heard from within a runner's online window.")


NEEDS_UPDATE_DOC = ("Machines that keep it but run a canopy too old to read a statement carrying fleet charters "
                    "(`charters_min_cli`). Nothing is taken from them and they block nobody: each stays sealed to "
                    "and allowed, is told to update when it asks, and uses it again once it has, with nothing "
                    "shared again. Empty while the statement carries no charters.")


class MyMachineOut(StrictModel):
    jkt: str = Field(description="The machine's key thumbprint, as `statement.my_computers` lists it.")
    name: str = Field(description="Its runner name.")
    fingerprint: str = Field(description="The thumbprint as the owner compares it: eight groups of four.")


class ConnectionOut(StrictModel):
    id: uuid.UUID
    provider: str
    title: str = Field(description="The provider's display name.")
    workspace: str = Field(description="The workspace whose app made this connection.")
    workspace_name: str = Field(description="That workspace's display name.")
    account_label: str = Field(description="Which account this is (e.g. a Salesforce username).")
    instance_url: str = Field(
        description="The account's own API base URL, for a provider that has one per account "
                    "(Salesforce); empty for a provider whose API host is fixed.")
    scopes: list[str] = Field(
        default_factory=list,
        description="What the grant allows at the provider (e.g. `api`, `refresh_token`).",
    )
    reaches: list[str] = Field(
        default_factory=list,
        description="The same in a few words for a person (e.g. `Gmail`, `Drive (read only)`). Empty when the "
                    "provider's scopes have no such names.")
    needs_reconnect: bool = Field(description="The stored grant can no longer mint a token; connect again.")
    state: Literal["unshared", "active", "revoking"] = Field(
        description="`unshared`: sealed to its owner only, so no agent or computer can use it yet (share it); "
                    "`active`: shared as the owner's signed statement allows; `revoking`: being disconnected.")
    statement: ConnectionStatementOut = Field(
        description="What the owner's signed grant statement allows (version 0 and empty when never shared).")
    holders: list[str] = Field(
        default_factory=list,
        description="Names of the runners whose machines hold it now, sorted. Empty while `unshared`.")
    waiting: list[WaitingOut] = Field(
        default_factory=list,
        description="Machines the statement allows that do not hold it yet: a machine that holds it gives them "
                    "a copy, or the owner does from Settings. Empty unless `active`.")
    unreachable: list[UnreachableOut] = Field(
        default_factory=list,
        description="Agents in the statement that no machine can receive it for, so lending to them has reached "
                    "nothing yet. Empty unless `active`.")
    needs_update: list[NeedsUpdateOut] = Field(default_factory=list, description=NEEDS_UPDATE_DOC)
    my_machines: list[MyMachineOut] = Field(
        default_factory=list,
        description="The owner's own computers the statement lets it be used on (`Use on my computers`), "
                    "named. Empty for an agent's connection.")
    unfinished: bool = Field(
        default=False,
        description="An agent's first connect still waiting on its owner's passkey: the agent can't use it until "
                    "the owner finishes it (Share), and it is removed an hour after it was made otherwise.")
    statement_v: Literal[0, 1, 3] = Field(
        default=0,
        description="The stored statement's format: 0 never shared; 1 connections v1, sealed and signed with "
                    "P-256 (classical); 3 connections v3, RSA-4096.")
    v3_ready: bool = Field(
        default=False,
        description="Its owner sharing it again now would make it v3: they have an RSA key, canopy-web's RSA keys "
                    "are set up if canopy-web uses it, and every machine it reaches can read v3. False for one "
                    "already v3, never shared, or lent to the reader.")
    owner_key_replaced: bool = Field(
        default=False,
        description="It is sealed to a vault key whoever connected it has since replaced: new tokens stay readable "
                    "by the old key until it is disconnected and connected again. False on a row lent to an agent.")
    server_use: bool = Field(
        default=False, description="canopy-web may use this connection for screens and apps (the owner's switch).")
    server_reachable: bool | None = Field(
        default=False, description="canopy-web can open the stored sign-in now: the switch is on and the envelope "
                                    "is sealed to its key. False: it is sealed without canopy-web (a sign-in while "
                                    "the key service was failing; connect again to fix) or the switch is off. Null: "
                                    "the switch is on and the key can't be read right now, so nobody can say; "
                                    "nothing needs doing.")
    provider_calls: bool = Field(
        default=False, description="canopy-web can be used for this connection, so it has a \"Project screens\" "
                                   "switch: canopy-web makes calls for the provider (Salesforce; not Google), it "
                                   "is not lent with limits (`expires_at`, `owner_turns_only`), and canopy-web has "
                                   "a key set up or the switch is already on.")
    usable: bool = Field(
        description="Whether it can hand out a token now. A person's: only while they can still read "
                    "`workspace` (False once they have left it; disconnect it). An agent's own: only while the "
                    "agent is in `workspace` (False once it has moved; disconnect it and connect again in its "
                    "workspace). One lent to an agent: only while that grant is in force (the agent is in `workspace`, "
                    "the lender still administers it, and an owning agent has not moved).")
    missing_scopes: list[ScopeChoiceOut] = Field(
        default_factory=list,
        description="Scopes the app now asks for that this grant lacks (an admin chose them after it was "
                    "connected), with what each allows; reconnect to allow them. Empty when nothing is missing.")
    expires_at: datetime | None = Field(
        default=None,
        description="When a lend for a while ends: no machine is handed it from then on and it is disconnected "
                    "soon after, which revokes it. Null: until it is disconnected.")
    owner_turns_only: bool = Field(
        default=False, description="It is staged only on turns its owner started, never anyone else's on that agent.")
    connected_at: datetime
    last_used_at: datetime | None = None
    connected_by_email: str = Field(
        description="Who completed the sign-in; empty when that person's account no longer exists.")
    granted_from: str | None = Field(
        default=None,
        description="For an agent's list, when this connection is lent to it rather than its own: who lent "
                    "it, the owning agent's slug or the person's name.",
    )
    shared_with: list[str] = Field(
        default_factory=list,
        description="For an agent's own connection: slugs of the agents it is shared with, sorted. "
                    "Empty for a person's connection and for one shared with this agent.",
    )
    agent_tools: list[AgentToolsOut] = Field(
        default_factory=list,
        description="Each agent it is lent to (not its owner agent) and the MCP tool classes that agent is given, "
                    "by slug. Empty for one shared with this agent.",
    )
    team_shares: list[TeamShareOut] = Field(
        default_factory=list,
        description="The teams it is shared with, with the agents waiting for the next share. Empty for one "
                    "shared with this agent.",
    )


class TeamShareOut(StrictModel):
    team: str = Field(description="The team's slug; `elsewhere` for a viewer who is not in it.")
    name: str = Field(description="The team's name; \"a team elsewhere\" for a viewer who is not in it.")
    agents: list[str] = Field(default_factory=list, description="Slugs of its agents lent it now.")
    waiting: list[str] = Field(default_factory=list,
                               description="Slugs of its agents not lent it yet: they joined since the last share.")
    waiting_count: int = Field(default=0, description="How many are waiting, also for a viewer not in the team.")
    left: list[str] = Field(default_factory=list,
                            description="Slugs of agents lent it through the team that have left it.")
    tool_classes: list[str] = Field(default_factory=list,
                                    description="What its agents are given when lent it through the team.")


class AgentToolsOut(StrictModel):
    agent: str = Field(description="The slug of an agent the connection is lent to.")
    tool_classes: list[str] = Field(
        description="The classes of the connection's MCP tools that agent is given: `read`, `change`, `delete`, "
                    "`reach` (sends something to another person). A guardrail its harness enforces; the "
                    "connection's scopes are the limit the provider enforces.")


class ToolClassesIn(StrictModel):
    tool_classes: list[str] = Field(description="Classes from `read`, `change`, `delete`, `reach`; may be empty.")


class DisconnectOut(StrictModel):
    outcome: Literal["revoking", "revoked", "deleted"] = Field(
        description="`revoked`: canopy-web revoked it at the provider itself and the row is gone. `revoking`: it "
                    "will be revoked at the provider, then deleted: by a machine that holds it "
                    "(`machine_revokes`), or by canopy-web's own retries. `deleted`: canopy deleted its copy without "
                    "revoking it, because nothing could, or another connection of that account still needs the "
                    "sign-in (the provider may then keep it alive until it idles out).")
    machine_revokes: bool = Field(
        default=False, description="`revoking` only: a machine that holds it, heard from recently, can revoke it.")


class ServerUseIn(StrictModel):
    on: bool = Field(description="Only `false` is accepted here; turning canopy-web on goes through Share.")


class TemporaryAccessOut(StrictModel):
    id: uuid.UUID
    provider: str
    workspace: str
    agent: str | None = Field(description="The slug of the agent it is lent to; null: for my own calls from screens.")
    for_app: str = Field("", description="With no agent, what it is for: the workspace app (`<workspace>/<key>`) "
                                         "whose pages alone use it, or \"\" for my screens there that are in no app.")
    for_app_title: str | None = Field(None, description="That app's name, while it is installed.")
    account_label: str
    expires_at: datetime = Field(description="When it ends, and canopy-web lets go of it (revoked at the provider).")
    renews: bool = Field(False, description="canopy-web holds a refresh token until `expires_at`, so it keeps working "
                                            "until then (Salesforce). False: it is one access token, which cannot be "
                                            "renewed (Google, an hour at most).")


class OwnAgentOut(StrictModel):
    slug: str
    name: str
    workspace: str


class ConnectionsOut(StrictModel):
    providers: list[ProviderOut]
    connections: list[ConnectionOut]
    temporary: list[TemporaryAccessOut] = Field(
        default_factory=list, description="Access that ends by itself, while it lasts: lent to an agent for turns I "
                                          "start, or allowed for one app's pages or my screens in no app.")
    own_agent: OwnAgentOut | None = Field(
        default=None, description="The agent whose own login I am. Pages I open use that agent's connections, made on "
                                  "its accounts page, not ones of mine. Null for a person.")


class BrowserSigninOut(StrictModel):
    provider: str
    title: str
    must_be: str | None = Field(
        default=None, description="The address this sign-in must be (mine), when the browser signs it in with the "
                                  "browser's own account (`Provider.browser_account_switch`); null when it names no address.")
    switch_account: str = Field(
        default="", description="How I change which account the browser signs in with, when it is the browser's own.")


class ConnectionChoicesOut(StrictModel):
    signin_path: Literal["extension", "canopy_web"] = Field(
        description="How my apps reach Google and Salesforce: `extension`, through the Dimagi Canopy extension's "
                    "sign-ins on my computer, or `canopy_web`, through canopy-web's own grants (Allow when asked).")
    gmail_mode: dict[str, Literal["local", "server"]] = Field(
        description="Where each workspace app's Gmail work runs beside the extension's panel, keyed "
                    "`<workspace>/<app key>`: `local` (the Gmail tab) or `server`. An app not listed is `server`.")
    browser_signins: list[BrowserSigninOut] = Field(
        default_factory=list,
        description="The providers a person may sign in to in the browser (`Provider.browser_signin`), from the "
                    "provider registry: what Settings shows a sign-in row for when the extension has it too.")
    extension_ids: list[str] = Field(
        default_factory=list,
        description="The Dimagi Canopy extension ids this canopy talks to (`BROWSER_EXTENSION_IDS`), for a canopy tab "
                    "asking the extension for a sign-in. Not a choice: the same for everyone.")


class ConnectionChoicesIn(StrictModel):
    signin_path: Literal["extension", "canopy_web"] | None = None
    gmail_mode: dict[str, Literal["local", "server"] | None] | None = Field(
        default=None, description="Apps to change, keyed `<workspace>/<app key>`; null puts one back to `server`. "
                                  "Apps not named keep their mode.",
        json_schema_extra={"propertyNames": {"pattern": f"^{APP_REF}$"}})


class TemporaryEndedOut(StrictModel):
    outcome: Literal["revoked", "ended"] = Field(
        description="`revoked` at the provider, or `ended`: gone from canopy-web, the provider could not be reached, "
                    "and the token runs out by itself.")


class TemporaryTokenOut(StrictModel):
    access_token: str
    expires_at: datetime
    account_label: str


class OptionFieldOut(StrictModel):
    name: str = Field(description="The key in `options`.")
    label: str
    kind: Literal["url", "int", "text", "bool"]
    required: bool
    default: str | int | None = None
    help: str = Field(default="", description="What to enter and how it is used, for the form to show.")


class ConnectionAppOut(StrictModel):
    provider: str = Field(description="The provider's key, e.g. `salesforce`.")
    audience: str = Field(
        default="",
        description="Who connects with this app: \"people\" or \"agents\" for a provider with an app of each "
                    "(Google: a person's connection always uses the people app, an agent's the agents app, and one "
                    "never stands in for the other); empty for one whose single app serves both. Pass it as "
                    "`?audience=` to change or remove this app.")
    title: str = Field(description="The provider's display name, with the audience when it has one "
                                   "(\"Google (AI)\").")
    configured: bool = Field(description="A client id and secret are saved, so its audience can connect.")
    registers_itself: bool = Field(
        default=False, description="canopy registers this provider's OAuth client itself the first time someone "
                                   "connects, so there is nothing to set up.")
    client_id: str = Field(description="The OAuth client id (public); empty when nothing is saved.")
    has_secret: bool = Field(description="A client secret is saved and readable. The secret itself is never "
                                         "returned. False when the saved one can no longer be decrypted: "
                                         "enter it again.")
    options: dict[str, Any] = Field(default_factory=dict,
                                    description="The provider's own settings, as saved (see `option_fields`).")
    scopes: list[str] = Field(default_factory=list,
                              description="Extra scopes chosen from `scope_choices`, asked for on every connect.")
    scope_choices: list[ScopeChoiceOut] = Field(default_factory=list,
                                                description="Extra scopes this provider offers.")
    option_fields: list[OptionFieldOut] = Field(default_factory=list,
                                                description="The settings this provider takes.")
    callback_url: str = Field(description="Register this as the callback (redirect) URL of the OAuth client "
                                          "at the provider.")
    locked_options: list[str] = Field(
        default_factory=list,
        description="The `option_fields` that name the provider's authorization server (Salesforce: "
                    "`login_url`): like `client_id`, they cannot change while `connection_count` is above zero "
                    "(409 `app_locked`).")
    connection_count: int = Field(description="Connections made with this app; removing it disconnects them.")
    shared_with_children: bool = Field(
        default=False,
        description="The workspaces below this one may use this app when they have none of their own: a person "
                    "there signs in with it for their own screens (an hour of access, as here).")
    inherited_from: str | None = Field(
        default=None,
        description="Set when this workspace has no app of its own and its people's screens use an ancestor's "
                    "that it shares: that workspace's slug. Change it there.")
    updated_at: datetime | None = None
    configured_by_email: str = Field(default="", description="Who last saved it; empty if unknown.")


class ConnectionAppsOut(StrictModel):
    apps: list[ConnectionAppOut] = Field(description="One row per provider, set up or not.")


class ConnectionAppIn(StrictModel):
    client_id: str = Field(max_length=255, description="The OAuth client id (consumer key) from the provider.")
    client_secret: str = Field(
        default="", max_length=4096,
        description="The client secret. Blank keeps the saved one (send a new one to rotate it); required "
                    "the first time and with a new client id.")
    options: dict[str, Any] = Field(
        default_factory=dict,
        description="The provider's settings (`option_fields`), merged over the saved ones.")
    scopes: list[str] = Field(
        default_factory=list,
        description="The full list of extra scopes, from `scope_choices`; replaces the saved list.")
    shared_with_children: bool | None = Field(
        default=None,
        description="Let the workspaces below this one use this app when they have none of their own. Omitted "
                    "keeps the saved choice.")


class TurnConnectionsOut(StrictModel):
    providers: list[str] = Field(
        description="Provider keys the turn's agent has a connection for (its own or one shared "
                    "with it), sorted. Empty for most agents.")
    temporary: list[str] = Field(
        default_factory=list,
        description="Provider keys this turn has short-lived access for, from the person who started it. Read each "
                    "from `connections/{provider}/temporary`, not through the sealed route.")


class TurnMcpServerOut(StrictModel):
    name: str = Field(description="`<provider>-<server>`, e.g. `google-drive`: the harness's server name, so its "
                                  "tools are `mcp__<name>__<tool>`.")
    provider: str
    server: str = Field(description="The server's key in the provider's catalog (`gmail`, `drive`, …).")
    url: str = Field(description="The server to connect to (its no-confirmation variant when it has one).")
    allowed_tools: list[str] = Field(description="Tools the agent is given.")
    denied_tools: list[str] = Field(description="The server's other tools, for the harness to refuse.")
    tool_classes: list[str] = Field(description="The classes the agent is given (`read`, `change`, `delete`, `reach`).")
    account_label: str = Field(description="Whose account it is, for display.")


class TurnMcpOut(StrictModel):
    servers: list[TurnMcpServerOut] = Field(
        description="The MCP servers this turn's agent is given with the connections it can use, generated from "
                    "the providers' catalogs and the lends. No token: the box "
                    "holds it, and the harness reads it with `canopy cred connection-token <provider> --agent "
                    "<slug> --mcp-headers`. Empty for most agents.")


class ShareCandidateOut(StrictModel):
    kind: Literal["device", "member"]
    target: str = Field(description="The device's ECDH key thumbprint, or the owner's user id.")
    public_jwk: dict[str, Any] = Field(description="The key to seal to.")
    agent_id: str = Field(default="", description="The agent (pk) whose machine this is; empty for the owner "
                                                  "and their own computers.")
    runner_name: str = Field(default="", description="The machine's runner name; empty for the owner.")
    mine: bool = Field(description="The owner's own: their member key, or a machine they own.")
    rsa_kid: str = Field(default="", description="A machine's approved RSA-4096 key's thumbprint: its target in a "
                                                 "v3 share. Empty when it has none (a v3 share seals to its ECDH "
                                                 "key, `ecdh-es`), and for the owner (see `owner_rsa`).")
    rsa_public_jwk: dict[str, Any] | None = Field(default=None, description="That RSA public JWK.")
    kem_algs: list[str] = Field(default_factory=list,
                                description="The algorithms the crypto policy allows to this recipient, preferred "
                                            "first.")
    reads_connections_v3: bool = Field(
        default=False, description="A machine whose canopy CLI reads and writes connections v3 "
                                   "(`connections_v3_min_cli` or later) and that can sign what it writes back (its "
                                   "RSA key is not in KMS); true for the owner. A v3 share is sealed only to "
                                   "machines that do.")
    v3_why: str = Field(default="", description="Why a v3 share cannot be sealed to this machine, said to the "
                                                "owner; empty when `reads_connections_v3`.")
    reads_charters: bool = Field(
        default=False, description="A machine whose canopy CLI reads a statement carrying fleet charters "
                                   "(`charters_min_cli` or later); true for the owner. A machine reached only through "
                                   "a charter must; any other that does not keeps it and reads it once updated.")
    chartered: bool = Field(
        default=False, description="An agent's machine a live fleet charter of the owner's covers, for that agent's "
                                   "organisation (one of `my_charters`): signing that charter into the statement "
                                   "reaches it with no one vouching for it.")


class ShareCharterOut(StrictModel):
    """One of the signer's own live fleet charters for the connection's organisation, in the shape a
    statement's `charters` holds it. The browser signs it in only after checking `sig` with its own key."""
    tree_root: str
    fleet_id: str
    ecdh_jkt: str = Field(description="The fleet's ECDH key thumbprint: the machines it covers.")
    aws_account: str
    role_arn: str
    owner: str
    issued_at: str
    by_jkt: str = Field(description="The signer's vault key thumbprint.")
    sig: str = Field(description="The signer's ECDSA P-256 (P1363) signature over the charter message.")


class OwnerRsaOut(StrictModel):
    kid: str = Field(description="The owner's RSA-4096 person key's thumbprint: a v3 statement's `by_kid`.")
    public_jwk: dict[str, Any] = Field(description="The RSA public JWK: it verifies a v3 statement and the owner's "
                                                   "v3 writer signatures, and the owner's v3 entry is sealed to it.")
    binding: dict[str, Any] = Field(description="The owner's P-256 key's signature binding it (zk-v3 §4: "
                                                "`{sig_alg: es256, by_kid, sig}` over "
                                                "`canopy-vault/v3/rsa-key|{user_id}|{owner_key}|rsa-oaep-4096|{kid}`): "
                                                "trust the RSA key only once this verifies under the key whose "
                                                "thumbprint is `owner_key`.")


class ShareOwnerOut(StrictModel):
    user_id: str
    public_jwk: dict[str, Any] = Field(description="The owner's member public key, whose thumbprint is the "
                                                   "`owner_key` sealed in the envelope.")


class ShareAgentOut(StrictModel):
    id: str = Field(description="The agent's pk, as a statement lists it.")
    slug: str
    name: str


class ShareTeamOut(StrictModel):
    slug: str = Field(description="The team's slug, as a share names it in `teams`.")
    name: str
    agents: list[ShareAgentOut] = Field(description="The team's agents (not the connection's own agent). Sharing "
                                                    "with the team lends it to every one of them.")
    shared: bool = Field(description="The connection is shared with this team now.")
    tool_classes: list[str] = Field(description="What the team's agents are given when lent it through the team.")
    waiting: list[str] = Field(default_factory=list,
                               description="Agent ids of the team the signed statement does not list yet: they "
                                           "joined since the last share and get nothing until it is shared again.")
    left: list[str] = Field(default_factory=list,
                            description="Agent ids lent it through the team that have left it: no longer handed it.")


class ShareServerRsaOut(StrictModel):
    kid: str = Field(description="The RSA-4096 recipient key's thumbprint: what a v3 statement's `canopy_web` names.")
    public_jwk: dict[str, Any] = Field(description="The recipient key (RSA public JWK) a v3 entry is sealed to, "
                                                   "rsa-oaep-4096.")
    signer_kid: str = Field(description="The RSA-4096 signing key's thumbprint: what a v3 statement's "
                                        "`canopy_web_signer` names.")
    signer_public_jwk: dict[str, Any] = Field(description="The key canopy-web signs its v3 writes with "
                                                          "(rsa-pss-4096).")


class ShareServerOut(StrictModel):
    available: bool = Field(
        description="canopy-web has a key it can be sealed to and could read it just now. False when none is set "
                    "up or the key service is failing; then `thumbprint` is empty and `public_jwk` null.")
    thumbprint: str = Field(description="The key's thumbprint, which a statement's `canopy_web` names; empty when "
                                        "not `available`.")
    public_jwk: dict[str, Any] | None = Field(
        default=None, description="The key (P-256 public JWK) to seal to; null when not `available`.")
    on: bool = Field(description="canopy-web may use this connection now (the switch on the row).")
    statements_enabled: bool = Field(
        description="This deployment accepts a statement naming canopy-web. When false, sharing with it is refused.")
    provider_calls: bool = Field(description="canopy-web makes calls for this provider and this connection is not "
                                             "lent with limits; the switch is shown only when true.")
    reachable: bool | None = Field(
        description="The stored envelope is sealed to canopy-web's key now, so it can use the connection. False "
                    "when the switch is off, or on but the key could not be used at sign-in. Null when the switch "
                    "is on and the key can't be read right now.")
    rsa: ShareServerRsaOut | None = Field(
        default=None, description="canopy-web's RSA-4096 keys for connections v3, when "
                                  "this deployment has them and they could be read just now; null otherwise, and a "
                                  "share stays v1.")


class ShareGrantOut(StrictModel):
    id: str = Field(description="The agent's id; empty for an agent in a team the viewer is not in.")
    slug: str = Field(description="The agent's slug; empty for an agent in a team the viewer is not in.")
    name: str = Field(description="The agent's name; \"an agent elsewhere\" for one in a team the viewer is not in.")
    via_team: str = Field(default="", description="The slug of the team it is lent through; `elsewhere` for a team "
                                                  "the viewer is not in; empty when it is lent on its own.")
    tool_classes: list[str] = Field(default_factory=list, description="The MCP tool classes it is given.")
    may_remove: bool = Field(default=False, description="The viewer may take it off, with no passkey "
                                                        "(`DELETE …/grants/{agent}`).")


class ShareStateOut(StrictModel):
    id: uuid.UUID
    binding: str = Field(description="`connection:<uuid>`, the binding id both envelopes are sealed to.")
    provider: str
    title: str = Field(default="", description="The provider's display name for this connection's app, "
                                               "e.g. \"Google (AI)\".")
    account_id: str
    account_label: str
    state: Literal["unshared", "active", "revoking"]
    sealed: str = Field(description="The refresh envelope (`zks1`); only its recipients can open it.")
    sealed_sig: dict[str, Any] | None = Field(
        default=None, description="Its writer MACs; null only on canopy-web's first seal, at connect.")
    sealed_digest: str = Field(description="SHA-256 of `sealed`: the `expect` of the next write.")
    access_sealed: str = Field(description="The access envelope; empty until a machine first refreshes.")
    access_sig: dict[str, Any] | None = None
    statement: dict[str, Any] | None = Field(
        default=None, description="The stored signed grant statement; null before the first share.")
    statement_sig: str = Field(
        default="", description="The owner's signature over `statement`; a device writer counts only under a "
                                "statement this verifies. Empty before the first share.")
    endorsers: list[str] = Field(
        default_factory=list,
        description="The stored statement's `endorsers`: key thumbprints of the people, besides the owner, whose "
                    "endorsement of a machine it accepts. Empty before the first share.")
    owner: ShareOwnerOut
    owner_agent: ShareAgentOut | None = Field(
        default=None, description="The agent whose connection this is, which the statement must list; null for a "
                                  "person's.")
    candidates: list[ShareCandidateOut] = Field(
        description="Everyone the owner could seal to: their member key, each machine of an agent they could "
                    "lend it to (one row per agent that admits it), and their own computers. A machine is sealed "
                    "to only when the statement allows it AND the browser trusts its endorsement.")
    endorsements: list[ZkEndorsementOut] = Field(
        default_factory=list, description="Endorsements of those machines' keys and of the device that last wrote "
                                          "each envelope, each with its `agent_id` and its signer's "
                                          "`by_public_jwk`, whose thumbprint is what `endorsers` lists.")
    agents: list[ShareAgentOut] = Field(description="The agents the owner may lend it to.")
    agent_tools: list[AgentToolsOut] = Field(
        default_factory=list, description="Each agent it is lent to now (not its owner agent) and the MCP tool "
                                          "classes that agent is given, by slug.")
    teams: list[ShareTeamOut] = Field(default_factory=list,
                                      description="The teams the owner may share it with: those they are in that "
                                                  "its app reaches.")
    granted: list[ShareGrantOut] = Field(default_factory=list,
                                         description="Each agent it is lent to now (not its owner agent), as the "
                                                     "viewer may read it.")
    teams_elsewhere: int = Field(default=0, description="How many teams it is shared with that the viewer is not in.")
    unreachable: list[UnreachableOut] = Field(
        default_factory=list,
        description="Agents the statement lends it to that no machine can receive it for, so they cannot use it yet "
                    "(never one in a team the viewer is not in). Empty unless `active`.")
    removed: list[str] = Field(default_factory=list,
                               description="Ids of agents taken off it with no passkey. A share that names one again "
                                           "must list it in `add_agents`, or it is refused (409 `agent_removed`).")
    server: ShareServerOut = Field(description="canopy-web as a reader of this connection.")
    expires_at: datetime | None = Field(
        default=None, description="When this lend ends and it is disconnected; null when it has no time limit.")
    owner_turns_only: bool = Field(default=False, description="Agents use it only on turns its owner started.")
    owner_rsa: OwnerRsaOut | None = Field(
        default=None, description="The owner's RSA-4096 key, when their keyset has one bound to `owner.public_jwk`: "
                                  "what signs a v3 share. Null: only v1 can be written.")
    statement_v: Literal[0, 1, 3] = Field(
        default=0, description="The stored statement's format (0 before the first share). Once 3, a share must be "
                               "v3 (409 `statement_downgrade`).")
    connections_v3_min_cli: str = Field(
        default="", description="The first canopy CLI that reads connections v3, to name in what a machine needs.")
    my_charters: list[ShareCharterOut] = Field(
        default_factory=list,
        description="The signer's own live fleet charters for the organisation the connection's app is in, signed "
                    "with the key the envelope names. A v1 statement may carry those covering a machine it reaches "
                    "(`charters`), so the fleet's machines need no per-agent confirmation.")
    charters_min_cli: str = Field(default="", description="The first canopy CLI that reads a statement with "
                                                          "`charters`, to name in what a machine needs.")
    needs_update: list[NeedsUpdateOut] = Field(
        default_factory=list,
        description=NEEDS_UPDATE_DOC[:-len("Empty while the statement carries no charters.")]
        + "Also listed before a share while one of `my_charters` could be signed in.")
    vault_setup: list[str] = Field(
        default_factory=list,
        description="Slugs of agents the connection is lent to (or may be) whose vault has no key yet and that the "
                    "signer may set one up for (every stored secret is sealed to them). The share's passkey touch "
                    "sets it up, so a fleet charter reaches the agent's own secrets too.")
    vault_setup_on_add: list[str] = Field(
        default_factory=list,
        description="Slugs of agents the page offers (on their own or in a team) that the connection is not lent to "
                    "yet, whose vault has no key and that the signer may set one up for: adding one sets its vault "
                    "up in the same passkey touch, so the page names them before it.")


class ShareIn(StrictModel):
    statement: dict[str, Any] = Field(description="The grant statement (contract §0.3), signed. `v: 1` or `v: 3`.")
    sig: str = Field(max_length=1024, description="The owner's signature over it, base64url: ECDSA P-256 (P1363) "
                                                  "for v1, RSASSA-PSS-SHA256 by their RSA key for v3.")
    by_jkt: str = Field(max_length=64, description="The signer's member key thumbprint: the `owner_key`.")
    sealed: str = Field(description="The refresh envelope, re-sealed to the owner and the machines the "
                                    "statement allows.")
    sealed_sig: dict[str, Any] | None = Field(description="Its writer MACs, by the owner's member key (v1); its v3 "
                                                          "writer signature, by their RSA key (v3).")
    access_sealed: str | None = Field(default=None, description="The access envelope re-sealed likewise, "
                                                                "when there is one.")
    access_sig: dict[str, Any] | None = None
    expect: str = Field(max_length=64, description="`sealed_digest` as read: the write replaces exactly that.")
    teams: list[str] | None = Field(default=None, max_length=50,
                                    description="Slugs of the teams it is shared with from now on (a team left out "
                                                "stops being shared with). The statement must list every agent of "
                                                "each that the signer administers. Omitted: the teams stay as they "
                                                "are and are not checked (a reconnect's automatic re-share).")
    add_agents: list[str] = Field(default_factory=list, max_length=200,
                                  description="Ids of the agents the owner is adding with this share. An agent taken "
                                              "off the connection (`removed` in the share state) is lent it again "
                                              "only when listed here.")


# ---- a machine's material, lease and write-back (routes 7-12) ----------------------

class MaterialAppOut(StrictModel):
    client_id: str = Field(description="The app's OAuth client id; a machine refuses material whose client id "
                                       "differs from the one sealed in the envelope.")
    client_secret: str = Field(description="The app's client secret, to refresh with. Only ever in this "
                                           "response, to a machine that proved itself.")
    options: dict[str, Any] = Field(default_factory=dict,
                                    description="The app's settings; only `access_token_seconds` is read.")


class MaterialRecipientOut(StrictModel):
    kind: Literal["device", "member"]
    target: str = Field(description="A device's ECDH key thumbprint, or the owner's user id.")
    public_jwk: dict[str, Any]
    runner_name: str = Field(default="", description="The device's runner name; empty for the owner.")


class MaterialRecipientV3Out(StrictModel):
    kind: Literal["device", "member"]
    target: str = Field(description="What a v3 entry to it is named: a machine's RSA kid (its ECDH thumbprint "
                                    "while it has no RSA key), canopy-web's RSA recipient kid, the owner's user id.")
    public_jwk: dict[str, Any] = Field(description="The key to seal its entry to.")
    alg: Literal["rsa-oaep-4096", "ecdh-es"] = Field(description="The alg its entry must be made with.")
    runner_name: str = Field(default="", description="The machine's runner name (`canopy-web` for canopy-web); "
                                                     "empty for the owner.")


class MaterialYouV3Out(StrictModel):
    target: str = Field(description="This machine's name in a v3 connection: its `by.target` when it writes, and "
                                    "its entry's target.")
    public_jwk: dict[str, Any] = Field(description="The key `target` names: the one this machine signs with "
                                                   "(`by.public_jwk`) and opens its entry with.")
    alg: Literal["rsa-oaep-4096", "ecdh-es"] = Field(description="What its entry is sealed with.")
    sig_alg: Literal["rsa-pss-4096", "es256"] = Field(description="What it signs a write with.")


class ConnectionV3MaterialOut(StrictModel):
    owner_rsa: OwnerRsaOut | None = Field(
        description="The owner's RSA person key: it signs the statement and the owner's writes. Trust it only through "
                    "`binding` under the P-256 key `owner_key` names. Null only for an owner whose account is gone.")
    recipients: list[MaterialRecipientV3Out] = Field(
        description="`recipients` with the alg each entry must use. A write-back seals to exactly these (each to "
                    "its key by its alg), narrowed by what the signed statement allows.")
    server: ShareServerRsaOut | None = Field(
        default=None, description="canopy-web's RSA recipient and signing keys, when the statement names them and "
                                  "they could be read: `kid` must be the statement's `canopy_web`, `signer_kid` its "
                                  "`canopy_web_signer`.")
    you: MaterialYouV3Out | None = Field(default=None, description="How this machine is named and signs.")


class MaterialLeaseOut(StrictModel):
    mine: bool = Field(description="This machine holds the refresh lease.")
    ttl_seconds: int = Field(description="Seconds the lease has left, by canopy-web's clock.")


class ConnectionMaterialOut(StrictModel):
    id: uuid.UUID
    provider: str
    workspace: str = Field(description="The workspace whose app made the connection.")
    binding: str = Field(description="`connection:<uuid>`, the binding id both envelopes are sealed to.")
    account_id: str
    account_label: str
    sealed: str = Field(description="The refresh envelope (`zks1`); this machine opens it with its ECDH key.")
    sealed_sig: dict[str, Any] | None = Field(default=None, description="Its writer MACs.")
    sealed_digest: str = Field(description="SHA-256 of `sealed`: the `expect` of a write-back.")
    access_sealed: str = Field(description="The access envelope; empty until a machine first refreshes.")
    access_sig: dict[str, Any] | None = None
    access_expires_at: datetime | None = Field(
        default=None, description="When the sealed access token expires, so a machine can decide without "
                                  "opening it.")
    statement: dict[str, Any] | None = Field(default=None, description="The owner's signed grant statement.")
    statement_sig: str = Field(description="Its signature, by the owner's key.")
    owner: ShareOwnerOut
    endorsements: list[ZkEndorsementOut] = Field(
        default_factory=list,
        description="Endorsements of the recipient machines' keys and of the device that last wrote each envelope "
                    "(even one no longer a recipient), each with its `agent_id`.")
    recipients: list[MaterialRecipientOut] = Field(
        description="Who canopy-web lets the envelopes reach now. A machine seals only to those the signed "
                    "statement also allows: this list narrows, never widens.")
    app: MaterialAppOut
    withdrawn_charters: list[str] | None = Field(
        default=None,
        description="Present only when the statement carries `charters`: signatures of fleet charters withdrawn (or "
                    "whose fleet or tree was retired) in the organisations they are for. A box counts none of them.")
    lease: MaterialLeaseOut | None = Field(default=None,
                                           description="The live refresh lease, if any; null when none is held.")
    rotates_refresh_token: bool = Field(description="A refresh may hand back a new refresh token (write it back "
                                                    "as `sealed`).")
    agent_id: str = Field(default="", description="On a turn's read: the pk of the agent it is for, as the statement "
                                                  "lists it. A box refuses a statement that does not list it.")
    agent_slug: str = Field(default="", description="On a turn's read: that agent's slug. A box refuses material for "
                                                    "another agent than the one it is staging.")
    v3: ConnectionV3MaterialOut | None = Field(
        default=None, description="Present only for a connection shared as v3 (`statement.v` 3: `zks3` envelopes, "
                                  "v3 writer signatures). Absent, never null, for v1, so a "
                                  "v1 answer is what it always was.")

    @model_serializer(mode="wrap")
    def _no_v3_for_v1(self, handler):
        # A v1 connection's answer stays byte for byte what older CLIs read: no `v3` member at all.
        out = handler(self)
        if isinstance(out, dict):
            for optional in ("v3", "withdrawn_charters"):
                if out.get(optional) is None:
                    out.pop(optional, None)
        return out


class LeaseIn(StrictModel):
    lease_id: uuid.UUID | None = Field(default=None, description="The lease this machine holds, to renew it.")


class LeaseOut(StrictModel):
    lease_id: uuid.UUID
    ttl_seconds: int = Field(description="How long the lease lasts from now; renew before it runs out, on the "
                                         "machine's own monotonic clock.")
    expires_at: datetime


class WriteBackIn(StrictModel):
    lease_id: uuid.UUID
    sealed: str | None = Field(default=None, description="The refresh envelope, only when the refresh token "
                                                         "rotated.")
    sealed_sig: dict[str, Any] | None = None
    access_sealed: str = Field(description="The new access envelope, to the same recipients.")
    access_sig: dict[str, Any] | None = Field(description="Its writer MACs, by this machine's ECDH key (v1), or its v3 "
                                                          "writer signature by the key `v3.you` names (v3). Either "
                                                          "binds the SHA-256 (hex) of the stored `access_sealed` it "
                                                          "replaces (empty string when none), not `expect`.")
    access_expires_at: datetime
    expect: str = Field(max_length=64, description="`sealed_digest` as read: the refresh envelope's write replaces "
                                                   "exactly that. (The access envelope's writer MAC names the "
                                                   "digest of the stored `access_sealed` instead.)")
    rotated: bool = Field(description="The provider handed back a new refresh token.")


class WriteBackOut(StrictModel):
    sealed_digest: str = Field(description="The digest now stored: the `expect` of the next write.")


class ReconnectRequiredIn(StrictModel):
    lease_id: uuid.UUID
    error: str = Field(max_length=100, description="The provider's error code; only `invalid_grant` marks the "
                                                   "connection `needs_reconnect`.")
    detail: str = Field(default="", max_length=300,
                        description="The provider's description of the refusal, scrubbed of anything the machine "
                                    "sent it. Recorded with the error; never a token.")


class ConnectionKeeperWorkOut(ConnectionMaterialOut):
    waiting: list[str] = Field(default_factory=list, description="The machines the statement allows that hold no "
                                                                 "copy yet, by their target (ECDH thumbprint; in a "
                                                                 "v3 connection, `v3.recipients`' target): re-seal "
                                                                 "for them.")
    revoking: bool = Field(description="Being disconnected: revoke it and confirm.")
    revoke_at_provider: bool = Field(description="Revoke at the provider too; false while another connection of "
                                                 "the same account through the same app remains.")


class ConnectionKeeperOut(StrictModel):
    connections: list[ConnectionKeeperWorkOut]


class ResealIn(StrictModel):
    sealed: str = Field(description="The same refresh plaintext, re-sealed to the owner and allowed machines.")
    sealed_sig: dict[str, Any] | None = Field(description="Its writer MACs, by this box's ECDH key; for a v3 "
                                                          "connection its v3 writer signature.")
    access_sealed: str = Field(default="", description="The access envelope re-sealed likewise; empty only "
                                                       "when none is stored.")
    access_sig: dict[str, Any] | None = None
    expect: str = Field(max_length=64, description="`sealed_digest` as read.")


class ResealOut(StrictModel):
    machines: list[str] = Field(description="The machines it is now sealed to.")


class RevokedIn(StrictModel):
    revoked: bool = Field(description="Revoked at the provider (or told not to); false when that failed.")
    error: str = Field(default="", max_length=100, description="The provider's error code, when it failed.")


class ViewSurfaceIn(StrictModel):
    kind: Literal["view"]
    id: int = Field(description="The dynamic view.")
    version: int = Field(description="The revision the page drew. What that revision declares is what is checked, "
                                     "not the view's latest.")


class AppSurfaceIn(StrictModel):
    kind: Literal["app"]
    workspace: str = Field(description="The workspace the app is installed in.")
    key: str = Field(description="The installed app's key.")


class ConnectionCallIn(StrictModel):
    method: str = Field(description="`GET`, `POST`, `PATCH` or `DELETE`.")
    path: str = Field(description="Relative to Salesforce's API root, for example `query`, `query/<nextRecordsUrl "
                                  "locator>` or `sobjects/Lead/00Q…`; `composite/batch` and `composite/sobjects` hold "
                                  "several calls, each checked as if made alone. Plain names and slashes only.")
    query: dict[str, str | list[str]] | None = Field(default=None, description="The query string, as names and text.")
    body: Any = Field(default=None, description="The JSON body to send, on a `POST` or `PATCH`.")
    surface: Annotated[ViewSurfaceIn | AppSurfaceIn, Field(discriminator="kind")] = Field(
        description="The screen making the call: its own workspace's connection is the one used.")
    as_: Literal["viewer", "shared"] = Field(
        default="viewer", alias="as", description="Whose connection: the viewer's own, or one an agent shared.")
    agent: str | None = Field(default=None, description="With `as: shared`, the agent whose connection it is.")
    operation_id: str | None = Field(default=None, max_length=100, description="The click a write belongs to.")
    allow_duplicates: bool = Field(default=False, description="Salesforce only, on a `POST` or `PATCH` of "
                                                              "`sobjects/<type>` or `sobjects/<type>/<id>`: save even "
                                                              "though the org's duplicate rules warned (\"Create "
                                                              "anyway\"). Refused on any other call.")
    # Never logged, stored, audited or answered (`access_sources.BrowserSource`); no length or pattern here, so
    # a validation error can never echo it back: it is checked in `BrowserSource.checked`.
    browser_token: str | None = Field(
        default=None, repr=False,
        description="An access token for the viewer's own account, from the Dimagi Canopy extension, used for this "
                    "call only. Accepted only when the viewer chose the extension in Settings → Connections.")
    browser_extra: dict[str, str] | None = Field(
        default=None, max_length=8,
        description="What the extension sent beside `browser_token`, as that provider's sign-in puts it (an org's "
                    "address, say). Opaque here; the provider's own check reads it and must accept it.")
    browser_signin: Literal["signed_out", "not_configured"] | None = Field(
        default=None, description="The extension answered with no token, and why: the refusal then says to sign in "
                                  "there.")


class ConnectionOperationIn(StrictModel):
    surface: Annotated[ViewSurfaceIn | AppSurfaceIn, Field(discriminator="kind")] = Field(
        description="The screen the writes will come from, at the revision the page drew.")


class OperationWriteOut(StrictModel):
    provider: str
    method: str
    path: str = Field(description="A declared pattern: `*` stands for one segment.")


class ConnectionOperationOut(StrictModel):
    operation_id: uuid.UUID = Field(description="Send this with each write.")
    expires_at: datetime = Field(description="When it ends unless a write comes first: each write moves this "
                                             "`idle_seconds` from then.")
    hard_limit_at: datetime = Field(description="When it ends whatever is written: 10 minutes from the click (an "
                                                 "hour on a screen that only changes Drive labels).")
    writes: list[OperationWriteOut] = Field(description="What this screen may write. Each write is still checked.")
    max_writes: int = Field(description="How many writes this click covers: 500, or 20000 on a screen that only "
                                        "changes Drive labels.")
    idle_seconds: int = Field(description="How long after its last write it ends: 120, or 900 on a screen that only "
                                          "changes Drive labels.")
    hard_limit_seconds: int = Field(description="How long after the click it ends, whatever is written.")


class SurfaceLineOut(StrictModel):
    method: str
    path: str


class SurfaceLineIn(StrictModel):
    method: str = Field(max_length=10)
    path: str = Field(max_length=2000)


class SurfaceSharePreviewOut(StrictModel):
    kind: str
    ref: str = Field(description="The canonical spelling: send this one.")
    title: str
    reads: list[SurfaceLineOut] = Field(description="What it declares of this agent now. Send back as `expected_reads`.")
    writes: list[SurfaceLineOut] = Field(description="Likewise, as `expected_writes`.")


class SurfaceShareIn(StrictModel):
    kind: Literal["project", "app"]
    ref: str = Field(max_length=200, description="A project's id, or an app's `<workspace>/<key>`.")
    expected_reads: list[SurfaceLineIn] = Field(description="The reads the person saw in the preview.")
    expected_writes: list[SurfaceLineIn] = Field(description="The writes the person saw in the preview.")


class SurfaceShareOut(StrictModel):
    id: int
    kind: str
    ref: str
    title: str | None = Field(description="The project's or app's name. Null when it no longer exists.")
    account_label: str = Field(description="The account this shares. Its admins' to see: a screen's refusal never says.")
    approved_reads: list[SurfaceLineOut]
    approved_writes: list[SurfaceLineOut]
    pending_reads: list[SurfaceLineOut] = Field(description="Declared now and not approved.")
    pending_writes: list[SurfaceLineOut] = Field(description="Declared now and not approved.")
    needs_approval: bool = Field(description="Something is pending, so the screens that declare it have stopped.")


class SurfaceSharesOut(StrictModel):
    shares: list[SurfaceShareOut]


class ConnectionCallOut(StrictModel):
    status: int = Field(description="The provider's own status, also when it refused the call.")
    body: Any = Field(default=None, description="The provider's JSON answer. Null when it sent none, or not JSON.")
    text: str | None = Field(default=None, description="The start of an answer that was not JSON. Absent otherwise.")
    limits: str | None = Field(default=None, description="Salesforce's `Sforce-Limit-Info` header as it came "
                                                         "(`api-usage=18/15000`): the org's API use. Absent when "
                                                         "it sent none.")
