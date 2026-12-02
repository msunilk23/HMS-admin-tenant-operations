import { useEffect, useRef, useState } from 'react'
import { COPY_FAILED_LABEL, copyText } from '@/lib/clipboard'

/** A Copy button that reports what really happened: "Copied!" only on success, a hint otherwise. */
export function CopyButton({
  text,
  label = 'Copy',
  copiedLabel = 'Copied!',
  className,
  ariaLabel,
}: {
  text: string
  label?: string
  copiedLabel?: string
  className?: string
  ariaLabel?: string
}) {
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle')
  const timer = useRef<ReturnType<typeof setTimeout>>()
  useEffect(() => () => clearTimeout(timer.current), [])

  const onClick = async () => {
    const ok = await copyText(text)
    setState(ok ? 'copied' : 'failed')
    clearTimeout(timer.current)
    timer.current = setTimeout(() => setState('idle'), ok ? 2000 : 4000)
  }

  return (
    <button type="button" onClick={() => void onClick()} className={className} aria-label={ariaLabel}>
      {state === 'copied' ? copiedLabel : state === 'failed' ? COPY_FAILED_LABEL : label}
    </button>
  )
}
