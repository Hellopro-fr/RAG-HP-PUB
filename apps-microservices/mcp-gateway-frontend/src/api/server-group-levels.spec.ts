import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('./client', () => ({
  api: {
    get: vi.fn(),
    put: vi.fn(),
  },
}))

import { api } from './client'
import { serverGroupLevelsApi } from './server-group-levels'

const mocked = api as unknown as {
  get: ReturnType<typeof vi.fn>
  put: ReturnType<typeof vi.fn>
}

describe('serverGroupLevelsApi', () => {
  beforeEach(() => {
    mocked.get.mockReset()
    mocked.put.mockReset()
  })

  it('list GETs the groups and the levels of one server', async () => {
    const body = {
      groups: [{ id: 'g1', name: 'CEO', member_count: 2 }],
      levels: [{ group_id: 'g1', rank: 1, level: 'all' }],
    }
    mocked.get.mockResolvedValue(body)
    await expect(serverGroupLevelsApi.list('s1')).resolves.toEqual(body)
    expect(mocked.get).toHaveBeenCalledWith('/api/v1/server-group-levels', { server_id: 's1' })
  })

  it('set PUTs the whole list, [] included', async () => {
    mocked.put.mockResolvedValue(undefined)
    const levels = [{ group_id: 'g1', rank: 1, level: 'all' as const }]
    await serverGroupLevelsApi.set('s1', levels)
    expect(mocked.put).toHaveBeenCalledWith('/api/v1/server-group-levels', { server_id: 's1', levels })
    await serverGroupLevelsApi.set('s1', [])
    expect(mocked.put).toHaveBeenLastCalledWith('/api/v1/server-group-levels', { server_id: 's1', levels: [] })
  })
})
