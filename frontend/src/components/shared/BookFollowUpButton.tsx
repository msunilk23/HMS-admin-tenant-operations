import { useMutation } from '@tanstack/react-query'
import { patientClinicalService } from '@/services/patientClinicalService'

function detail(err: unknown) {
  const d = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  return typeof d === 'string' ? d : 'Could not book the follow-up.'
}

/** A-17: book the follow-up appointment (same doctor, first free slot on the saved follow-up date). */
export default function BookFollowUpButton({ visitId, disabled }: { visitId: string; disabled?: boolean }) {
  const book = useMutation({ mutationFn: () => patientClinicalService.bookFollowUp(visitId) })
  if (book.isSuccess) {
    return <span className="text-sm text-green-700">Follow-up booked for {new Date(book.data.slot_time).toLocaleString('en-IN')}</span>
  }
  return (
    <span className="inline-flex items-center gap-2">
      <button type="button" disabled={disabled || book.isPending} onClick={() => book.mutate()}
        className="rounded-lg border border-primary px-3 py-2 text-sm font-medium text-primary disabled:opacity-50">
        Book follow-up
      </button>
      {book.isError && <span role="alert" className="text-xs text-red-700">{detail(book.error)}</span>}
    </span>
  )
}
