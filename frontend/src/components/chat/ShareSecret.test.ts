import { describe, expect, it } from "vitest";
import zkRaw from "../../../../docs/vault/zk-v3/zk_v3_vectors.json?raw";
import type { SecretRecipients } from "@/api/chat";
import { rsaKeyFromPkcs8 } from "@/vault/keysetV3";
import { openSealedValue as openAny } from "@/vault/registry";
import { jkt, openSealedValue, unb64u } from "@/vault/zk";
import { sealForChat, secretName } from "./ShareSecret";

const ECDH = { name: "ECDH", namedCurve: "P-256" } as const;

async function machine() {
  const pair = (await crypto.subtle.generateKey(ECDH, true, ["deriveBits"])) as CryptoKeyPair;
  const jwk = (await crypto.subtle.exportKey("jwk", pair.publicKey)) as JsonWebKey;
  const public_jwk = { x: jwk.x, y: jwk.y };
  return { priv: pair.privateKey, public_jwk, target: await jkt(public_jwk) };
}

function recipients(keys: { public_jwk: { x?: string; y?: string }; target: string }[]): SecretRecipients {
  return {
    binding_id: "session:2d1c0f2e-0000-0000-0000-000000000001",
    kv: 0,
    runner_id: "r1",
    runner_name: "jj-mbp",
    recipients: keys.map((k) => ({ kind: "device", target: k.target, label: "jj-mbp", public_jwk: k.public_jwk })),
    refusal: null,
  };
}

describe("secretName", () => {
  it("shapes a name exactly as the server does, since the seal binds it", () => {
    expect(secretName("gh token")).toBe("GH_TOKEN");
    expect(secretName(" my-token ")).toBe("MY_TOKEN");
    expect(secretName("9lives")).toBe("");
    expect(secretName("")).toBe("");
  });
});

describe("sealForChat", () => {
  it("seals to the chat's machine, which alone opens it", async () => {
    const box = await machine();
    const other = await machine();
    const r = recipients([box]);
    const stored = await sealForChat(r, "GH_TOKEN", "ghp_secret");
    expect(stored.startsWith("zks1:")).toBe(true);
    expect(stored).not.toContain("ghp_secret");
    expect(await openSealedValue(stored, r.binding_id, "GH_TOKEN", "device", box.target, box.priv)).toBe("ghp_secret");
    await expect(openSealedValue(stored, r.binding_id, "GH_TOKEN", "device", box.target, other.priv)).rejects.toThrow();
  });

  it("targets the thumbprint it computes, not the one the server claims", async () => {
    const box = await machine();
    const r = recipients([{ ...box, target: "server-said-so" }]);
    const stored = await sealForChat(r, "GH_TOKEN", "v");
    expect(await openSealedValue(stored, r.binding_id, "GH_TOKEN", "device", box.target, box.priv)).toBe("v");
  });

  it("refuses with the server's sentence when nothing can open it", async () => {
    const r = { ...recipients([]), refusal: "This chat is not running on a machine yet." };
    await expect(sealForChat(r, "GH_TOKEN", "v")).rejects.toThrow("not running on a machine yet");
  });
});

// RSA writers (docs/architecture/vault-crypto.md § Writers): RSA-4096 to a key whose RSA half is
// approved, zks3 when the machine's CLI reads zk-v3. The vectors' RSA key stands in for the
// machine's: no RSA key is generated here.
// eslint-disable-next-line @typescript-eslint/no-explicit-any -- the vectors file, read as JSON
const I = (JSON.parse(zkRaw) as { inputs: Record<string, any> }).inputs;
const BOTH = ["rsa-oaep-4096", "ecdh-es"];

describe("sealForChat, per key", () => {
  async function chat(readsV3: boolean, claimedKid?: string) {
    const rsa = await rsaKeyFromPkcs8(unb64u(I.rsa_device_pkcs8_b64u));
    const withRsa = await machine();
    const plain = await machine();
    const r = recipients([withRsa, plain]);
    r.recipients[0] = { ...r.recipients[0], rsa_public_jwk: rsa.publicJwk as unknown as Record<string, unknown>,
                        rsa_kid: claimedKid ?? rsa.kid, kem_algs: BOTH, reads_v3: readsV3 };
    r.recipients[1] = { ...r.recipients[1], kem_algs: BOTH, reads_v3: readsV3 };
    return { rsa, withRsa, plain, r };
  }

  it("zks3 with two algs: RSA to the approved RSA key (named by its kid), P-256 to the other", async () => {
    const c = await chat(true);
    const stored = await sealForChat(c.r, "GH_TOKEN", "ghp_secret");
    expect(stored.startsWith("zks3:")).toBe(true);
    const entries = (JSON.parse(new TextDecoder().decode(unb64u(stored.slice(5)))) as
      { r: { target: string; alg: string }[] }).r;
    expect(Object.fromEntries(entries.map((e) => [e.target, e.alg])))
      .toEqual({ [c.rsa.kid]: "rsa-oaep-4096", [c.plain.target]: "ecdh-es" });
    expect(await openAny(stored, c.r.binding_id, "GH_TOKEN", "device", c.rsa.kid,
                         { kty: "RSA", privateKey: c.rsa.privateKey, publicJwk: c.rsa.publicJwk })).toBe("ghp_secret");
    expect(await openAny(stored, c.r.binding_id, "GH_TOKEN", "device", c.plain.target,
                         { privateKey: c.plain.priv, publicJwk: c.plain.public_jwk as never })).toBe("ghp_secret");
  });

  it("stays zks1 while the machine's CLI cannot read zk-v3", async () => {
    const c = await chat(false);
    const stored = await sealForChat(c.r, "GH_TOKEN", "v");
    expect(stored.startsWith("zks1:")).toBe(true);
    expect(await openSealedValue(stored, c.r.binding_id, "GH_TOKEN", "device", c.withRsa.target, c.withRsa.priv)).toBe("v");
  });

  it("an RSA key whose kid is not its own thumbprint is not sealed to", async () => {
    const c = await chat(true, "server-said-so");
    const stored = await sealForChat(c.r, "GH_TOKEN", "v");
    expect(stored.startsWith("zks1:")).toBe(true);
  });
});
