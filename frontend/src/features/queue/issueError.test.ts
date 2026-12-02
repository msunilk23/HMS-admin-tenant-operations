import { describe, expect, it } from 'vitest'
import { issueErrorFrom } from './issueError'

const axiosError = (status: number, detail: unknown) => ({ response: { status, data: { detail } } })

describe('issueErrorFrom', () => {
  it('recognises a full walk-in session', () => {
    expect(issueErrorFrom(axiosError(409, { code: 'walkin_session_full', message: 'Session 09:00–13:00 is full' })))
      .toEqual({ kind: 'session_full', message: 'Session 09:00–13:00 is full' })
  })

  it('shows other API messages as plain errors', () => {
    expect(issueErrorFrom(axiosError(404, 'Doctor not found'))).toEqual({ kind: 'error', message: 'Doctor not found' })
    expect(issueErrorFrom(axiosError(409, 'Could not allocate a unique token number right now; please retry.')).kind).toBe('error')
  })

  it('falls back to a generic message', () => {
    expect(issueErrorFrom(new Error('Network Error')).message).toMatch(/Could not issue the token/)
    expect(issueErrorFrom(axiosError(422, [{ msg: 'bad' }])).kind).toBe('error')
    expect(issueErrorFrom(axiosError(409, { code: 'other' })).kind).toBe('error')
  })
})
