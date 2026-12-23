"""OAuth connections (Salesforce, Google), sealed to their owner.

THE CONTRACT. canopy-web holds no token it can read or use. At connect it
exchanges the code, runs the policy checks and seals the refresh token to the
owner's vault key at once; after that it stores ciphertext, relays it to the
machines the owner's signed grant statement allows, and never refreshes or
revokes. Machines refresh and write back (one lease holder at a time), cloud
boxes re-seal for newly allowed machines and revoke at the provider. The app's
client secret (`ConnectionApp`, Fernet) is the one secret canopy-web keeps, and
it leaves only in a material response to an authenticated machine.

WHERE THINGS LIVE
- `services.py` connect and disconnect; the audit/log vocabulary (`record()`)
- `sharing.py` the signed statement and the envelope sealed to it
- `recipients.py` who may open a connection; `wire.py` the envelope wire format (v1), `wire_v3.py` v3's
  (RSA-4096: docs/vault/connections-v3/)
- `tokens.py` / `proofs.py` material, lease, write-back; device proof
- `server_tokens.py` canopy-web opening, refreshing and revoking through its own key (`server_key.py`;
  a v3 connection through its RSA keys, `server_key_rsa.py`)
- `keeper.py` re-seal, revoke confirmation, the sweeps
- `providers/` one module per provider
- `mcp_catalog.py` + `mcp_catalogs/` a provider's MCP servers and their tools (a checked-in snapshot,
  `manage.py mcp_catalog <provider> --check`); `mcp_manifest.py` generates, from the connections and
  lends, which of those servers a turn's agent is given (docs/architecture/vault-connections.md)
- `agent_calls.py` an agent's own call from inside its run, for a provider whose tools are canopy's own:
  Salesforce's (`api_salesforce.py`, `salesforce_tools.py`)

AUDIT. One vocabulary, `services.AUDITED`: `connected`, `disconnected`,
`shared`, `granted`, `grant_revoked`, `token_issued` (names `to`, the `runner`
and `machine`, and the `turn`), `refreshed` (`rotated`), `server_refreshed`,
`server_use_on`, `server_use_off`, `resealed`, `revoked`,
`revoke_unconfirmed`, `lease_expired_unwritten`, `reconnect_required`,
`app_configured`, `app_removed`, `grant_tools_changed` (a lend's MCP tool classes). Never a token, code, verifier or client secret
in any event, log line or response other than the material response's `app`.
"""
