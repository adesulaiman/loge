import { randomUUID } from "@/lib/uuid";

const UUID_V4 =
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

describe("randomUUID", () => {
  const original = Object.getOwnPropertyDescriptor(crypto, "randomUUID");

  afterEach(() => {
    if (original) Object.defineProperty(crypto, "randomUUID", original);
    else Reflect.deleteProperty(crypto, "randomUUID");
  });

  it("returns distinct version 4 UUIDs without crypto.randomUUID", () => {
    // An insecure context (plain HTTP) has no crypto.randomUUID.
    Object.defineProperty(crypto, "randomUUID", {
      value: undefined,
      configurable: true,
    });

    const first = randomUUID();
    const second = randomUUID();

    expect(first).toMatch(UUID_V4);
    expect(second).toMatch(UUID_V4);
    expect(first).not.toBe(second);
  });
});
