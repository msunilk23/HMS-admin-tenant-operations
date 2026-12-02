/** Shown on a copy button when copying is not possible, so the user copies by hand. */
export const COPY_FAILED_LABEL = 'Select and press Ctrl+C'

/**
 * Copy text to the clipboard.
 *
 * `navigator.clipboard` only exists on secure pages (https or localhost). When the app is opened over plain
 * http (dev, UAT by IP) it is missing, so fall back to a hidden textarea and `execCommand('copy')`.
 * Returns whether the copy worked, so callers never claim "Copied!" when it did not.
 */
export async function copyText(text: string): Promise<boolean> {
  if (typeof navigator !== 'undefined' && navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      // fall through to the legacy path
    }
  }
  return legacyCopy(text)
}

function legacyCopy(text: string): boolean {
  if (typeof document === 'undefined') return false
  const area = document.createElement('textarea')
  area.value = text
  area.setAttribute('readonly', '')
  area.style.position = 'fixed'
  area.style.top = '0'
  area.style.left = '-9999px'
  area.style.opacity = '0'
  const previous = document.activeElement as HTMLElement | null
  document.body.appendChild(area)
  try {
    area.select()
    area.setSelectionRange(0, text.length)
    return typeof document.execCommand === 'function' && document.execCommand('copy')
  } catch {
    return false
  } finally {
    document.body.removeChild(area)
    previous?.focus?.()
  }
}
