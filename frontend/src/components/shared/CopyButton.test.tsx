import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { CopyButton } from './CopyButton'
import * as clipboard from '@/lib/clipboard'
import { COPY_FAILED_LABEL } from '@/lib/clipboard'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('CopyButton', () => {
  it('shows Copied! only after a successful copy', async () => {
    const spy = vi.spyOn(clipboard, 'copyText').mockResolvedValue(true)
    render(<CopyButton text="Temp#123" ariaLabel="Copy temporary password" />)
    fireEvent.click(screen.getByRole('button', { name: 'Copy temporary password' }))
    expect(await screen.findByText('Copied!')).toBeInTheDocument()
    expect(spy).toHaveBeenCalledWith('Temp#123')
  })

  it('tells the user to copy by hand when copying fails', async () => {
    vi.spyOn(clipboard, 'copyText').mockResolvedValue(false)
    render(<CopyButton text="Temp#123" label="Copy URL" />)
    fireEvent.click(screen.getByRole('button', { name: 'Copy URL' }))
    expect(await screen.findByText(COPY_FAILED_LABEL)).toBeInTheDocument()
    expect(screen.queryByText('Copied!')).toBeNull()
  })
})
