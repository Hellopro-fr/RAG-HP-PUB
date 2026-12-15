// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('@/api/server-access-levels', () => ({
  serverAccessLevelsApi: { list: vi.fn(), set: vi.fn(), remove: vi.fn() },
  accessLevelErrorMessage: (e: unknown) => String(e),
}))
vi.mock('@/api/user-groups', () => ({
  userGroupsApi: { list: vi.fn(), getProtected: vi.fn(), setProtected: vi.fn() },
}))

import { serverAccessLevelsApi } from '@/api/server-access-levels'
import { userGroupsApi } from '@/api/user-groups'
import { useAuthStore } from '@/stores/auth'
import ServerAccessLevelsModal from './ServerAccessLevelsModal.vue'

const api = vi.mocked(serverAccessLevelsApi)
const groups = vi.mocked(userGroupsApi)

async function mountModal() {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().user = { email: 'me@x.fr', role: 'admin' }
  const w = mount(ServerAccessLevelsModal, {
    props: { serverId: 's1', serverName: 'Leexi' },
    global: { plugins: [pinia] },
    attachTo: document.body,
  })
  await flushPromises()
  return w
}

describe('ServerAccessLevelsModal', () => {
  beforeEach(() => {
    api.list.mockReset()
    api.set.mockReset()
    groups.list.mockReset()
    groups.getProtected.mockReset()
    groups.setProtected.mockReset()
    groups.list.mockResolvedValue([
      { id: 'g1', name: 'Boss', members: ['a@x.fr', 'b@x.fr'], created_at: 't' },
      { id: 'g2', name: 'Admin', members: ['c@x.fr'], created_at: 't' },
      { id: 'g3', name: 'Vide', members: [], created_at: 't' },
    ])
    groups.getProtected.mockResolvedValue('g1')
    document.body.innerHTML = ''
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
    const selects = w.findAll('select').slice(1)
    expect(selects[0].attributes('disabled')).toBeDefined()
    expect(selects[1].attributes('disabled')).toBeUndefined()
    expect(w.text()).toContain('(vous)')
  })

  it('shows the error locally and snaps the select back when the change fails', async () => {
    api.set.mockRejectedValue('boom')
    const w = await mountModal()
    const select = w.findAll('select')[2]
    await select.setValue('self')
    await flushPromises()
    expect(w.text()).toContain('boom')
    expect((select.element as HTMLSelectElement).value).toBe('team')
  })

  const protectedSelect = (w: Awaited<ReturnType<typeof mountModal>>) => w.find('select[data-test="protected-group"]')
  const confirmBtn = () => [...document.body.querySelectorAll('button')].find(b => b.textContent?.trim() === 'Retirer la protection')

  it('shows the current protected group and the help line', async () => {
    const w = await mountModal()
    expect(groups.getProtected).toHaveBeenCalledWith('s1')
    expect((protectedSelect(w).element as HTMLSelectElement).value).toBe('g1')
    expect(w.text()).toContain('Groupe protégé')
    expect(w.text()).toContain('visibles que par leurs participants')
  })

  const replaceBtn = () => [...document.body.querySelectorAll('button')].find(b => b.textContent?.trim() === 'Remplacer le groupe')

  it('asks confirmation before replacing the stored group, then saves', async () => {
    groups.setProtected.mockResolvedValue(undefined)
    const w = await mountModal()
    await protectedSelect(w).setValue('g2')
    await flushPromises()
    expect(groups.setProtected).not.toHaveBeenCalled()
    expect(document.body.textContent).toContain('ne seront plus protégés')
    replaceBtn()!.click()
    await flushPromises()
    expect(groups.setProtected).toHaveBeenCalledWith('s1', 'g2')
    expect((protectedSelect(w).element as HTMLSelectElement).value).toBe('g2')
  })

  it('cancelling the replace confirmation snaps the select back', async () => {
    const w = await mountModal()
    await protectedSelect(w).setValue('g2')
    await flushPromises()
    ;[...document.body.querySelectorAll('button')].find(b => b.textContent?.trim() === 'Annuler')!.click()
    await flushPromises()
    expect(groups.setProtected).not.toHaveBeenCalled()
    expect((protectedSelect(w).element as HTMLSelectElement).value).toBe('g1')
  })

  it('sets a group without confirmation when none was stored', async () => {
    groups.getProtected.mockResolvedValue(null)
    groups.setProtected.mockResolvedValue(undefined)
    const w = await mountModal()
    await protectedSelect(w).setValue('g2')
    await flushPromises()
    expect(groups.setProtected).toHaveBeenCalledWith('s1', 'g2')
  })

  it('shows the member count in each option', async () => {
    const w = await mountModal()
    const labels = protectedSelect(w).findAll('option').map(o => o.text())
    expect(labels).toEqual(['Aucun', 'Boss (2 membres)', 'Admin (1 membre)', 'Vide (0 membre)'])
  })

  it('disables the select while a save is in flight', async () => {
    groups.getProtected.mockResolvedValue(null)
    let done!: () => void
    groups.setProtected.mockReturnValue(new Promise<void>(r => { done = r }))
    const w = await mountModal()
    await protectedSelect(w).setValue('g2')
    await flushPromises()
    expect(protectedSelect(w).attributes('disabled')).toBeDefined()
    done()
    await flushPromises()
    expect(protectedSelect(w).attributes('disabled')).toBeUndefined()
  })

  it('treats a stored group missing from the list as a load error', async () => {
    groups.getProtected.mockResolvedValue('gone')
    const w = await mountModal()
    expect(protectedSelect(w).exists()).toBe(false)
    expect(w.find('[role="alert"]').exists()).toBe(true)
  })

  it('asks confirmation before clearing (Aucun), then saves null', async () => {
    groups.setProtected.mockResolvedValue(undefined)
    const w = await mountModal()
    await protectedSelect(w).setValue('')
    await flushPromises()
    expect(groups.setProtected).not.toHaveBeenCalled()
    confirmBtn()!.click()
    await flushPromises()
    expect(groups.setProtected).toHaveBeenCalledWith('s1', null)
  })

  it('cancelling the clear confirmation snaps the select back', async () => {
    const w = await mountModal()
    await protectedSelect(w).setValue('')
    await flushPromises()
    ;[...document.body.querySelectorAll('button')].find(b => b.textContent?.trim() === 'Annuler')!.click()
    await flushPromises()
    expect(groups.setProtected).not.toHaveBeenCalled()
    expect((protectedSelect(w).element as HTMLSelectElement).value).toBe('g1')
  })

  it('shows the error and snaps back when the save fails', async () => {
    groups.setProtected.mockRejectedValue('group not found')
    const w = await mountModal()
    await protectedSelect(w).setValue('g2')
    await flushPromises()
    replaceBtn()!.click()
    await flushPromises()
    expect(w.text()).toContain('group not found')
    expect((protectedSelect(w).element as HTMLSelectElement).value).toBe('g1')
  })

  it('shows Aucun when no group is protected', async () => {
    groups.getProtected.mockResolvedValue(null)
    const w = await mountModal()
    expect((protectedSelect(w).element as HTMLSelectElement).value).toBe('')
  })

  it('never shows Aucun when the current value cannot be loaded', async () => {
    groups.getProtected.mockRejectedValue('boom')
    const w = await mountModal()
    expect(w.text()).toContain('boom')
    expect(protectedSelect(w).exists()).toBe(false)
  })

  it('emits close', async () => {
    const w = await mountModal()
    await w.find('button').trigger('click')
    expect(w.emitted('close')).toBeTruthy()
  })
})
