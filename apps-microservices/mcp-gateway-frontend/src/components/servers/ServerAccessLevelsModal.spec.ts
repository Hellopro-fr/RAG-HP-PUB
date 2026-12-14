// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('@/api/server-access-levels', () => ({
  serverAccessLevelsApi: { list: vi.fn(), set: vi.fn(), remove: vi.fn() },
  accessLevelErrorMessage: (e: unknown) => String(e),
}))

import { serverAccessLevelsApi } from '@/api/server-access-levels'
import { useAuthStore } from '@/stores/auth'
import ServerAccessLevelsModal from './ServerAccessLevelsModal.vue'

const api = vi.mocked(serverAccessLevelsApi)

async function mountModal() {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().user = { email: 'me@x.fr', role: 'admin' }
  const w = mount(ServerAccessLevelsModal, {
    props: { serverId: 's1', serverName: 'Leexi' },
    global: { plugins: [pinia] },
  })
  await flushPromises()
  return w
}

describe('ServerAccessLevelsModal', () => {
  beforeEach(() => {
    api.list.mockReset()
    api.set.mockReset()
    api.list.mockResolvedValue([
      { server_id: 's1', email: 'ME@x.fr', level: 'self' },
      { server_id: 's1', email: 'a@x.fr', level: 'team' },
    ] as never)
  })

  it('lists the rows of the server with the server name in the header', async () => {
    const w = await mountModal()
    expect(api.list).toHaveBeenCalledWith('s1')
    expect(w.text()).toContain('Leexi')
    expect(w.text()).toContain('a@x.fr')
  })

  it("locks the viewer's own row only", async () => {
    const w = await mountModal()
    const selects = w.findAll('select')
    expect(selects[0].attributes('disabled')).toBeDefined()
    expect(selects[1].attributes('disabled')).toBeUndefined()
    expect(w.text()).toContain('(vous)')
  })

  it('shows the error locally and snaps the select back when the change fails', async () => {
    api.set.mockRejectedValue('boom')
    const w = await mountModal()
    const select = w.findAll('select')[1]
    await select.setValue('self')
    await flushPromises()
    expect(w.text()).toContain('boom')
    expect((select.element as HTMLSelectElement).value).toBe('team')
  })

  it('emits close', async () => {
    const w = await mountModal()
    await w.find('button').trigger('click')
    expect(w.emitted('close')).toBeTruthy()
  })
})
