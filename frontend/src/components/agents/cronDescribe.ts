const DAYS = ["Sundays", "Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays"];

/** "a", "a and b", "a, b and c". */
function listed(all: readonly string[]): string {
  return all.length < 2 ? (all[0] ?? "") : `${all.slice(0, -1).join(", ")} and ${all[all.length - 1]}`;
}

/** The values a field of plain numbers, lists, ranges and steps names, in order, or null for `*` and for
 * anything else. A range that runs backwards, or a value outside the field, is null too. */
function values(field: string, min: number, max: number): number[] | null {
  const out = new Set<number>();
  for (const part of field.split(",")) {
    const m = /^(\d{1,2})(?:-(\d{1,2})(?:\/(\d{1,2}))?)?$/.exec(part);
    if (!m) return null;
    const from = Number(m[1]);
    const to = m[2] === undefined ? from : Number(m[2]);
    const step = m[3] === undefined ? 1 : Number(m[3]);
    if (from < min || to > max || to < from || step < 1) return null;
    for (let n = from; n <= to; n += step) out.add(n);
  }
  return [...out].sort((a, b) => a - b);
}

const pad = (n: number) => String(n).padStart(2, "0");

/** More times a day than this is a cadence to name, not a list to read. */
const MOST_TIMES = 4;

/** The time of day in words, "at 07:00 and 19:00" or "every 15 minutes", or null. */
function times(min: string, hour: string): { at: string; cadence: boolean } | null {
  const everyMin = /^\*\/(\d{1,2})$/.exec(min);
  if (hour === "*") {
    if (min === "*") return { at: "every minute", cadence: true };
    const step = everyMin ? Number(everyMin[1]) : 0;
    // Only a step that divides the hour is really "every n": "*/25" fires at :00, :25, :50 and :00.
    if (step > 1 && step < 60 && 60 % step === 0) return { at: `every ${step} minutes`, cadence: true };
    if (min === "0") return { at: "every hour", cadence: true };
    return /^[1-5]?\d$/.test(min) ? { at: `every hour, at ${Number(min)} minutes past`, cadence: true } : null;
  }
  if (!/^[0-5]?\d$/.test(min)) return null;
  const everyHour = /^\*\/(\d{1,2})$/.exec(hour);
  const step = everyHour ? Number(everyHour[1]) : 0;
  if (everyHour && (step < 1 || step > 12 || 24 % step !== 0)) return null;
  const hours = everyHour ? Array.from({ length: 24 / step }, (_, i) => i * step) : values(hour, 0, 23);
  if (!hours) return null;
  const clock = (h: number) => `${pad(h)}:${pad(Number(min))}`;
  if (hours.length <= MOST_TIMES) return { at: `at ${listed(hours.map(clock))}`, cadence: false };
  const gap = hours[1] - hours[0];
  if (!hours.every((h, i) => i === 0 || h - hours[i - 1] === gap)) return null;
  const every = gap === 1 ? "every hour" : `every ${gap} hours`;
  return { at: `${every} from ${clock(hours[0])} to ${clock(hours[hours.length - 1])}`, cadence: true };
}

/** The days in words, "" for every day, or null. */
function days(dom: string, mon: string, dow: string): string | null {
  if (mon !== "*" || (dom !== "*" && dow !== "*")) return null;
  if (dom !== "*") {
    const on = values(dom, 1, 31);
    return on && on.length <= MOST_TIMES ? `Day${on.length > 1 ? "s" : ""} ${listed(on.map(String))} monthly` : null;
  }
  if (dow === "*") return "";
  const on = values(dow, 0, 7);
  if (!on) return null;
  // 7 is Sunday too. A week starts on Monday here.
  const week = [...new Set(on.map((d) => d % 7))].sort((a, b) => ((a + 6) % 7) - ((b + 6) % 7));
  if (week.length === 7) return "";
  if (week.join() === "1,2,3,4,5") return "Weekdays";
  return listed(week.map((d) => DAYS[d]));
}

/** The common cron shapes in words ("Weekdays at 15:00", "Every 15 minutes"); falls back to the raw
 * expression, which is always correct if not always pretty. Naming a cadence wrongly would be worse than
 * not naming it. This is a LABEL, never a schedule computation — "when does this actually fire?" is
 * always answered by the server (see the editor's debounced preview).
 *
 * TOTAL by contract: never throws for ANY string. The server accepts more than the shapes named here
 * (`@daily`, names, 6-field), all of which reach this function via a saved row. Anything not matched
 * exactly falls back. */
export function describeCron(cron: string, tz: string): string {
  const zone = tz.split("/").pop()?.replace(/_/g, " ") ?? tz;

  // Arity first: `@daily` is one field, and a 6-field expression means the
  // fields aren't where we think. Either way, don't guess.
  const fields = cron.trim().split(/\s+/);
  const time = fields.length === 5 ? times(fields[0], fields[1]) : null;
  const on = fields.length === 5 ? days(fields[2], fields[3], fields[4]) : null;
  if (!time || on === null) return `${cron} · ${zone}`;
  if (on) return `${on}${time.cadence ? "," : ""} ${time.at} · ${zone}`;
  return `${time.cadence ? time.at.charAt(0).toUpperCase() + time.at.slice(1) : `Daily ${time.at}`} · ${zone}`;
}
