import apiClient from '@/services/apiClient'
import type { Appointment } from '@/types/common'

/** A-12: doctor disruptions (delay, blocked period, leave). */
export type DisruptionType = 'delay' | 'block' | 'leave'

export interface Disruption {
  id: string
  doctor_id: string
  doctor_name: string | null
  facility_id: string
  disruption_type: DisruptionType
  start_at: string
  end_at: string
  delay_minutes: number | null
  reason_internal: string | null
  cancelled_at: string | null
  created_at: string
  affected_count: number
}

export interface DisruptionInput {
  doctor_id: string
  disruption_type: DisruptionType
  start_at: string
  end_at: string
  delay_minutes?: number | null
  reason_internal?: string | null
}

export interface AffectedAppointment {
  appointment_id: string
  patient_id: string
  patient_name: string
  uhid: string
  slot_time: string
  expected_time: string | null
  status: string
  checked_in: boolean
  notified: boolean
  reply: string | null
}

export interface Alternative { doctor_id: string; doctor_name: string; slot_time: string }

export const disruptionService = {
  list: (params?: { doctor_id?: string; active_only?: boolean }) =>
    apiClient.get<Disruption[]>('/schedule-disruptions', { params }).then(r => r.data),
  preview: (data: DisruptionInput) =>
    apiClient.post<{ checked_in: AffectedAppointment[]; not_arrived: AffectedAppointment[] }>('/schedule-disruptions/preview', data).then(r => r.data),
  create: (data: DisruptionInput) => apiClient.post<Disruption>('/schedule-disruptions', data).then(r => r.data),
  appointments: (id: string) =>
    apiClient.get<AffectedAppointment[]>(`/schedule-disruptions/${id}/appointments`).then(r => r.data),
  undo: (id: string) => apiClient.post<Disruption>(`/schedule-disruptions/${id}/undo`).then(r => r.data),
  bulk: (id: string, action: 'reschedule' | 'cancel', appointment_ids: string[]) =>
    apiClient.post<{ done: string[]; failed: { appointment_id: string; reason: string }[] }>(
      `/schedule-disruptions/${id}/bulk`, { action, appointment_ids }).then(r => r.data),
  alternatives: (appointmentId: string) =>
    apiClient.get<Alternative[]>(`/schedule-disruptions/appointments/${appointmentId}/alternatives`).then(r => r.data),
  move: (appointmentId: string, doctor_id: string, slot_time: string) =>
    apiClient.post<Appointment>(`/schedule-disruptions/appointments/${appointmentId}/move`, { doctor_id, slot_time }).then(r => r.data),
}

const REPLY_LABELS: Record<string, string> = {
  reschedule: 'Rescheduled', reschedule_no_slot: 'Wants reschedule — no free slot', other_doctor: 'Wants another doctor',
  moved: 'Moved to another doctor', cancel: 'Cancelled',
}

/** What the front desk should see for an affected appointment. */
export function affectedState(a: AffectedAppointment): { label: string; needsStaff: boolean } {
  if (a.checked_in) return { label: 'Checked in — tell at the desk', needsStaff: true }
  if (a.reply) return { label: REPLY_LABELS[a.reply] ?? a.reply, needsStaff: a.reply === 'other_doctor' || a.reply === 'reschedule_no_slot' }
  if (a.status === 'cancelled') return { label: 'Cancelled', needsStaff: false }
  return { label: a.notified ? 'Told — no reply yet' : 'Not told', needsStaff: true }
}

/** Waiting appointments staff can still reschedule, cancel or move. */
export const canAct = (a: AffectedAppointment) =>
  (a.status === 'scheduled' || a.status === 'confirmed') && !['reschedule', 'moved', 'cancel'].includes(a.reply ?? '')

/** Local date + HH:MM → ISO (the browser's timezone is the hospital's). */
export const localIso = (date: string, time: string) => new Date(`${date}T${time}`).toISOString()
