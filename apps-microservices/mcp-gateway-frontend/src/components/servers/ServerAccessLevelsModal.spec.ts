// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('@/api/server-access-levels', () => ({
  serverAccessLevelsApi: { list: vi.fn(), set: vi.fn(), remove: vi.fn() },
  accessLevelErrorMessage: (e: unknown) => String(e),
}))
vi.mock('@/api/server-group-levels', () => ({
  serverGroupLevelsApi: { list: vi.fn(), set: vi.fn() },
}))

import { serverAccessLevelsApi } from '@/api/server-access-levels'
import { serverGroupLevelsApi } from '@/api/server-group-levels'
import { ApiError } from '@/types/api'
import { useAuthStore } from '@/stores/auth'
import ServerAccessLevelsModal from './ServerAccessLevelsModal.vue'

const api = vi.mocked(serverAccessLevelsApi)
const groupApi = vi.mocked(serverGroupLevelsApi)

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

type Wrapper = Awaited<ReturnType<typeof mountModal>>

const rankInput = (w: Wrapper, id: string) => w.find(`input[data-test="rank-${id}"]`)
const levelSelect = (w: Wrapper, id: string) => w.find(`select[data-test="level-${id}"]`)
const saveBtn = (w: Wrapper) => w.find('button[data-test="save-order"]')
const dialogBtn = (label: string) => [...document.body.querySelectorAll('button')].find(b => b.textContent?.trim() === label)

async function setRank(w: Wrapper, id: string, value: string) {
  await rankInput(w, id).setValue(value)
}

async function save(w: Wrapper) {
  await saveBtn(w).trigger('click')
  await flushPromises()
}

describe('ServerAccessLevelsModal', () => {
  beforeEach(() => {
    api.list.mockReset()
    api.set.mockReset()
    groupApi.list.mockReset()
    groupApi.set.mockReset()
    document.body.innerHTML = ''
    api.list.mockResolvedValue([
      { server_id: 's1', email: 'ME@x.fr', level: 'self' },
      { server_id: 's1', email: 'a@x.fr', level: 'team' },
    ] as never)
    groupApi.list.mockResolvedValue({
      groups: [
        { id: 'g1', name: 'CEO', member_count: 2 },
        { id: 'g2', name: 'Admin', member_count: 1 },
        { id: 'g3', name: 'User', member_count: 0 },
      ],
      levels: [{ group_id: 'g1', rank: 1, level: 'all' }],
    })
    groupApi.set.mockResolvedValue(undefined)
  })

  describe('individual levels', () => {
    const userSelects = (w: Wrapper) => w.find('[data-test="user-levels"]').findAll('select')

    it('lists the rows of the server with the server name in the header', async () => {
      const w = await mountModal()
      expect(api.list).toHaveBeenCalledWith('s1')
      expect(w.text()).toContain('Leexi')
      expect(w.text()).toContain('a@x.fr')
    })

    it("locks the viewer's own row only", async () => {
      const w = await mountModal()
      const selects = userSelects(w)
      expect(selects[0].attributes('disabled')).toBeDefined()
      expect(selects[1].attributes('disabled')).toBeUndefined()
      expect(w.text()).toContain('(vous)')
    })

    it('shows the error locally and snaps the select back when the change fails', async () => {
      api.set.mockRejectedValue('boom')
      const w = await mountModal()
      const select = userSelects(w)[1]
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

  describe('order of the groups', () => {
    it('loads the groups of the server and shows name, member count, rank and level', async () => {
      const w = await mountModal()
      expect(groupApi.list).toHaveBeenCalledWith('s1')
      expect(w.text()).toContain('Priorité des groupes')
      const rows = w.findAll('tbody tr')
      expect(rows.map(r => r.find('td').text())).toEqual(['CEO', 'Admin', 'User'])
      expect(rows[0].findAll('td')[1].text()).toBe('2')
      expect((rankInput(w, 'g1').element as HTMLInputElement).value).toBe('1')
      expect((levelSelect(w, 'g1').element as HTMLSelectElement).value).toBe('all')
      expect((rankInput(w, 'g2').element as HTMLInputElement).value).toBe('')
      expect(levelSelect(w, 'g2').attributes('disabled')).toBeDefined()
    })

    it('shows the error and no table when the load fails, and never saves', async () => {
      groupApi.list.mockRejectedValue('annuaire indisponible')
      const w = await mountModal()
      expect(w.text()).toContain('annuaire indisponible')
      expect(w.find('table').exists()).toBe(false)
      expect(saveBtn(w).exists()).toBe(false)
      expect(groupApi.set).not.toHaveBeenCalled()
    })

    it('saves the ranked groups only, with the level of each', async () => {
      const w = await mountModal()
      await setRank(w, 'g2', '2')
      await levelSelect(w, 'g2').setValue('team')
      await save(w)
      expect(groupApi.set).toHaveBeenCalledWith('s1', [
        { group_id: 'g1', rank: 1, level: 'all' },
        { group_id: 'g2', rank: 2, level: 'team' },
      ])
      expect(document.body.textContent).not.toContain('Confirmer')
      expect(w.find('[role="status"]').text()).toContain('enregistrée')
    })

    it('lets two groups share a rank', async () => {
      const w = await mountModal()
      await setRank(w, 'g2', '2')
      await setRank(w, 'g3', '2')
      await save(w)
      expect(groupApi.set).toHaveBeenCalledWith('s1', [
        { group_id: 'g1', rank: 1, level: 'all' },
        { group_id: 'g2', rank: 2, level: 'self' },
        { group_id: 'g3', rank: 2, level: 'self' },
      ])
    })

    it.each(['0', '-1', '1.5', 'abc', '1e2', '2147483648', '99999999999999999999'])('refuses rank %s without saving', async bad => {
      const w = await mountModal()
      await setRank(w, 'g2', bad)
      await save(w)
      expect(groupApi.set).not.toHaveBeenCalled()
      expect(w.find('[role="alert"]').text()).toContain('nombre entier')
      expect(w.find('[role="alert"]').text()).toContain('2147483647')
    })

    it('accepts the largest rank the API takes', async () => {
      const w = await mountModal()
      await setRank(w, 'g2', '2147483647')
      await save(w)
      expect(groupApi.set).toHaveBeenCalledWith('s1', expect.arrayContaining([{ group_id: 'g2', rank: 2147483647, level: 'self' }]))
    })

    it('asks confirmation when a rank changes: cancel keeps the stored order, confirm saves', async () => {
      const w = await mountModal()
      await setRank(w, 'g1', '2')
      await save(w)
      expect(groupApi.set).not.toHaveBeenCalled()
      expect(document.body.textContent).toContain('Confirmer')
      dialogBtn('Annuler')!.click()
      await flushPromises()
      expect(groupApi.set).not.toHaveBeenCalled()
      await save(w)
      dialogBtn('Confirmer')!.click()
      await flushPromises()
      expect(groupApi.set).toHaveBeenCalledWith('s1', [{ group_id: 'g1', rank: 2, level: 'all' }])
    })

    it('asks confirmation when a ranked group loses its rank, [] removes the whole order', async () => {
      const w = await mountModal()
      await setRank(w, 'g1', '')
      await save(w)
      expect(groupApi.set).not.toHaveBeenCalled()
      dialogBtn('Confirmer')!.click()
      await flushPromises()
      expect(groupApi.set).toHaveBeenCalledWith('s1', [])
    })

    it('does not ask when only a level changes', async () => {
      const w = await mountModal()
      await levelSelect(w, 'g1').setValue('team')
      await save(w)
      expect(groupApi.set).toHaveBeenCalledWith('s1', [{ group_id: 'g1', rank: 1, level: 'team' }])
    })

    describe('configured group that no longer exists', () => {
      beforeEach(() => {
        groupApi.list.mockResolvedValue({
          groups: [{ id: 'g1', name: 'CEO', member_count: 2 }],
          levels: [
            { group_id: 'g1', rank: 1, level: 'all' },
            { group_id: 'gone', rank: 2, level: 'team' },
          ],
        })
      })

      it('is kept and marked "Groupe supprimé", never dropped silently', async () => {
        const w = await mountModal()
        expect(w.text()).toContain('Groupe supprimé (gone)')
        expect(w.find('button[data-test="remove-gone"]').attributes('aria-label')).toBe('Retirer Groupe supprimé (gone)')
        expect(w.findAll('tbody tr')).toHaveLength(2)
        await setRank(w, 'g1', '1')
        await save(w)
        expect(groupApi.set).toHaveBeenCalledWith('s1', [
          { group_id: 'g1', rank: 1, level: 'all' },
          { group_id: 'gone', rank: 2, level: 'team' },
        ])
      })

      it('can be removed, after a confirmation', async () => {
        const w = await mountModal()
        await w.find('button[data-test="remove-gone"]').trigger('click')
        expect(w.findAll('tbody tr')).toHaveLength(1)
        await save(w)
        expect(groupApi.set).not.toHaveBeenCalled()
        dialogBtn('Confirmer')!.click()
        await flushPromises()
        expect(groupApi.set).toHaveBeenCalledWith('s1', [{ group_id: 'g1', rank: 1, level: 'all' }])
      })
    })

    it('tells two deleted groups apart by a short id', async () => {
      groupApi.list.mockResolvedValue({
        groups: [],
        levels: [
          { group_id: '3f2a1b9c-aaaa-bbbb-cccc-000000000001', rank: 1, level: 'all' },
          { group_id: '7d4e5f60-aaaa-bbbb-cccc-000000000002', rank: 2, level: 'all' },
        ],
      })
      const w = await mountModal()
      expect(w.text()).toContain('Groupe supprimé (3f2a1b9c)')
      expect(w.text()).toContain('Groupe supprimé (7d4e5f60)')
    })

    describe('error messages', () => {
      const alertText = (w: Wrapper) => w.find('[role="alert"]').text()

      it('404 on save with a deleted row shown: points to Retirer', async () => {
        groupApi.list.mockResolvedValue({
          groups: [{ id: 'g1', name: 'CEO', member_count: 2 }],
          levels: [{ group_id: 'gone', rank: 2, level: 'team' }],
        })
        groupApi.set.mockRejectedValue(new ApiError(404, 'Not Found', { error: 'group 3f2a not found' }))
        const w = await mountModal()
        await save(w)
        expect(alertText(w)).toBe("Un groupe de la liste n'existe plus dans account-service. Cliquez sur « Retirer » sur la ligne « Groupe supprimé », puis enregistrez.")
      })

      it('404 on save with no deleted row: asks to close and reopen, no row pointed at', async () => {
        groupApi.set.mockRejectedValue(new ApiError(404, 'Not Found', { error: 'group 3f2a not found' }))
        const w = await mountModal()
        await setRank(w, 'g2', '2')
        await save(w)
        expect(alertText(w)).toContain('Fermez')
        expect(alertText(w)).toContain('rouvrez')
        expect(alertText(w)).not.toContain('Retirer')
        expect(alertText(w)).not.toContain('3f2a')
      })

      it('502 on save: directory unavailable', async () => {
        groupApi.set.mockRejectedValue(new ApiError(502, 'Bad Gateway', { error: 'directory: dial tcp 10.0.0.1' }))
        const w = await mountModal()
        await setRank(w, 'g2', '2')
        await save(w)
        expect(alertText(w)).toBe("L'annuaire account-service est indisponible. Réessayez plus tard.")
      })

      it('502 on load: directory unavailable, no table', async () => {
        groupApi.list.mockRejectedValue(new ApiError(502, 'Bad Gateway', { error: 'directory: dial tcp 10.0.0.1' }))
        const w = await mountModal()
        expect(alertText(w)).toBe("L'annuaire account-service est indisponible. Réessayez plus tard.")
        expect(w.find('table').exists()).toBe(false)
      })

      it('other API errors keep the backend text', async () => {
        const err = new ApiError(400, 'Bad Request', { error: 'rank too high' })
        groupApi.set.mockRejectedValue(err)
        const w = await mountModal()
        await setRank(w, 'g2', '2')
        await save(w)
        expect(alertText(w)).toBe(String(err)) // the mocked accessLevelErrorMessage
      })
    })

    it('clears the success message when the next save fails', async () => {
      const w = await mountModal()
      await setRank(w, 'g2', '2')
      await save(w)
      expect(w.find('[role="status"]').text()).toContain('enregistrée')
      groupApi.set.mockRejectedValue('boom')
      await save(w) // same order again, no edit in between: only the save itself can clear the message
      expect(w.find('[role="alert"]').text()).toContain('boom')
      expect(w.find('[role="status"]').text()).toBe('')
    })

    it('clears the success message when the order is edited', async () => {
      const w = await mountModal()
      await setRank(w, 'g2', '2')
      await save(w)
      await setRank(w, 'g3', '3')
      expect(w.find('[role="status"]').text()).toBe('')
    })

    it('keeps the status element in the page before any save', async () => {
      const w = await mountModal()
      expect(w.find('[role="status"]').exists()).toBe(true)
      expect(w.find('[role="status"]').text()).toBe('')
    })

    it('disables Enregistrer while the save is pending', async () => {
      let done!: () => void
      groupApi.set.mockReturnValue(new Promise<void>(r => { done = r }))
      const w = await mountModal()
      await setRank(w, 'g2', '2')
      await save(w)
      expect(saveBtn(w).attributes('disabled')).toBeDefined()
      done()
      await flushPromises()
      expect(saveBtn(w).attributes('disabled')).toBeUndefined()
    })

    it('shows the API error and keeps the table when the save fails', async () => {
      groupApi.set.mockRejectedValue('group not found')
      const w = await mountModal()
      await setRank(w, 'g2', '2')
      await save(w)
      expect(w.find('[role="alert"]').text()).toContain('group not found')
      expect(w.find('[role="status"]').text()).toBe('')
      expect((rankInput(w, 'g2').element as HTMLInputElement).value).toBe('2')
    })

    it('after a failed save, a retry still asks confirmation for the stored order', async () => {
      groupApi.set.mockRejectedValueOnce('boom')
      const w = await mountModal()
      await setRank(w, 'g1', '')
      await save(w)
      dialogBtn('Confirmer')!.click()
      await flushPromises()
      await save(w)
      expect(document.body.textContent).toContain('Confirmer')
    })

    it('after a good save, the saved order is the new reference for confirmations', async () => {
      const w = await mountModal()
      await setRank(w, 'g1', '')
      await save(w)
      dialogBtn('Confirmer')!.click()
      await flushPromises()
      document.body.innerHTML = ''
      groupApi.set.mockClear()
      await setRank(w, 'g2', '3')
      await save(w)
      expect(groupApi.set).toHaveBeenCalledWith('s1', [{ group_id: 'g2', rank: 3, level: 'self' }])
    })
  })
})
