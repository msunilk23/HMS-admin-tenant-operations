import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { patientClinicalService } from '@/services/patientClinicalService'

/** A-17: whether the prescription copy sent to patients (WhatsApp link) shows the diagnosis. */
export default function ClinicalDocumentSettingsCard() {
  const qc = useQueryClient()
  const { data } = useQuery({ queryKey: ['clinical-document-settings'], queryFn: patientClinicalService.getDocumentSettings })
  const save = useMutation({
    mutationFn: (show: boolean) => patientClinicalService.putDocumentSettings(show),
    onSuccess: (next) => qc.setQueryData(['clinical-document-settings'], next),
  })
  if (!data) return null
  return (
    <section className="rounded-xl border border-gray-200 bg-white p-5 space-y-2">
      <h2 className="font-semibold text-gray-900">Patient documents</h2>
      <label className="flex items-center gap-3 text-sm text-gray-700">
        <input type="checkbox" checked={data.show_diagnosis_on_patient_copy} disabled={save.isPending}
          onChange={e => save.mutate(e.target.checked)} className="h-4 w-4" />
        Show the diagnosis on the prescription sent to the patient
      </label>
      <p className="text-xs text-gray-500">The hospital's own copy always shows it.</p>
      {save.isError && <p role="alert" className="text-xs text-red-700">Could not save the setting</p>}
    </section>
  )
}
