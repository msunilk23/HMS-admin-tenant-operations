import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ClinicalAlertBanner from './ClinicalAlertBanner'
import { patientClinicalService } from '@/services/patientClinicalService'

vi.mock('@/services/patientClinicalService', () => ({
  patientClinicalService: { banner: vi.fn(), addAllergy: vi.fn() },
}))

const service = vi.mocked(patientClinicalService)
const renderBanner = (canEdit = false) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <ClinicalAlertBanner patientId="p1" canEdit={canEdit} />
  </QueryClientProvider>)

beforeEach(() => vi.clearAllMocks())
afterEach(cleanup)

describe('ClinicalAlertBanner (A-17)', () => {
  it('shows structured allergies with severity and reaction', async () => {
    service.banner.mockResolvedValue({
      patient_id: 'p1', alerts: [], allergies: [{
        id: 'a1', patient_id: 'p1', allergen: 'Penicillin', allergy_type: 'drug', reaction: 'Rash', severity: 'severe',
        source: 'manual', is_active: true, created_at: '2026-12-11T05:00:00Z',
      }],
    })
    renderBanner()
    expect(await screen.findByRole('alert')).toHaveTextContent('Allergies: Penicillin (Rash)severe')
  })

  it('shows no known allergies and lets a nurse add one', async () => {
    service.banner.mockResolvedValue({ patient_id: 'p1', alerts: [], allergies: [], known_no_allergies: true })
    service.addAllergy.mockResolvedValue({} as never)
    renderBanner(true)
    expect(await screen.findByText('No known allergies')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Add allergy' }))
    fireEvent.change(screen.getByLabelText('Allergen'), { target: { value: ' Peanuts ' } })
    fireEvent.change(screen.getByLabelText('Allergy type'), { target: { value: 'food' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(service.addAllergy).toHaveBeenCalledWith({
      patient_id: 'p1', allergen: 'Peanuts', allergy_type: 'food', severity: 'unknown', reaction: undefined }))
  })

  it('renders nothing for a read-only screen without warnings', async () => {
    service.banner.mockResolvedValue({ patient_id: 'p1', alerts: [], allergies: [] })
    const { container } = renderBanner()
    await waitFor(() => expect(service.banner).toHaveBeenCalled())
    expect(container).toBeEmptyDOMElement()
  })
})
