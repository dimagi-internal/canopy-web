# Moving canopy-web's connections key to RSA-4096 (connections v3)

canopy-web can be one more recipient of a sealed connection (an owner's Salesforce or Google
token), through a KMS key it holds. That key is `ECC_NIST_P256`, which the crypto policy rules out
for stored ciphertext, and KMS cannot rotate an asymmetric key. Connections v3
(`docs/vault/connections-v3/connections_v3_reference.py`) seal canopy-web's entry `rsa-oaep-4096`
to a new KMS `RSA_4096` `ENCRYPT_DECRYPT` key and sign what canopy-web writes `rsa-pss-4096` with a
KMS `RSA_4096` `SIGN_VERIFY` key (a KMS RSA key either decrypts or signs). The owner's statement
names both keys by kid, so moving a connection onto them is the owner re-sharing it. The design is
`docs/architecture/vault-crypto.md` § Connections v3.

## What is in place, and what is not yet

- canopy-web reads a v3 connection: it opens a `zks3` access envelope through KMS `Decrypt`,
  checks the writer's signature and the v3 statement (`server_tokens`, `wire_v3`, `server_key_rsa`),
  and publishes its two RSA keys to the owner's browser (`ShareServerOut.rsa`).
- canopy-web refreshes a v3 connection itself: it re-seals `zks3` to each recipient by its alg and
  signs the write with the signing key (KMS `Sign`, `server_tokens._seal_v3`).
- The owner's browser writes a v3 share, and `sharing.share` accepts it, when every recipient can be
  reached by v3: the owner has an RSA key (made at their next unlock), canopy-web's RSA keys are set
  if the owner lets canopy-web use the connection, and every machine it reaches runs a canopy CLI at
  `canopy_release.CONNECTIONS_V3_MIN_CLI` or later and can sign what it writes back
  (`sharing.signs_v3`). Otherwise the share stays v1. Once a connection is v3 it is never shared as
  v1 again (409 `statement_downgrade`); a machine that can't take v3 is left out, with the reason,
  until it can. Settings → Connections marks a v1 connection "Classical (P-256)" and
  offers "Re-share to upgrade" when a re-share would make it v3.
- The canopy CLI reads and writes v3 from the version `CONNECTIONS_V3_MIN_CLI` names. A machine
  writes back with its own key, so it must hold one that signs: an RSA key in memory (software,
  DPAPI, or sealed by a Secure Enclave / TPM) or, with no RSA key, a software P-256 key. A cloud
  runner's keys are in AWS KMS (`ENCRYPT_DECRYPT` and `KEY_AGREEMENT`), which cannot sign, so a
  connection that reaches a cloud runner stays v1 until runners get a signing key.

## Steps

0. **The CLI minimum** is set (`CONNECTIONS_V3_MIN_CLI`). Machines move as their runners update;
   nothing to do.
1. **Deploy the key stack.** `deploy/aws/canopy-web-connections-key.cfn.yaml` now holds `RsaKey`
   and `RsaSignKey` beside the P-256 `ConnectionsKey`, which is unchanged. Update the stack by hand
   (the pipeline does not deploy it); its outputs `RsaKeyAlias` (`alias/canopy-web-connections-rsa`)
   and `RsaSignKeyAlias` (`alias/canopy-web-connections-rsa-sign`) are what the next step needs.
   Both keys are `Retain`: an envelope sealed to a deleted key is lost.
2. **Point canopy-web at them.** Set the canopy-web stack's `ConnectionsServerRsaKmsKey` and
   `ConnectionsServerRsaSignKmsKey` parameters to those aliases and deploy. They reach the task as
   `CONNECTIONS_SERVER_RSA_KMS_KEY` and `CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY`. Both empty (the
   default) is v1 only, exactly as before; one alone counts as unset. Check:
   `manage.py shell -c "from apps.connections import server_key_rsa as k; print(k.kid(k.RECIPIENT), k.kid(k.SIGNER))"`
   prints two kids, and a connection's share state carries `server.rsa`.
3. **Owners re-share.** Each owner opens a connection's page (or "Re-share to upgrade" in
   Settings → Connections) and presses "Share again with your passkey" under Details: the new
   statement is v3 and names both kids, and the envelopes are `zks3`. The connection's page (under Details) says whether a share will be RSA-4096 and, if not, why. A
   connection nobody re-shares keeps working on the P-256 key. Watch the count go down:
   `manage.py crypto_coverage` → `connections.envelopes` (`v1` against `v3`) and
   `connections.writers`.
4. **Retire the P-256 key** only when `connections.envelopes.v1` is 0: empty
   `ConnectionsServerKmsKey` and deploy. Do not delete the key itself while any v1 envelope that
   names it might be restored from a backup.

## Rolling back

Empty the two RSA parameters and deploy. v1 connections are untouched; a v3 connection then
behaves as switched off for canopy-web (machines that read v3 still use it) until the parameters
are set again. Never delete either RSA key.
