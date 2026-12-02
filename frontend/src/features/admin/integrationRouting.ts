import type { CommunicationRoutes, IntegrationConnection, SupportedProvider } from '@/services/integrationService'

export type Channel = keyof CommunicationRoutes

export interface RouteOption {
  value: string
  label: string
  disabled: boolean
}

export const routeValue = (provider: string, environment: string) => `${provider}|${environment}`

/**
 * Options for one channel's routing dropdown.
 *
 * Every supported provider for the channel is listed (from the backend catalogue), so the admin can see what the
 * hospital can use even before anything is set up. Only an enabled connection can be chosen; the backend enforces
 * the same rule. A disabled connection that is still the current route stays selectable so the current value shows.
 */
export function routeOptions(
  channel: Channel,
  providers: SupportedProvider[],
  connections: IntegrationConnection[],
  current: CommunicationRoutes[Channel] | undefined,
): RouteOption[] {
  const options: RouteOption[] = []
  for (const provider of providers) {
    if (provider.capability !== 'communication' || !provider.supported_channels.includes(channel)) continue
    const mine = connections.filter(c => c.capability === 'communication' && c.provider === provider.provider_code)
    if (mine.length === 0) {
      options.push({ value: `setup:${provider.provider_code}`, label: `${provider.display_name} (not set up, add it below)`, disabled: true })
      continue
    }
    for (const connection of mine) {
      const value = routeValue(connection.provider, connection.environment)
      const name = `${connection.connection_name || provider.display_name} · ${connection.environment}`
      const isCurrent = current?.provider === connection.provider && current.environment === connection.environment
      if (connection.status !== 'DISABLED') options.push({ value, label: name, disabled: false })
      else if (isCurrent) options.push({ value, label: `${name} (disabled)`, disabled: false })
      else options.push({ value, label: `${name} (disabled, enable it below)`, disabled: true })
    }
  }
  return options
}
