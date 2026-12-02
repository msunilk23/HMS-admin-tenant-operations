import { describe, expect, it } from 'vitest'
import { routeOptions } from './integrationRouting'
import type { IntegrationConnection, SupportedProvider } from '@/services/integrationService'

const provider = (code: string, name: string, channels: ('SMS' | 'WHATSAPP')[], capability: SupportedProvider['capability'] = 'communication') =>
  ({ provider_code: code, display_name: name, capability, supported_channels: channels, supported_environments: ['TEST', 'LIVE'], public_fields: [], secret_fields: [], supports_connection_test: false, supports_webhooks: false }) as SupportedProvider
const conn = (provider: string, environment: string, status: string): IntegrationConnection =>
  ({ id: `${provider}-${environment}`, provider, capability: 'communication', environment, status, connection_name: null, public_configuration: {} })

const catalogue = [provider('msg91', 'MSG91', ['SMS', 'WHATSAPP']), provider('twilio', 'Twilio', ['SMS', 'WHATSAPP']), provider('razorpay', 'Razorpay', [], 'payment')]

describe('routeOptions', () => {
  it('lists each supported provider as not set up when there are no connections', () => {
    expect(routeOptions('SMS', catalogue, [], null)).toEqual([
      { value: 'setup:msg91', label: 'MSG91 (not set up, add it below)', disabled: true },
      { value: 'setup:twilio', label: 'Twilio (not set up, add it below)', disabled: true },
    ])
  })

  it('lets enabled connections be chosen and keeps disabled ones visible but unselectable', () => {
    const options = routeOptions('WHATSAPP', catalogue, [conn('msg91', 'TEST', 'TEST'), conn('twilio', 'LIVE', 'DISABLED')], null)
    expect(options).toEqual([
      { value: 'msg91|TEST', label: 'MSG91 · TEST', disabled: false },
      { value: 'twilio|LIVE', label: 'Twilio · LIVE (disabled, enable it below)', disabled: true },
    ])
  })

  it('keeps the current route selectable even if its connection was disabled', () => {
    const options = routeOptions('SMS', catalogue, [conn('twilio', 'LIVE', 'DISABLED')], { provider: 'twilio', environment: 'LIVE' })
    expect(options.find(o => o.value === 'twilio|LIVE')).toEqual({ value: 'twilio|LIVE', label: 'Twilio · LIVE (disabled)', disabled: false })
  })
})
