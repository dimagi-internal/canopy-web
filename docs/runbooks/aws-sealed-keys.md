# Sealed AWS role keys: set up, approve, rotate

The rules are `apps/agents/aws_sealed.py`'s module docstring. In short: each labs agent role
(`labs-read`, `labs-readwrite`, `labs-config`) has its own IAM user that may only assume that
role. canopy-web stores that user's access key only sealed in a person's browser, so it carries
the key but cannot use it, and canopy-web's own task role can assume no labs role at all. An
approver's browser opens the key on a passkey touch, asks AWS STS for the agent's session itself
and seals the session to the agent's machines. A standing agent's machines hold their own sealed
copy and ask STS themselves.

## 1. The users and trust (connect-labs)

From connect-labs, with a labs admin login:

```bash
aws cloudformation deploy --stack-name labs-jj-canopy-sealed-keys \
  --template-file infra/canopy-sealed-keys.yml --capabilities CAPABILITY_NAMED_IAM \
  --region us-east-1 --profile labs
# and the three role stacks, whose trust names each role's own user
#   (infra/labs-agent-readwrite.yml, labs-agent-config.yml, labs-observe-readonly.yml; see infra/README.md)
```

## 2. Make each key and seal it (in the browser, no file)

For each role, make an access key and paste it straight into canopy's **Sealed AWS keys** page
(`/aws-keys`, superusers):

```bash
aws iam create-access-key --user-name canopy-sealed-labs-readwrite --profile labs
```

- **Sealed to:** *The people who approve grants* for a fenced role (`labs-readwrite`,
  `labs-config`). Tick the other superusers who should hold it, and check each one's
  fingerprint with them. Only a holder can approve a grant (`aws_sealed.may_mint`), so pick at
  least two. A role with no approvers' key cannot be requested.
- **Sealed to:** *<agent>'s machines* for each agent standing for a role (`labs-read`: Ada and
  Hal). Only machines whose keys someone you trust vouched for are sealed to. A machine that
  joins later needs the key sealed again from this page.

Do not keep the secret anywhere else: the terminal output is the only other copy. Clear it.

An agent may do this step for you under your act-as-you WRITE permission (`canopy act-as request`,
one passkey touch): it creates the key with an admin session, seals it on its box to the same
public keys and registers it as you (`api_aws_sealed.put_aws_sealed_key` accepts that permission in
place of your browser's step-up). The secret then briefly exists in that box's memory, never
printed and never sent unsealed.

## 3. Asking and approving

- An agent asks with `canopy aws request --role <r> --reason "..."`; `canopy aws credentials`
  (the AWS CLI's `credential_process`) opens what canopy-web hands its machine
  (`POST /api/agents/{slug}/aws-credentials/sealed`) with the box's key.
- Approving: the approval page makes the keys in your browser, with ONE passkey touch that both
  approves and opens your vault key; the approval carries the sealed keys, so a grant is never
  approved without them. A vault key with no passkey seal asks for its passphrase first, then the
  touch. Each set of keys lasts an hour at most (the roles' MaxSessionDuration), so keys taken off
  a runner stop working soon; a longer grant gets new keys from the same page with **Make new keys
  for this grant**.
- CloudTrail: every agent session's `AssumeRole` is made by `user/canopy-sealed/…`, with
  SourceIdentity `canopy-agent-<slug>` and the session tags `agent`, `caller`, `delivery`.

## Rotating or revoking a key

Make a new access key, seal it on `/aws-keys` (replaces the stored one), then deactivate the old
key in IAM. Removing a holder is the same: re-seal without them, then rotate, because they could
have kept a copy. Sessions already handed out last until their own expiry (an hour at most).
AWS's "revoke active sessions" on a role ends them early.

## Honest limits

- The browser is trusted while it approves. A canopy-web that is compromised and serves altered
  page code to an approver while they approve could take that one key. A compromise that does not
  change the page, or that happens when nobody is approving, gets ciphertext only.
- A machine that holds a standing key holds it for good (until rotation), like any long-lived key
  on a box. Keep standing roles read-only.
