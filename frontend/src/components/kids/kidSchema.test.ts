import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { kidSchema, type KidFormValues } from './kidSchema';

const DOB_ERROR = 'DOB must be a valid date in the past 100 years';

function valid(overrides: Partial<KidFormValues> = {}): KidFormValues {
  return {
    name: 'Sam',
    dob: '2019-05-01',
    interests: ['soccer'],
    school_weekdays: ['mon', 'tue'],
    school_time_start: '08:00',
    school_time_end: '15:00',
    school_year_ranges: [{ start: '2026-09-01', end: '2027-06-15' }],
    school_holidays: [],
    max_distance_mi: 10,
    max_drive_minutes: null,
    alert_score_threshold: 0.6,
    alert_on: { new_match: true },
    notes: null,
    active: true,
    ...overrides,
  };
}

function messages(values: unknown): string[] {
  const r = kidSchema.safeParse(values);
  return r.success ? [] : r.error.issues.map((i) => i.message);
}

function pathsOf(values: unknown): string[] {
  const r = kidSchema.safeParse(values);
  return r.success ? [] : r.error.issues.map((i) => i.path.join('.'));
}

describe('kidSchema', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    // Local-time constructor: "now" is midday on 2026-12-21 in whatever TZ runs the suite.
    vi.setSystemTime(new Date(2026, 11, 21, 12, 0, 0));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('accepts a complete, valid kid', () => {
    expect(kidSchema.safeParse(valid()).success).toBe(true);
  });

  describe('name', () => {
    it('rejects a blank name after trimming', () => {
      expect(messages(valid({ name: '   ' }))).toEqual(['Name is required']);
    });

    it('trims the parsed name', () => {
      const r = kidSchema.parse(valid({ name: '  Sam  ' }));
      expect(r.name).toBe('Sam');
    });

    it('rejects a name over 80 characters', () => {
      expect(pathsOf(valid({ name: 'x'.repeat(81) }))).toEqual(['name']);
      expect(kidSchema.safeParse(valid({ name: 'x'.repeat(80) })).success).toBe(true);
    });
  });

  describe('dob', () => {
    it.each([
      ['today', '2026-12-21', true],
      ['yesterday', '2026-12-20', true],
      ['tomorrow', '2026-12-22', false],
      ['exactly 100 years ago', '1926-12-21', true],
      ['100 years and a day ago', '1926-12-20', false],
      ['empty', '', false],
      ['not a date', 'soon', false],
      ['an impossible calendar date', '2019-02-31', false],
    ])('%s (%s) → valid=%s', (_label, dob, ok) => {
      expect(messages(valid({ dob }))).toEqual(ok ? [] : [DOB_ERROR]);
    });

    // The bounds are calendar dates in the user's own zone, so they must not
    // shift with the time of day: these instants sit on either side of UTC
    // midnight in every zone between UTC-12 and UTC+14.
    it.each([
      ['just after local midnight', new Date(2026, 11, 21, 0, 30)],
      ['just before local midnight', new Date(2026, 11, 21, 23, 30)],
    ])('keeps the bounds on the local date %s', (_label, now) => {
      vi.setSystemTime(now);
      expect(messages(valid({ dob: '2026-12-21' }))).toEqual([]);
      expect(messages(valid({ dob: '2026-12-22' }))).toEqual([DOB_ERROR]);
      expect(messages(valid({ dob: '1926-12-21' }))).toEqual([]);
      expect(messages(valid({ dob: '1926-12-20' }))).toEqual([DOB_ERROR]);
    });

    it('moves the 100-year bound with the clock', () => {
      expect(messages(valid({ dob: '1927-01-15' }))).toEqual([]);
      vi.setSystemTime(new Date(2027, 0, 20, 12, 0));
      expect(messages(valid({ dob: '1927-01-15' }))).toEqual([DOB_ERROR]);
    });
  });

  describe('school day times', () => {
    it('rejects a start that is not before the end, on school_time_end', () => {
      const r = kidSchema.safeParse(
        valid({ school_time_start: '15:00', school_time_end: '08:00' }),
      );
      expect(r.success).toBe(false);
      expect(r.error?.issues).toEqual([
        expect.objectContaining({
          message: 'School day start must be before end',
          path: ['school_time_end'],
        }),
      ]);
    });

    it('rejects equal start and end', () => {
      expect(pathsOf(valid({ school_time_start: '08:00', school_time_end: '08:00' }))).toEqual([
        'school_time_end',
      ]);
    });

    it.each([
      ['start only', '08:00', null],
      ['end only', null, '15:00'],
      ['neither', null, null],
    ])('skips the ordering check with %s', (_label, start, end) => {
      expect(
        kidSchema.safeParse(valid({ school_time_start: start, school_time_end: end })).success,
      ).toBe(true);
    });
  });

  describe('numeric limits', () => {
    it.each([
      ['max_distance_mi', 0.5, false],
      ['max_distance_mi', 50, true],
      ['max_distance_mi', 51, false],
      ['max_drive_minutes', 0, false],
      ['max_drive_minutes', 180, true],
      ['max_drive_minutes', 181, false],
      ['max_drive_minutes', 12.5, false],
      ['alert_score_threshold', -0.1, false],
      ['alert_score_threshold', 1, true],
      ['alert_score_threshold', 1.1, false],
    ] as const)('%s = %s → valid=%s', (field, value, ok) => {
      expect(kidSchema.safeParse(valid({ [field]: value })).success).toBe(ok);
    });
  });

  it('rejects a weekday outside mon..sun', () => {
    expect(pathsOf({ ...valid(), school_weekdays: ['mon', 'funday'] })).toEqual([
      'school_weekdays.1',
    ]);
  });

  it('caps interests at 20 and rejects blank ones', () => {
    expect(pathsOf(valid({ interests: Array.from({ length: 21 }, (_, i) => `i${i}`) }))).toEqual([
      'interests',
    ]);
    expect(pathsOf(valid({ interests: ['soccer', '  '] }))).toEqual(['interests.1']);
  });

  it('caps notes at 2000 characters', () => {
    expect(pathsOf(valid({ notes: 'x'.repeat(2001) }))).toEqual(['notes']);
  });
});
