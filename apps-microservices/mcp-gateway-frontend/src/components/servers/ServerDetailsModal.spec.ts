// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('@/api/servers', () => ({
  serversApi: { get: vi.fn() },
}))
vi.mock('@/api/server-access-levels', () => ({
  serverAccessLevelsApi: { list: vi.fn(() => Promise.resolve([])), set: vi.fn(), remove: vi.fn() },
  accessLevelErrorMessage: (e: unknown) => String(e),
}))

vi.mock('@/composables/useClipboard', () => ({ useClipboard: () => ({ copy: vi.fn() }) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ error: vi.fn() }) }))

import { serversApi } from '@/api/servers'
import { serverAccessLevelsApi } from '@/api/server-access-levels'
import { useAuthStore } from '@/stores/auth'
import ServerDetailsModal from './ServerDetailsModal.vue'

const PANEL_TITLE = "Niveaux d'accès par utilisateur"

async function mountAs(role: 'admin' | 'read-only') {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().user = { email: 'me@x.fr', role }
  vi.mocked(serversApi.get).mockResolvedValue({
    id: 's1', name: 'Leexi', tool_prefix: 'leexi', health_status: 'healthy',
    tools: [], mcp_transport: 'http', transport_preference: 'auto', url: 'http://x',
  } as never)
  const w = mount(ServerDetailsModal, { props: { serverId: 's1' }, global: { plugins: [pinia] } })
  await flushPromises()
  return w
}

describe('ServerDetailsModal access-level panel', () => {
  beforeEach(() => vi.mocked(serverAccessLevelsApi.list).mockClear())

  it('is absent and makes no access-levels call for a non-admin on Leexi', async () => {
    const w = await mountAs('read-only')
    expect(w.text()).not.toContain(PANEL_TITLE)
    expect(serverAccessLevelsApi.list).not.toHaveBeenCalled()
  })

  it('is present for an admin on Leexi', async () => {
    const w = await mountAs('admin')
    expect(w.text()).toContain(PANEL_TITLE)
    expect(serverAccessLevelsApi.list).toHaveBeenCalledWith('s1')
  })
})
