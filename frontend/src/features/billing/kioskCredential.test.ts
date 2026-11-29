import { describe, expect, it } from 'vitest'

import {
  clearCredential,
  credentialFromHash,
  isKioskCredential,
  loadCredential,
  posSocketUrl,
  saveCredential,
} from './kioskCredential'

const CRED = 'hmsk_0123456789abcdef0123456789abcdef_s3cr3t-Value_abcdefghijklmnop'

function memoryStorage(): Storage {
  const data = new Map<string, string>()
  return {
    get length() { return data.size },
    clear: () => data.clear(),
    getItem: (k: string) => (data.has(k) ? data.get(k)! : null),
    key: (i: number) => Array.from(data.keys())[i] ?? null,
    removeItem: (k: string) => { data.delete(k) },
    setItem: (k: string, v: string) => { data.set(k, v) },
  }
}

describe('kiosk credential', () => {
  it('never treats the old shared "kiosk" token as a credential', () => {
    expect(isKioskCredential('kiosk')).toBe(false)
    expect(isKioskCredential('hmsk_')).toBe(false)
    expect(isKioskCredential(CRED)).toBe(true)
  })

  it('reads the credential from the pairing link fragment', () => {
    expect(credentialFromHash(`#key=${CRED}`)).toBe(CRED)
    expect(credentialFromHash(`#key=${encodeURIComponent(CRED)}`)).toBe(CRED)
    expect(credentialFromHash('#key=kiosk')).toBeNull()
    expect(credentialFromHash('')).toBeNull()
  })

  it('stores credentials per tenant', () => {
    const storage = memoryStorage()
    saveCredential('alpha', CRED, storage)
    expect(loadCredential('alpha', storage)).toBe(CRED)
    expect(loadCredential('beta', storage)).toBeNull()
    clearCredential('alpha', storage)
    expect(loadCredential('alpha', storage)).toBeNull()
  })

  it('ignores a stored value that is not a kiosk credential', () => {
    const storage = memoryStorage()
    saveCredential('alpha', 'kiosk', storage)
    expect(loadCredential('alpha', storage)).toBeNull()
  })

  it('builds the pos:payment socket URL with the encoded credential', () => {
    expect(posSocketUrl('https:', 'hms.example', 'alpha', CRED)).toBe(
      `wss://hms.example/ws/alpha/pos:payment?token=${encodeURIComponent(CRED)}`,
    )
    expect(posSocketUrl('http:', 'localhost:5183', 'alpha', CRED).startsWith('ws://localhost:5183/')).toBe(true)
  })
})
