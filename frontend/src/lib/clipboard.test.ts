import { afterEach, describe, expect, it, vi } from 'vitest'
import { copyText } from './clipboard'

const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
const originalSecure = Object.getOwnPropertyDescriptor(window, 'isSecureContext')

function setEnv({ clipboard, secure }: { clipboard?: { writeText: (t: string) => Promise<void> }; secure: boolean }) {
  Object.defineProperty(navigator, 'clipboard', { value: clipboard, configurable: true })
  Object.defineProperty(window, 'isSecureContext', { value: secure, configurable: true })
}

afterEach(() => {
  if (originalClipboard) Object.defineProperty(navigator, 'clipboard', originalClipboard)
  else delete (navigator as unknown as Record<string, unknown>).clipboard
  if (originalSecure) Object.defineProperty(window, 'isSecureContext', originalSecure)
  vi.restoreAllMocks()
  // jsdom has no execCommand by default; remove any stub a test added
  delete (document as unknown as Record<string, unknown>).execCommand
})

describe('copyText', () => {
  it('uses the Clipboard API on a secure page', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    setEnv({ clipboard: { writeText }, secure: true })
    await expect(copyText('Temp#123')).resolves.toBe(true)
    expect(writeText).toHaveBeenCalledWith('Temp#123')
  })

  it('falls back to execCommand over plain http, where navigator.clipboard is missing', async () => {
    setEnv({ clipboard: undefined, secure: false })
    let copied = ''
    const exec = vi.fn(() => {
      copied = document.querySelector('textarea')?.value ?? ''
      return true
    })
    Object.defineProperty(document, 'execCommand', { value: exec, configurable: true })
    await expect(copyText('Temp#123')).resolves.toBe(true)
    expect(exec).toHaveBeenCalledWith('copy')
    expect(copied).toBe('Temp#123')
    expect(document.querySelector('textarea')).toBeNull()   // helper cleans up
  })

  it('falls back when the Clipboard API rejects', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('denied'))
    setEnv({ clipboard: { writeText }, secure: true })
    Object.defineProperty(document, 'execCommand', { value: vi.fn(() => true), configurable: true })
    await expect(copyText('x')).resolves.toBe(true)
  })

  it('reports failure when no copy method works', async () => {
    setEnv({ clipboard: undefined, secure: false })
    Object.defineProperty(document, 'execCommand', { value: vi.fn(() => false), configurable: true })
    await expect(copyText('x')).resolves.toBe(false)
  })
})
