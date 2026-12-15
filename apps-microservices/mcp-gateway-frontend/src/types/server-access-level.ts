// Per-user access level on one MCP server (Leexi only in v1). JSON keys
// mirror the Go backend's snake_case tags.

export type AccessLevel = 'deny' | 'self' | 'team' | 'all'

export const ACCESS_LEVEL_LABELS: Record<AccessLevel, string> = {
  deny: 'Aucun accès',
  self: 'Ses appels',
  team: 'Appels de son équipe',
  all: 'Tous les appels',
}

export interface ServerAccessLevel {
  server_id: string
  email: string
  level: AccessLevel
  created_by?: string
  created_at: string
  updated_at: string
}

export interface SetServerAccessLevelRequest {
  server_id: string
  email: string
  level: AccessLevel
}
