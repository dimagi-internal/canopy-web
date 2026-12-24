/**
 * A wrap or seal taken from a request body the code under test sent, as the type `vault/zk.ts`
 * opens. The API types these as free-form JSON, so the check is what the test does next: open
 * it with a key only the reader holds. Nothing there to read fails here.
 */
export function sent<T>(json: unknown): T {
  if (json === null || json === undefined) throw new Error('nothing was sent here')
  return json as T
}
