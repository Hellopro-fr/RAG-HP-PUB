// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('@/api/user-groups', () => ({
  userGroupsApi: {
    list: vi.fn(), create: vi.fn(), rename: vi.fn(), remove: vi.fn(), addMember: vi.fn(), removeMember: vi.fn(),
  },
}))
vi.mock('@/api/server-access-levels', () => ({
  accessLevelErrorMessage: (e: unknown) => String(e),
}))

import { userGroupsApi } from '@/api/user-groups'
import { useAuthStore } from '@/stores/auth'
import UserGroupsView from './UserGroupsView.vue'

const api = vi.mocked(userGroupsApi)

const GROUPS = [
  { id: 'g1', name: 'Boss', members: ['me@x.fr', 'a@x.fr'], created_at: 't' },
  { id: 'g2', name: 'Admin', members: [], created_at: 't' },
]

async function mountView() {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().user = { email: 'ME@x.fr', role: 'admin' }
  const w = mount(UserGroupsView, {
    global: { plugins: [pinia], stubs: { ConfirmDialog: false, PageBreadcrumb: true } },
    attachTo: document.body,
  })
  await flushPromises()
  return w
}
const btn = (w: ReturnType<typeof mount>, title: string) => w.find(`button[title="${title}"]`)

describe('UserGroupsView', () => {
  beforeEach(() => {
    Object.values(api).forEach(f => f.mockReset())
    api.list.mockResolvedValue(JSON.parse(JSON.stringify(GROUPS)))
    document.body.innerHTML = ''
  })

  it('lists groups with their members', async () => {
    const w = await mountView()
    expect(w.text()).toContain('Boss')
    expect(w.text()).toContain('Admin')
    expect(w.text()).toContain('a@x.fr')
  })

  it('keeps the list mounted (no spinner) while an action refreshes', async () => {
    api.removeMember.mockResolvedValue(undefined)
    const w = await mountView()
    let resolve!: (g: typeof GROUPS) => void
    api.list.mockReturnValueOnce(new Promise(r => { resolve = r as never }))
    await w.find('button[title="Retirer a@x.fr"]').trigger('click')
    await flushPromises()
    expect(w.find('.pi-spinner').exists()).toBe(false)
    expect(w.text()).toContain('Boss')
    resolve(GROUPS)
    await flushPromises()
  })

  it('shows the API error when the list fails', async () => {
    api.list.mockRejectedValue('nope')
    const w = await mountView()
    expect(w.text()).toContain('nope')
  })

  it('creates a group and reloads', async () => {
    api.create.mockResolvedValue(GROUPS[0] as never)
    const w = await mountView()
    await w.find('input[placeholder="Nouveau groupe"]').setValue('  Ops ')
    await w.find('form[data-test="new-group"]').trigger('submit')
    await flushPromises()
    expect(api.create).toHaveBeenCalledWith('Ops')
    expect(api.list).toHaveBeenCalledTimes(2)
  })

  it('shows the 409 message on a duplicate name', async () => {
    api.create.mockRejectedValue('group name already taken')
    const w = await mountView()
    await w.find('input[placeholder="Nouveau groupe"]').setValue('Boss')
    await w.find('form[data-test="new-group"]').trigger('submit')
    await flushPromises()
    expect(w.text()).toContain('group name already taken')
  })

  it('renames a group', async () => {
    api.rename.mockResolvedValue(GROUPS[0] as never)
    const w = await mountView()
    await btn(w, 'Renommer').trigger('click')
    await w.find('input[data-test="rename"]').setValue('Direction')
    await w.find('form[data-test="rename-form"]').trigger('submit')
    await flushPromises()
    expect(api.rename).toHaveBeenCalledWith('g1', 'Direction')
  })

  it('deletes a group only after confirmation', async () => {
    api.remove.mockResolvedValue(undefined)
    const w = await mountView()
    await btn(w, 'Supprimer le groupe').trigger('click')
    await flushPromises()
    expect(api.remove).not.toHaveBeenCalled()
    const confirm = [...document.body.querySelectorAll('button')].find(b => b.textContent?.trim() === 'Supprimer')!
    confirm.click()
    await flushPromises()
    expect(api.remove).toHaveBeenCalledWith('g1')
  })

  it('shows the 409 message when the group is still protected', async () => {
    api.remove.mockRejectedValue('group is used as protected group')
    const w = await mountView()
    await btn(w, 'Supprimer le groupe').trigger('click')
    await flushPromises()
    ;[...document.body.querySelectorAll('button')].find(b => b.textContent?.trim() === 'Supprimer')!.click()
    await flushPromises()
    expect(w.text()).toContain('group is used as protected group')
  })

  it('adds a member', async () => {
    api.addMember.mockResolvedValue(undefined)
    const w = await mountView()
    await w.find('input[data-test="member-g2"]').setValue(' b@x.fr ')
    await w.find('form[data-test="add-member-g2"]').trigger('submit')
    await flushPromises()
    expect(api.addMember).toHaveBeenCalledWith('g2', 'b@x.fr')
  })

  it('removes a member', async () => {
    api.removeMember.mockResolvedValue(undefined)
    const w = await mountView()
    await w.find('button[title="Retirer a@x.fr"]').trigger('click')
    await flushPromises()
    expect(api.removeMember).toHaveBeenCalledWith('g1', 'a@x.fr')
  })

  it('locks the own email: label (vous), no remove button', async () => {
    const w = await mountView()
    expect(w.text()).toContain('(vous)')
    expect(w.find('button[title="Retirer me@x.fr"]').exists()).toBe(false)
  })
})
