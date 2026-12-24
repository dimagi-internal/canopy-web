/**
 * A stub answer that names only the fields the code under test reads, checked against the
 * real type: a field the API renamed, removed or retyped fails `tsc` here.
 *
 * The type comes from where the stub is used, so it is not written out:
 * `getAgentHold.mockResolvedValue(partial({ held: true }))`. A stub declared on its own names it:
 * `const hold = partial<HoldOut>({ held: true })`.
 *
 * Fields left out are `undefined` at run time. A row `factories.ts` builds (a runner, an agent,
 * a session, a workspace, the caller) comes from its factory instead, whole.
 */
export function partial<T>(fields: NoInfer<DeepPartial<T>>): T {
  return fields as T
}

export type DeepPartial<T> =
  T extends (...args: never[]) => unknown ? T
  : T extends readonly (infer Item)[] ? readonly DeepPartial<Item>[]
  // Free-form JSON (`Record<string, unknown>`): any object.
  : T extends Record<string, unknown> ? (string extends keyof T ? (unknown extends T[string] ? object : { [K in keyof T]?: DeepPartial<T[K]> }) : { [K in keyof T]?: DeepPartial<T[K]> })
  : T extends object ? { [K in keyof T]?: DeepPartial<T[K]> }
  : T
