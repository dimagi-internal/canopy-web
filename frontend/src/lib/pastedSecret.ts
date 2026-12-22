// Props for a box someone pastes a key or token into (never a login of theirs). It is
// `type="password"` only so the value is masked, and password managers take a lone masked
// box for a sign-in form: 1Password offers to sign in to canopy over the page. Each
// attribute is one manager's documented opt-out: 1Password, LastPass, Bitwarden, Dashlane.
// `new-password`, because Chrome fills a saved login into a masked box marked `off`.
// A vault passphrase is NOT one of these: a manager should save and fill that.
export const PASTED_SECRET = {
  type: 'password',
  autoComplete: 'new-password',
  'data-1p-ignore': 'true',
  'data-lpignore': 'true',
  'data-bwignore': 'true',
  'data-form-type': 'other',
} as const
