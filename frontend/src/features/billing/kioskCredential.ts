/**
 * Kiosk device credential handling for the POS screen (A-01).
 *
 * A hospital_admin creates a kiosk device and gets a one-time pairing link:
 *   /pos/<tenantSchema>#key=<credential>
 * The credential travels in the URL fragment, which browsers never send to the
 * server, so it stays out of server and proxy logs. On first load the POS screen
 * stores it in this browser's localStorage and removes it from the address bar.
 */

const STORAGE_PREFIX = 'hms.kiosk.credential.'
const CREDENTIAL_PREFIX = 'hmsk_'

export function isKioskCredential(value: string | null | undefined): value is string {
  return typeof value === 'string' && value.startsWith(CREDENTIAL_PREFIX) && value.length > CREDENTIAL_PREFIX.length
}

/** Extract `key=<credential>` from a location hash such as `#key=hmsk_...`. */
export function credentialFromHash(hash: string): string | null {
  const params = new URLSearchParams(hash.startsWith('#') ? hash.slice(1) : hash)
  const key = params.get('key')?.trim() ?? null
  return isKioskCredential(key) ? key : null
}

function storageKey(tenantSchema: string): string {
  return `${STORAGE_PREFIX}${tenantSchema}`
}

export function loadCredential(tenantSchema: string, storage: Storage = window.localStorage): string | null {
  const value = storage.getItem(storageKey(tenantSchema))
  return isKioskCredential(value) ? value : null
}

export function saveCredential(tenantSchema: string, credential: string, storage: Storage = window.localStorage): void {
  storage.setItem(storageKey(tenantSchema), credential)
}

export function clearCredential(tenantSchema: string, storage: Storage = window.localStorage): void {
  storage.removeItem(storageKey(tenantSchema))
}

export function posSocketUrl(protocol: string, host: string, tenantSchema: string, credential: string): string {
  const scheme = protocol === 'https:' ? 'wss' : 'ws'
  return `${scheme}://${host}/ws/${encodeURIComponent(tenantSchema)}/pos:payment?token=${encodeURIComponent(credential)}`
}
