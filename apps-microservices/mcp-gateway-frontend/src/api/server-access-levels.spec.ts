import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('./client', () => ({
  api: {
    get: vi.fn(),
    put: vi.fn(),
    del: vi.fn(),
  },
}))

import { api } from './client'
import { ApiError } from '@/types/api'
import { serverAccessLevelsApi, accessLevelErrorMessage } from './server-access-levels'

const mocked = api as unknown as {
  get: ReturnType<typeof vi.fn>
  put: ReturnType<typeof vi.fn>
  del: ReturnType<typeof vi.fn>
}

describe('serverAccessLevelsApi', () => {
  beforeEach(() => {
    mocked.get.mockReset()
    mocked.put.mockReset()
    mocked.del.mockReset()
  })

  it('list unwraps {levels} for one server', async () => {
    const row = { server_id: 's1', email: 'a@x.fr', level: 'team' }
    mocked.get.mockResolvedValue({ levels: [row] })
    await expect(serverAccessLevelsApi.list('s1')).resolves.toEqual([row])
    expect(mocked.get).toHaveBeenCalledWith('/api/v1/server-access-levels', { server_id: 's1' })
  })

  it('set PUTs the body and returns the row', async () => {
    const body = { server_id: 's1', email: 'a@x.fr', level: 'self' as const }
    mocked.put.mockResolvedValue({ ...body, created_at: 't', updated_at: 't' })
    const res = await serverAccessLevelsApi.set(body)
    expect(mocked.put).toHaveBeenCalledWith('/api/v1/server-access-levels', body)
    expect(res.level).toBe('self')
  })

  it('remove URL-encodes server id and email in the path', async () => {
    mocked.del.mockResolvedValue(undefined)
    await serverAccessLevelsApi.remove('s 1', 'a+b@x.fr')
    expect(mocked.del).toHaveBeenCalledWith('/api/v1/server-access-levels/s%201/a%2Bb%40x.fr')
  })
})

describe('accessLevelErrorMessage', () => {
  it('returns the API error text on 400 and 403', () => {
    const e403 = new ApiError(403, 'Forbidden', { error: 'you cannot change your own access level' })
    const e400 = new ApiError(400, 'Bad Request', { error: 'level must be deny, self, team or all' })
    expect(accessLevelErrorMessage(e403)).toBe('you cannot change your own access level')
    expect(accessLevelErrorMessage(e400)).toBe('level must be deny, self, team or all')
  })

  it('falls back to the status text when the body has no error', () => {
    expect(accessLevelErrorMessage(new ApiError(503, 'Service Unavailable'))).toBe('API Error 503: Service Unavailable')
  })

  it('handles non-Error values', () => {
    expect(accessLevelErrorMessage('boom')).toBe('Erreur inattendue')
  })
})
