// @vitest-environment jsdom
import { describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('@/api/servers', () => ({
  serversApi: { get: vi.fn() },
}))
vi.mock('@/api/server-access-levels', () => ({
  serverAccessLevelsApi: { list: vi.fn(), set: vi.fn(), remove: vi.fn() },
  accessLevelErrorMessage: (e: unknown) => String(e),
}))

vi.mock('@/composables/useClipboard', () => ({ useClipboard: () => ({ copy: vi.fn() }) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ error: vi.fn() }) }))

import { serversApi } from '@/api/servers'
import { serverAccessLevelsApi } from '@/api/server-access-levels'
import { useAuthStore } from '@/stores/auth'
import ServerDetailsModal from './ServerDetailsModal.vue'

describe('ServerDetailsModal', () => {
  it('has no access-level panel and never calls the access-levels API, even for an admin on Leexi', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    useAuthStore().user = { email: 'me@x.fr', role: 'admin' }
    vi.mocked(serversApi.get).mockResolvedValue({
      id: 's1', name: 'Leexi', tool_prefix: 'leexi', health_status: 'healthy',
      tools: [], mcp_transport: 'http', transport_preference: 'auto', url: 'http://x',
    } as never)
    const w = mount(ServerDetailsModal, { props: { serverId: 's1' }, global: { plugins: [pinia] } })
    await flushPromises()
    expect(w.text()).not.toContain("Niveaux d'accès par utilisateur")
    expect(serverAccessLevelsApi.list).not.toHaveBeenCalled()
  })
})
