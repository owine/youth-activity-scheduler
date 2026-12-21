import { describe, expect, it } from 'vitest';
import { formErrorMessage, touchedFormErrors, uniqueFormErrors } from './formError';

describe('formErrorMessage', () => {
  it.each([
    ['null', null, ''],
    ['undefined', undefined, ''],
    ['a plain string', 'Required', 'Required'],
    ['an empty string', '', ''],
    ['a Zod issue', { message: 'Too short', path: ['name'], code: 'too_small' }, 'Too short'],
    ['an Error', new Error('boom'), 'boom'],
    ['a non-string message', { message: 42 }, '{"message":42}'],
    ['an object without a message', { code: 'x' }, '{"code":"x"}'],
    ['a number', 7, '7'],
  ])('renders %s', (_label, err, expected) => {
    expect(formErrorMessage(err)).toBe(expected);
  });

  it('falls back to String() when JSON.stringify throws', () => {
    const cyclic: Record<string, unknown> = {};
    cyclic.self = cyclic;
    expect(formErrorMessage(cyclic)).toBe('[object Object]');
  });

  it('falls back to String() for a bigint, which JSON cannot encode', () => {
    expect(formErrorMessage(10n)).toBe('10');
  });
});

describe('uniqueFormErrors', () => {
  it('collapses errors that render to the same message, keeping first-seen order', () => {
    const errors = [{ message: 'Required' }, 'Too long', 'Required', { message: 'Too long' }];
    expect(uniqueFormErrors(errors)).toEqual(['Required', 'Too long']);
  });

  it('drops entries that render empty', () => {
    expect(uniqueFormErrors([null, undefined, '', 'Bad'])).toEqual(['Bad']);
  });

  it('returns [] for no errors', () => {
    expect(uniqueFormErrors([])).toEqual([]);
  });
});

describe('touchedFormErrors', () => {
  const errors = [{ message: 'Required' }, { message: 'Required' }];

  it('hides errors on an untouched field', () => {
    expect(touchedFormErrors({ errors, isTouched: false })).toEqual([]);
  });

  it('hides errors when isTouched is absent', () => {
    expect(touchedFormErrors({ errors })).toEqual([]);
  });

  it('shows deduped errors once the field is touched', () => {
    expect(touchedFormErrors({ errors, isTouched: true })).toEqual(['Required']);
  });
});
