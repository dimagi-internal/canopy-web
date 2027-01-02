# Moving service signing keys to RSA-4096 (PS256)

The crypto policy rules out Ed25519 and the NIST curves for keys we hold. The keys services use
to sign JWS to each other (canopy's OAuth client and DPoP keys, canopy-web's own host key, every
host site's signing key) move to RSA-4096, signing `PS256` (RSASSA-PSS, SHA-256, MGF1-SHA-256,
32-byte salt). The algorithm follows the key (`canopy_sdk.keys.alg_for`), so a move is a key swap,
with the old public key kept verifiable for one rotation window. The design is
`docs/architecture/vault-crypto.md` § Service signing keys.

Hardware DPoP keys (Secure Enclave, TPM device keys, `apps/harness/device_keys.py`) stay `ES256`:
the hardware cannot sign anything else. Nothing here touches them.

## Make a key

```bash
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -out new.pem   # private, PKCS#8
openssl pkey -in new.pem -pubout -out new.pub.pem                            # its public half
```

Or `python -c "from canopy_sdk.keys import generate_private_key, private_pem; print(private_pem(generate_private_key()))"`.
A secret holds a PEM on one line with literal `\n` (the settings turn them back into newlines).

## Order

Every verifier must accept `PS256` before any signer uses it, so each step waits for the one before.

1. **Deploy code that verifies PS256 everywhere.** canopy-web with `dimagi-canopy` 0.42.0 or later,
   and every host site on 0.42.0 or later (ace-web, connect-labs, and any other registered host
   site). Nothing changes on the wire yet.
2. **Move the hosts' keys** (each host's own runbook, in its own repository: ace-web's deploy doc,
   connect-labs's canopy agent panel doc): new RSA key as the host's signing key, the old public PEM in
   its retired-keys setting, deploy. canopy reads the host's published JWKS, so nothing in canopy
   changes; a site registered by pasted public keys instead needs the new public PEM added beside
   the old one first, on the host site's settings in canopy.
3. **Move canopy-web's keys**, only once step 1 has reached every host site (an old SDK refuses a
   PS256 client assertion). In Secrets Manager (`aws secretsmanager put-secret-value`; the
   containers are in `deploy/aws/canopy-web.cfn.yaml`):
   - `canopy-web/oauth-client-retired-public-keys` (`CANOPY_OAUTH_CLIENT_RETIRED_PUBLIC_KEYS`) =
     the current client key's public PEM;
   - `canopy-web/oauth-client-key` (`CANOPY_OAUTH_CLIENT_KEY`) = a new RSA-4096 private PEM;
   - `canopy-web/oauth-dpop-key` (`CANOPY_OAUTH_DPOP_KEY`) = another new RSA-4096 private PEM
     (never the client key). Access tokens a host bound to the old DPoP key stop verifying; they
     live at most 30 minutes, so switch at a quiet time;
   - `canopy-web/host-retired-public-keys` (`CANOPY_HOST_RETIRED_PUBLIC_KEYS`) = the current host
     signing key's public PEM, then `canopy-web/host-signing-key` (`CANOPY_HOST_SIGNING_KEY`) = a
     new RSA-4096 private PEM.

   A secret still `PLACEHOLDER` means that key was never configured; leave it.

   Deploy. Check `{base}/oauth/jwks.json` and `{base}/oauth/host/jwks.json` list an `RSA` key with
   `alg: PS256` first and the old key after it, and run "Test connection" on one host site.
4. **After the window** (at least an hour, the longest a host caches canopy's JWKS; a day is
   comfortable): set both retired-key secrets back to `PLACEHOLDER`, and each host empties its
   retired-keys setting. Then turn the legacy algorithms off: `CANOPY_ACCEPTED_JWS_ALGORITHMS` =
   `PS256,RS256` in the task definition's environment (`deploy/aws/canopy-web.cfn.yaml`; `RS256` only while a site still signs
   visitor assertions with an RSA PKCS#1 key; `PS256` alone once none does), and
   `CANOPY_HOST["ACCEPTED_ALGORITHMS"]` = `PS256` on each host. A wrong value fails closed (every
   site request is refused), so check one arrival after the change.

## Undo

Before step 4, put the old private PEM back in the key setting and deploy: the old public key is
still published and still verifies. After step 4, unset `CANOPY_ACCEPTED_JWS_ALGORITHMS` first.
