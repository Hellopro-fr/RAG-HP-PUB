// @vitest-environment jsdom
import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import ServerCard from './ServerCard.vue'

function card(prefix: string, isAdmin: boolean) {
  return mount(ServerCard, {
    props: { server: { id: 's1', name: 'X', tool_prefix: prefix, tool_names: [] } as never, isAdmin },
  })
}

describe('ServerCard Accès button', () => {
  it('shows for admin on Leexi and emits accessLevels(serverId)', async () => {
    const w = card('leexi', true)
    await w.find('button[title="Accès"]').trigger('click')
    expect(w.emitted('accessLevels')).toEqual([['s1']])
  })

  it('is absent for a non-admin', () => {
    expect(card('leexi', false).find('button[title="Accès"]').exists()).toBe(false)
  })

  it('is absent on another server', () => {
    expect(card('other', true).find('button[title="Accès"]').exists()).toBe(false)
  })
})
