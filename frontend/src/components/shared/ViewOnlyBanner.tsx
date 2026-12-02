import { Eye } from 'lucide-react'
import { useViewOnly } from '@/hooks/useViewOnly'

/** Tells a monitoring role (operations manager) that this screen is view only. Renders nothing for others. */
export function ViewOnlyBanner() {
  if (!useViewOnly()) return null
  return (
    <p role="note" className="flex items-center gap-2 rounded-lg border border-sky-200 bg-sky-50 px-3 py-2 text-sm text-sky-800">
      <Eye className="h-4 w-4 shrink-0" aria-hidden="true" />
      View only: you can monitor this screen but not change it.
    </p>
  )
}
