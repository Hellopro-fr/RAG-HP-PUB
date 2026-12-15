import { api } from './client'
import type { ServerProtectedGroup, UserGroup } from '@/types/user-group'

const BASE = '/api/v1'

export const userGroupsApi = {
  list: () => api.get<UserGroup[]>(`${BASE}/user-groups`),
  create: (name: string) => api.post<UserGroup>(`${BASE}/user-groups`, { name }),
  rename: (id: string, name: string) => api.patch<UserGroup>(`${BASE}/user-groups/${encodeURIComponent(id)}`, { name }),
  remove: (id: string) => api.del<void>(`${BASE}/user-groups/${encodeURIComponent(id)}`),
  addMember: (id: string, email: string) =>
    api.put<void>(`${BASE}/user-groups/${encodeURIComponent(id)}/members`, { email }),
  removeMember: (id: string, email: string) =>
    api.del<void>(`${BASE}/user-groups/${encodeURIComponent(id)}/members/${encodeURIComponent(email)}`),

  async getProtected(serverID: string): Promise<string | null> {
    const res = await api.get<ServerProtectedGroup>(`${BASE}/server-protected-groups`, { server_id: serverID })
    return res.group_id
  },
  setProtected: (serverID: string, groupID: string | null) =>
    api.put<void>(`${BASE}/server-protected-groups`, { server_id: serverID, group_id: groupID }),
}
