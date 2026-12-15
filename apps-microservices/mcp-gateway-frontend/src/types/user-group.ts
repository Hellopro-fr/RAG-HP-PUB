// Global user groups (F3). JSON keys mirror the Go backend's snake_case tags.

export interface UserGroup {
  id: string
  name: string
  members: string[]
  created_by?: string
  created_at: string
}

export interface ServerProtectedGroup {
  server_id: string
  group_id: string | null
}
