import { describe, it, expect } from "vitest";
import { describeCron } from "./cronDescribe";

describe("describeCron", () => {
  it.each([
    ["weekly", "0 9 * * 5", "America/New_York", "Fridays at 09:00 · New York"],
    ["monthly", "0 9 1 * *", "America/New_York", "Day 1 monthly at 09:00 · New York"],
    ["daily", "30 6 * * *", "UTC", "Daily at 06:30 · UTC"],
    ["twice-daily", "0 7,19 * * *", "UTC", "Daily at 07:00 and 19:00 · UTC"],
    ["six-hourly", "0 */6 * * *", "UTC", "Daily at 00:00, 06:00, 12:00 and 18:00 · UTC"],
    ["quarter-hourly", "*/15 * * * *", "UTC", "Every 15 minutes · UTC"],
    ["hourly", "0 * * * *", "UTC", "Every hour · UTC"],
    ["hourly, off the hour", "5 * * * *", "UTC", "Every hour, at 5 minutes past · UTC"],
    ["two-hourly", "0 1-23/2 * * *", "UTC", "Every 2 hours from 01:00 to 23:00 · UTC"],
    ["weekday", "0 15 * * 1-5", "UTC", "Weekdays at 15:00 · UTC"],
    ["weekday, office hours", "*/30 * * * 1-5", "UTC", "Weekdays, every 30 minutes · UTC"],
    ["three-day", "0 8 * * 1,3,5", "America/Denver", "Mondays, Wednesdays and Fridays at 08:00 · Denver"],
    ["weekend", "0 8 * * 6,7", "UTC", "Saturdays and Sundays at 08:00 · UTC"],
    ["twice-monthly", "0 9 1,15 * *", "UTC", "Days 1 and 15 monthly at 09:00 · UTC"],
  ])("renders a %s schedule", (_, cron, tz, label) => {
    expect(describeCron(cron, tz)).toBe(label);
  });

  // Every case below is a cron the SERVER accepts (croniter.is_valid → True), so
  // each one is reachable: it saves, then this label renders it. The fallback is
  // always correct if not always pretty; a confidently wrong cadence is not.
  describe("falls back rather than name a cadence wrongly", () => {
    it.each([
      // Only 1 field — must never blow up on the missing hour/min.
      ["a macro (does not throw)", "@daily"],
      ["a step in minutes that does not divide the hour", "*/25 * * * *"],
      ["a step in hours that does not divide the day", "0 */5 * * *"],
      ["a step in minutes at a fixed hour", "*/5 9 * * *"],
      ["a 6-field expression rather than silently dropping a field", "0 0 9 * * 5"],
      ["a list in minutes of a monthly shape", "0,30 9 1 * *"],
      ["uneven hours, too many to list", "0 1,2,3,9,20 * * *"],
      ["one month", "0 9 1 6 *"],
      ["a day of the month and a day of the week (cron takes either)", "0 9 1 * 1"],
      ["names of days", "0 9 * * MON-FRI"],
      ["a value outside its field", "0 25 * * *"],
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
