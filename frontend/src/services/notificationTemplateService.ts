import apiClient from '@/services/apiClient'

/** A-05b: message templates per vendor (hospital admin). */
export type MessagingProvider = 'msg91' | 'twilio'
export type TemplateChannel = 'whatsapp' | 'sms'

export interface NotificationTemplate {
  id: string
  template_key: string
  channel: TemplateChannel
  language: string
  provider: MessagingProvider
  provider_template_ref: string
  dlt_template_id: string | null
  variables: string[]
  buttons: string[]
  has_document: boolean
  is_active: boolean
  created_at: string
  updated_at: string
}

export interface TemplateKeyInfo {
  template_key: string
  description: string
  variables: string[]
  channels: TemplateChannel[]
}

export type NotificationTemplateInput = Pick<NotificationTemplate,
  'template_key' | 'channel' | 'language' | 'provider' | 'provider_template_ref' | 'variables' | 'buttons'
  | 'has_document' | 'is_active'> & { dlt_template_id?: string | null }

export const notificationTemplateService = {
  list: () => apiClient.get<NotificationTemplate[]>('/notification-templates').then(r => r.data),
  keys: () => apiClient.get<TemplateKeyInfo[]>('/notification-templates/keys').then(r => r.data),
  create: (data: NotificationTemplateInput) =>
    apiClient.post<NotificationTemplate>('/notification-templates', data).then(r => r.data),
  update: (id: string, data: Partial<Omit<NotificationTemplateInput, 'template_key' | 'channel'>>) =>
    apiClient.patch<NotificationTemplate>(`/notification-templates/${id}`, data).then(r => r.data),
}

/** What the vendor calls the template reference (shown as the field label). */
export function refLabel(provider: MessagingProvider, channel: TemplateChannel): string {
  if (provider === 'twilio') return 'Twilio Content SID (HX…)'
  return channel === 'sms' ? 'MSG91 SMS flow ID' : 'MSG91 WhatsApp template name'
}

/** Client-side check mirroring the API; the API stays authoritative. */
export function templateRefError(provider: MessagingProvider, ref: string): string | null {
  const value = ref.trim()
  if (!value) return 'The template reference is required'
  if (provider === 'twilio' && !/^HX[0-9a-fA-F]{32}$/.test(value)) return 'A Twilio Content SID is HX followed by 32 hex characters'
  return null
}

/** Variables the key needs that the template does not list. */
export function missingVariables(info: TemplateKeyInfo | undefined, variables: string[]): string[] {
  return (info?.variables ?? []).filter(name => !variables.includes(name))
}
