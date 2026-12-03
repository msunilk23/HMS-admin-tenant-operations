import { cleanup, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { PharmacyQueueItem } from '@/types/common'
import PharmacyDispenseModal from './PharmacyDispenseModal'

vi.mock('@/services/pharmacyService', () => ({ pharmacyService: {} }))

const renderModal = (medicines: PharmacyQueueItem['medicines']) => render(
  <QueryClientProvider client={new QueryClient()}>
    <PharmacyDispenseModal
      item={{ id: 'pq-1', prescription_id: 'rx-1', status: 'pending', updated_at: new Date().toISOString(), medicines }}
      onClose={vi.fn()} onDone={vi.fn()} />
  </QueryClientProvider>,
)

afterEach(cleanup)

describe('PharmacyDispenseModal', () => {
  it('lists prescribed medicines by the name stored under "medicine"', () => {
    renderModal([{ medicine: 'Glucodem 500', dose: '1 tab', frequency: 'BD', duration: '30 days', route: 'oral' }])
    expect(screen.getByText('Glucodem 500')).toBeInTheDocument()
  })

  it('still lists legacy entries that use "name"', () => {
    renderModal([{ name: 'Legacy Syrup', dose: '5 ml', frequency: 'TDS', duration: '3 days', route: 'oral' }])
    expect(screen.getByText('Legacy Syrup')).toBeInTheDocument()
  })
})
