/** A-10a: what the reception "issue token" dialog shows when issuing fails. */
export type IssueError =
  | { kind: 'session_full'; message: string }   // A-09: walk-in refused; an override reason lets it through
  | { kind: 'error'; message: string }

const GENERIC = 'Could not issue the token. Please try again.'

export function issueErrorFrom(error: unknown): IssueError {
  const response = (error as { response?: { status?: number; data?: { detail?: unknown } } })?.response
  const detail = response?.data?.detail
  if (response?.status === 409 && detail && typeof detail === 'object' && !Array.isArray(detail)) {
    const { code, message } = detail as { code?: unknown; message?: unknown }
    if (code === 'walkin_session_full') {
      return { kind: 'session_full', message: typeof message === 'string' && message ? message : 'The doctor’s session is full.' }
    }
  }
  if (typeof detail === 'string' && detail) return { kind: 'error', message: detail }
  return { kind: 'error', message: GENERIC }
}
