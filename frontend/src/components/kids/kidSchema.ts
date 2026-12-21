import { z } from 'zod';

const ISO_DATE = /^(\d{4})-(\d{2})-(\d{2})$/;

/** The local calendar date of `d` as YYYY-MM-DD. */
function localIsoDate(d: Date): string {
  const pad = (n: number, w = 2) => String(n).padStart(w, '0');
  return `${pad(d.getFullYear(), 4)}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

/**
 * A real YYYY-MM-DD date between 100 years ago and today, inclusive, both
 * bounds being calendar dates in the user's own zone. Comparing a UTC-midnight
 * instant with local bounds shifted the window by the UTC offset, so the
 * result depended on the zone and the time of day.
 */
function isDobInRange(s: string): boolean {
  const m = ISO_DATE.exec(s);
  if (!m) return false;
  const [y, mo, d] = [Number(m[1]), Number(m[2]) - 1, Number(m[3])];
  const parsed = new Date(Date.UTC(y, mo, d));
  // Date rolls an out-of-range day forward (Feb 31 → Mar 3); reject it instead.
  if (parsed.getUTCFullYear() !== y || parsed.getUTCMonth() !== mo || parsed.getUTCDate() !== d) {
    return false;
  }
  const now = new Date();
  const minBound = new Date(now.getFullYear() - 100, now.getMonth(), now.getDate());
  // Fixed-width ISO dates sort in calendar order as strings.
  return s >= localIsoDate(minBound) && s <= localIsoDate(now);
}

export const kidSchema = z
  .object({
    name: z.string().trim().min(1, 'Name is required').max(80),
    dob: z.string().refine(isDobInRange, 'DOB must be a valid date in the past 100 years'),
    interests: z.array(z.string().trim().min(1)).max(20),
    school_weekdays: z.array(z.enum(['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'])),
    school_time_start: z.string().nullable(),
    school_time_end: z.string().nullable(),
    school_year_ranges: z.array(z.object({ start: z.string(), end: z.string() })),
    school_holidays: z.array(z.string()),
    max_distance_mi: z.number().min(1).max(50).nullable(),
    max_drive_minutes: z.number().int().min(1).max(180).nullable(),
    alert_score_threshold: z.number().min(0).max(1),
    alert_on: z.record(z.string(), z.boolean()),
    notes: z.string().max(2000).nullable(),
    active: z.boolean(),
  })
  .refine(
    (data) => {
      if (data.school_time_start && data.school_time_end) {
        return data.school_time_start < data.school_time_end;
      }
      return true;
    },
    { message: 'School day start must be before end', path: ['school_time_end'] },
  );

export type KidFormValues = z.infer<typeof kidSchema>;
