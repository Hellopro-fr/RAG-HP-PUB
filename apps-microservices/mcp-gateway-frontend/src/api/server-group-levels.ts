import { api } from './client'
import type { AccessLevel } from '@/types/server-access-level'

const BASE = '/api/v1'

export interface GroupInfo {
  id: string
  name: string
  member_count: number
}

// rank 1 is the highest; several groups may share a rank.
export interface GroupLevel {
  group_id: string
  rank: number
  level: AccessLevel
}

export const serverGroupLevelsApi = {
  list: (serverID: string) =>
    api.get<{ groups: GroupInfo[]; levels: GroupLevel[] }>(`${BASE}/server-group-levels`, { server_id: serverID }),

  // Replaces the whole list; [] removes it.
  set: (serverID: string, levels: GroupLevel[]) =>
    api.put<void>(`${BASE}/server-group-levels`, { server_id: serverID, levels }),
}
