import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import DoctorSchedulesPage from './DoctorSchedulesPage'
import { doctorScheduleService } from '@/services/doctorScheduleService'
import { doctorService } from '@/services/clinicalService'

vi.mock('@/services/doctorScheduleService', () => ({
  doctorScheduleService: {
    listDoctorSchedules: vi.fn(), createDoctorSchedule: vi.fn(), updateDoctorSchedule: vi.fn(),
    deactivateDoctorSchedule: vi.fn(), listScheduleExceptions: vi.fn(), createScheduleException: vi.fn(),
    getDoctorAvailability: vi.fn(),
  },
}))
vi.mock('@/services/clinicalService', () => ({ doctorService: { list: vi.fn() } }))

const schedules = vi.mocked(doctorScheduleService)
const session = {
  id: 'schedule-1', doctor_id: 'doctor-1', department_id: null, weekday: 0, start_time: '09:00:00', end_time: '13:00:00',
  slot_duration_minutes: 15, capacity: 1, overflow_capacity: 0, effective_from: null, effective_to: null, room: null,
  appointment_type: 'consultation', is_active: true, notes: null,
}
const renderPage = () => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={['/admin/doctor-schedules?doctor_id=doctor-1']}><DoctorSchedulesPage /></MemoryRouter>
  </QueryClientProvider>,
)

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(doctorService.list).mockResolvedValue([{ id: 'doctor-1', full_name: 'Dr One', specialization: 'GM', department_id: null }] as never)
  schedules.listDoctorSchedules.mockResolvedValue([session])
  schedules.listScheduleExceptions.mockResolvedValue([])
  schedules.getDoctorAvailability.mockResolvedValue([])
  schedules.createDoctorSchedule.mockResolvedValue(session)
  schedules.updateDoctorSchedule.mockResolvedValue({ ...session, overflow_capacity: 3 })
})
afterEach(cleanup)

describe('DoctorSchedulesPage overflow capacity (A-10a)', () => {
  it('shows and saves the overflow capacity of an existing session', async () => {
    renderPage()
    expect(await screen.findByText(/0 overflow/)).toBeInTheDocument()
    const input = screen.getByLabelText('Overflow capacity for Monday 09:00')
    const save = input.closest('span')!.parentElement!.querySelector('button')!
    expect(save).toBeDisabled()                                   // unchanged
    fireEvent.change(input, { target: { value: '3' } })
    expect(save).toBeEnabled()
    fireEvent.click(save)
    await waitFor(() => expect(schedules.updateDoctorSchedule).toHaveBeenCalledWith('schedule-1', { overflow_capacity: 3 }))
    expect(await screen.findByText('Overflow capacity saved')).toBeInTheDocument()
  })

  it('sends overflow capacity when a new session is created', async () => {
    renderPage()
    await screen.findByText(/0 overflow/)
    const overflowInputs = screen.getAllByTitle('Walk-ins this session takes once its slots are full')
    fireEvent.change(overflowInputs[0], { target: { value: '2' } })
    fireEvent.click(screen.getAllByRole('button', { name: 'Save session' })[0])
    await waitFor(() => expect(schedules.createDoctorSchedule).toHaveBeenCalled())
    expect(schedules.createDoctorSchedule.mock.calls[0][0]).toMatchObject({ weekday: 0, overflow_capacity: 2 })
  })
})
