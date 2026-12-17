import { describe, it, expect } from "vitest";
import { describeCron } from "./cronDescribe";

describe("describeCron", () => {
  it.each([
    ["weekly", "0 9 * * 5", "America/New_York", "Fridays at 09:00 · New York"],
    ["monthly", "0 9 1 * *", "America/New_York", "Day 1 monthly at 09:00 · New York"],
    ["daily", "30 6 * * *", "UTC", "Daily at 06:30 · UTC"],
  ])("renders a %s schedule", (_, cron, tz, label) => {
    expect(describeCron(cron, tz)).toBe(label);
  });

  // Every case below is a cron the SERVER accepts (croniter.is_valid → True), so
  // each one is reachable: it saves, then this label renders it. The fallback is
  // always correct if not always pretty; a confidently wrong cadence is not.
  describe("falls back rather than name a cadence wrongly", () => {
    it.each([
      ["a range in dow", "0 9 * * 1-5"],
      // Only 1 field — must never blow up on the missing hour/min.
      ["a macro (does not throw)", "@daily"],
      ["hourly rather than claiming Daily", "0 * * * *"],
      ["a step in minutes", "*/15 * * * *"],
      ["a step in minutes at a fixed hour", "*/5 9 * * *"],
      ["a 6-field expression rather than silently dropping a field", "0 0 9 * * 5"],
      ["a step in the hour of a weekly shape", "0 */2 * * 5"],
      ["a list in minutes of a monthly shape", "0,30 9 1 * *"],
    ])("falls back on %s", (_, cron) => {
      expect(describeCron(cron, "UTC")).toBe(`${cron} · UTC`);
    });

    it("is total — never throws for any string", () => {
      for (const s of ["", "   ", "*", "not a cron", "0 9 * *", "0 9 * * * * *"]) {
        expect(() => describeCron(s, "UTC")).not.toThrow();
      }
    });
  });
});
