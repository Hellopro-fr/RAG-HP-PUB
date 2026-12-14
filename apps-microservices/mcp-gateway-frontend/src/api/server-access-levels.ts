import { api } from './client'
import { ApiError } from '@/types/api'
import type { ServerAccessLevel, SetServerAccessLevelRequest } from '@/types/server-access-level'

const BASE = '/api/v1'

export const serverAccessLevelsApi = {
  async list(serverID: string): Promise<ServerAccessLevel[]> {
    const res = await api.get<{ levels: ServerAccessLevel[] }>(`${BASE}/server-access-levels`, {
      server_id: serverID,
    })
    return res.levels
  },

  set(data: SetServerAccessLevelRequest): Promise<ServerAccessLevel> {
    return api.put<ServerAccessLevel>(`${BASE}/server-access-levels`, data)
  },

  remove(serverID: string, email: string): Promise<void> {
    const sid = encodeURIComponent(serverID)
    const e = encodeURIComponent(email)
    return api.del<void>(`${BASE}/server-access-levels/${sid}/${e}`)
  },
}

// Backend errors are {"error": "..."}; show that text (400/403), else the ApiError message.
export function accessLevelErrorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    const text = (err.body as { error?: unknown } | undefined)?.error
    return typeof text === 'string' && text ? text : err.message
  }
  return err instanceof Error ? err.message : 'Erreur inattendue'
}
