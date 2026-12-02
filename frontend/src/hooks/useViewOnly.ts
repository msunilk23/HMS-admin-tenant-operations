import { useAuthStore } from '@/features/auth/authStore'

/**
 * Roles that may open a screen to monitor it but not change anything there. The backend refuses their writes
 * anyway; this only hides the buttons so the screen reads as a monitor.
 */
export const VIEW_ONLY_ROLES = ['operations_manager'] as const

export function isViewOnlyRole(role: string | undefined | null): boolean {
  return (VIEW_ONLY_ROLES as readonly string[]).includes(role ?? '')
}

export function useViewOnly(): boolean {
  return isViewOnlyRole(useAuthStore((state) => state.user?.role))
}
