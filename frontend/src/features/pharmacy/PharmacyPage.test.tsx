import { cleanup, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { pharmacyService } from '@/services/pharmacyService'
import type { PharmacyQueueItem } from '@/types/common'
import PharmacyPage from './PharmacyPage'

vi.mock('@/services/pharmacyService', () => ({ pharmacyService: { list: vi.fn(), updateStatus: vi.fn() } }))
vi.mock('@/hooks/useWebSocket', () => ({ useWebSocket: vi.fn() }))
vi.mock('@/components/shared/ClinicalAlertBanner', () => ({ default: () => null }))
vi.mock('./PharmacyDispenseModal', () => ({ default: () => null }))

const service = vi.mocked(pharmacyService)
const NOW = new Date(2026, 11, 3, 15, 0, 0) // 3 Dec 2026, 15:00 local time

function item(overrides: Partial<PharmacyQueueItem>): PharmacyQueueItem {
  return { id: crypto.randomUUID(), prescription_id: crypto.randomUUID(), status: 'pending', updated_at: NOW.toISOString(),
    patient_name: 'Test Patient', ...overrides }
}

const renderPage = () => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><PharmacyPage /></QueryClientProvider>,
)

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(NOW)
  vi.clearAllMocks()
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

describe('PharmacyPage', () => {
  it('shows the medicine name stored under "medicine" by the prescription API', async () => {
    service.list.mockResolvedValue([item({
      medicines: [{ medicine: 'Glucodem 500', dose: '1 tab', frequency: 'BD', duration: '30 days', route: 'oral' }],
    })])
    renderPage()
    expect(await screen.findByText('Glucodem 500')).toBeInTheDocument()
  })

  it('still shows legacy medicine entries that use "name"', async () => {
    service.list.mockResolvedValue([item({
      medicines: [{ name: 'Legacy Syrup', dose: '5 ml', frequency: 'TDS', duration: '3 days', route: 'oral' }],
    })])
    renderPage()
    expect(await screen.findByText('Legacy Syrup')).toBeInTheDocument()
  })

  it('counts only orders dispensed today, not the whole history', async () => {
    const yesterday = new Date(2026, 11, 2, 11, 0, 0).toISOString()
    const lastWeek = new Date(2026, 10, 26, 11, 0, 0).toISOString()
    service.list.mockResolvedValue([
      item({ status: 'pending' }),
      item({ status: 'dispensed', updated_at: new Date(2026, 11, 3, 9, 30, 0).toISOString() }),
      item({ status: 'dispensed', updated_at: yesterday }),
      item({ status: 'dispensed', updated_at: lastWeek }),
    ])
    renderPage()
    expect(await screen.findByText('1 active · 1 dispensed today')).toBeInTheDocument()
    expect(screen.getByText('1 dispensed orders today')).toBeInTheDocument()
  })
})
