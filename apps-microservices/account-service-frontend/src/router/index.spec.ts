import { describe, it, expect } from 'vitest'
import router from './index'

describe('router', () => {
  it('has /login as public route', () => {
    const route = router.getRoutes().find((r) => r.path === '/login')
    expect(route).toBeDefined()
    expect(route?.meta.requiresAuth).toBe(false)
  })

  it('lets only admins edit a service', () => {
    const minRole = (path: string) => router.getRoutes().find((r) => r.path === path)?.meta.minRole
    expect(minRole('/admin/services/:id/edit')).toBe('admin')
    expect(minRole('/admin/services')).toBeUndefined()
    expect(minRole('/admin/services/new')).toBeUndefined()
  })
})
