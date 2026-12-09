# Cryptography inventory: canopy-web, connect-labs, ace-web, canopy

As of 2026-12-09, from `origin/main` of each repo (canopy-web `43db9e9`, connect-labs `6c2ad0b`,
ace-web `4683448`, canopy `cc05a3c`). Built for the post-quantum (PQ) migration. The design
for the biggest item is [`docs/design/pq-hybrid-vault-wraps.md`](../design/pq-hybrid-vault-wraps.md).

Paths are relative to each repo's root. Line numbers drift; search for the symbol if one is off.

## How to read the table

- **HNDL** is "harvest now, decrypt later": someone records or copies ciphertext today and
  opens it once a large quantum computer breaks the public-key step.
  - **high**: confidential, long-lived data that only a classical public-key step protects, and
    that is stored or crosses a network.
  - **med**: the same, but short-lived, less sensitive, or inside the VPC.
  - **low**: symmetric crypto (AES-256, HMAC, SHA-2), or a signature / authentication step,
    which a future break cannot apply to the past.
- **Phase**: **now** (config, days), **weeks**, **Q1-Q2 2027** (the vault project),
  **2028-31** (signatures and certificates, following the standards deadlines).

## Top findings by exposure

1. **canopy-web vault public-key wraps** (P-256 ECDH-ES) protect every agent and workspace vault
   key, the `zks1` envelopes (OAuth refresh tokens, Gmail tokens, sealed AWS IAM keys, PATs,
   chat secrets) and sensitive conversations (`cc1`, `cf1`). Everything is stored. Phase Q1-Q2 2027.
2. **connect-labs `sealed_output`** (X25519) prints sealed prod command output into the
   GitHub Actions log of a **public** repo. Anyone can harvest it. Two demo seed scripts do the
   same with RSA-2048. Phase weeks.
3. **TLS at the shared labs ALB** is classical for labs, ace-web and canopy-web. It carries
   PHI pages, session cookies, uploaded OAuth blobs, and the PersonalID channel keys sent to
   workers' phones. Phase now (a policy change).
4. **connect-labs messaging channel keys** (AES-256) are sent to phones over that classical TLS
   and never rotate. One broken handshake opens a worker's whole channel history. Phase weeks
   (needs the mobile app, see the connect-labs issue).
5. **KMS P-256 keys** (canopy-web's connections recipient key, cloud runner ECDH keys) have no
   ML-KEM counterpart in KMS and cannot be rotated in place. Phase Q1-Q2 2027.
