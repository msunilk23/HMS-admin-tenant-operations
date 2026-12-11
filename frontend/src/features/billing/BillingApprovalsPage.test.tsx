import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import BillingApprovalsPage from './BillingApprovalsPage'
import { billingService } from '@/services/clinicalService'

vi.mock('@/services/clinicalService', () => ({
  billingService: { listApprovals: vi.fn(), decideApproval: vi.fn() },
}))

const service = vi.mocked(billingService)
const pending = {
  id: 'req-1', invoice_id: 'inv-1', kind: 'DISCOUNT' as const, status: 'PENDING' as const, amount: '200.00',
  percent: '20.00', reason: 'hardship', requested_role: 'receptionist', requested_at: '2026-12-11T05:00:00Z',
}
const renderPage = () => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <BillingApprovalsPage />
  </QueryClientProvider>)

beforeEach(() => {
  vi.clearAllMocks()
  service.listApprovals.mockResolvedValue([pending])
})
afterEach(cleanup)

describe('BillingApprovalsPage (A-15)', () => {
  it('lists pending requests and approves one with a note', async () => {
    service.decideApproval.mockResolvedValue({ ...pending, status: 'APPROVED' })
    renderPage()
    expect(await screen.findByText(/Discount ₹200.00/)).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Decision note'), { target: { value: 'ok' } })
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
    await waitFor(() => expect(service.decideApproval).toHaveBeenCalledWith('req-1', true, 'ok'))
  })

  it('shows the reason the server refused a decision', async () => {
    service.decideApproval.mockRejectedValue({ response: { data: { detail: 'You cannot decide your own request' } } })
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Reject' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('You cannot decide your own request')
  })
})
