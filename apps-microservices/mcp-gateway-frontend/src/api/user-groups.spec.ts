import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('./client', () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), del: vi.fn() },
}))

import { api } from './client'
import { userGroupsApi } from './user-groups'

const m = api as unknown as Record<'get' | 'post' | 'put' | 'patch' | 'del', ReturnType<typeof vi.fn>>

describe('userGroupsApi', () => {
  beforeEach(() => Object.values(m).forEach(f => f.mockReset()))

  it('list GETs the groups', async () => {
    m.get.mockResolvedValue([{ id: 'g1', name: 'Boss', members: [] }])
    await expect(userGroupsApi.list()).resolves.toHaveLength(1)
    expect(m.get).toHaveBeenCalledWith('/api/v1/user-groups')
  })

  it('create POSTs {name}', async () => {
    m.post.mockResolvedValue({ id: 'g1' })
    await userGroupsApi.create('Boss')
    expect(m.post).toHaveBeenCalledWith('/api/v1/user-groups', { name: 'Boss' })
  })

  it('rename PATCHes {name} on the id', async () => {
    m.patch.mockResolvedValue({ id: 'g1' })
    await userGroupsApi.rename('g1', 'Admin')
    expect(m.patch).toHaveBeenCalledWith('/api/v1/user-groups/g1', { name: 'Admin' })
  })

  it('remove DELETEs the group', async () => {
    await userGroupsApi.remove('g1')
    expect(m.del).toHaveBeenCalledWith('/api/v1/user-groups/g1')
  })

  it('addMember PUTs {email}', async () => {
    await userGroupsApi.addMember('g1', 'a@x.fr')
    expect(m.put).toHaveBeenCalledWith('/api/v1/user-groups/g1/members', { email: 'a@x.fr' })
  })

  it('removeMember URL-encodes the email in the path', async () => {
    await userGroupsApi.removeMember('g1', 'a+b@x.fr')
    expect(m.del).toHaveBeenCalledWith('/api/v1/user-groups/g1/members/a%2Bb%40x.fr')
  })

  it('getProtected returns group_id, null when none', async () => {
    m.get.mockResolvedValue({ server_id: 's1', group_id: null })
    await expect(userGroupsApi.getProtected('s1')).resolves.toBeNull()
    expect(m.get).toHaveBeenCalledWith('/api/v1/server-protected-groups', { server_id: 's1' })
    m.get.mockResolvedValue({ server_id: 's1', group_id: 'g1' })
    await expect(userGroupsApi.getProtected('s1')).resolves.toBe('g1')
  })

  it('setProtected PUTs the group id or null', async () => {
    await userGroupsApi.setProtected('s1', 'g1')
    expect(m.put).toHaveBeenCalledWith('/api/v1/server-protected-groups', { server_id: 's1', group_id: 'g1' })
    await userGroupsApi.setProtected('s1', null)
    expect(m.put).toHaveBeenLastCalledWith('/api/v1/server-protected-groups', { server_id: 's1', group_id: null })
  })
})
