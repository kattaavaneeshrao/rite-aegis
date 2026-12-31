import { describe, expect, it } from "vitest";
import { hostToAllow } from "./network";

describe("hostToAllow", () => {
  it("reads the host from the backend's plain-http blocker", () => {
    // As app/integrations/addresses.py words it, under the box's name and field.
    const blocker =
      "Loki: Base URL: http://132.145.153.37:3100: only https, unless an Admin allows plain http to 132.145.153.37 (Governance, Plain-http hosts)";
    expect(hostToAllow(blocker)).toBe("132.145.153.37");
  });

  it("is null for any other blocker", () => {
    expect(hostToAllow("Loki: test the connection")).toBeNull();
  });
});
