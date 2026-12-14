<template>
  <div class="fixed inset-0 bg-black/50 z-50 flex items-center justify-center" @click.self="emit('close')">
    <div class="bg-white dark:bg-gray-900 rounded-lg shadow-theme-xl p-6 max-w-2xl w-full max-h-[90vh] overflow-y-auto">
      <div class="flex items-center justify-between mb-4">
        <h2 class="text-lg font-semibold text-gray-900 dark:text-white">Accès — {{ serverName }}</h2>
        <button class="p-1.5 rounded hover:bg-gray-100 dark:hover:bg-white/5 text-gray-500 dark:text-gray-400" @click="emit('close')">
          <i class="pi pi-times" />
        </button>
      </div>

      <div>
      <h3 class="text-sm font-semibold text-gray-900 dark:text-white mb-3">Niveaux d'accès par utilisateur</h3>
      <div v-if="levelsError" class="text-sm text-error-600 dark:text-error-400 mb-2">{{ levelsError }}</div>
      <div v-if="levels.length === 0" class="text-sm text-gray-500 dark:text-gray-400 mb-2">Aucun niveau défini</div>
      <div v-else class="space-y-2 mb-3">
        <div
          v-for="row in levels"
          :key="row.email"
          class="flex items-center justify-between gap-2 p-2 rounded border border-gray-100 dark:border-gray-800 bg-gray-50 dark:bg-gray-800"
        >
          <span class="text-sm text-gray-800 dark:text-gray-200 truncate">
            {{ row.email }}
            <span v-if="isSelf(row.email)" class="text-xs text-gray-500 dark:text-gray-400">(vous)</span>
          </span>
          <div class="flex items-center gap-2">
            <select
              :value="row.level"
              :disabled="isSelf(row.email)"
              class="text-sm rounded border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-900 text-gray-800 dark:text-gray-200 px-2 py-1 disabled:opacity-50"
              @change="changeLevel(row, $event.target as HTMLSelectElement)"
            >
              <option v-for="(label, value) in ACCESS_LEVEL_LABELS" :key="value" :value="value">{{ label }}</option>
            </select>
            <button
              :disabled="isSelf(row.email)"
              class="p-1 rounded hover:bg-gray-200 dark:hover:bg-gray-700 text-gray-500 dark:text-gray-400 text-xs disabled:opacity-50"
              title="Supprimer"
              @click="removeLevel(row.email)"
            >
              <i class="pi pi-trash" />
            </button>
          </div>
        </div>
      </div>
      <form class="flex items-center gap-2" @submit.prevent="addLevel">
        <input
          v-model="newEmail"
          type="email"
          required
          placeholder="email@exemple.fr"
          class="flex-1 text-sm rounded border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-900 text-gray-800 dark:text-gray-200 px-2 py-1"
        />
        <select
          v-model="newLevel"
          class="text-sm rounded border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-900 text-gray-800 dark:text-gray-200 px-2 py-1"
        >
          <option v-for="(label, value) in ACCESS_LEVEL_LABELS" :key="value" :value="value">{{ label }}</option>
        </select>
        <button type="submit" class="text-sm px-3 py-1 rounded bg-brand-500 hover:bg-brand-600 text-white">Ajouter</button>
      </form>
    </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { serverAccessLevelsApi, accessLevelErrorMessage } from '@/api/server-access-levels'
import { useAuthStore } from '@/stores/auth'
import { ACCESS_LEVEL_LABELS } from '@/types/server-access-level'
import type { AccessLevel, ServerAccessLevel } from '@/types/server-access-level'

const props = defineProps<{ serverId: string; serverName: string }>()
const emit = defineEmits<{ close: [] }>()

const auth = useAuthStore()

const levels = ref<ServerAccessLevel[]>([])
const levelsError = ref('')
const newEmail = ref('')
const newLevel = ref<AccessLevel>('self')

onMounted(loadLevels)

// The backend answers 403 on the caller's own row; disable the controls up front.
function isSelf(email: string): boolean {
  return email.toLowerCase() === (auth.user?.email ?? '').toLowerCase()
}

// Own errors: a failure here stays in this modal.
async function loadLevels() {
  try {
    levels.value = await serverAccessLevelsApi.list(props.serverId)
  } catch (err) {
    levelsError.value = accessLevelErrorMessage(err)
  }
}

async function mutateLevels(action: () => Promise<unknown>) {
  levelsError.value = ''
  try {
    await action()
  } catch (err) {
    levelsError.value = accessLevelErrorMessage(err)
  }
  // Reload on failure too so a rejected select change snaps back to the stored level.
  await loadLevels()
}

// A failed PUT leaves the stored level unchanged: snap the select back to it.
async function changeLevel(row: ServerAccessLevel, el: HTMLSelectElement) {
  await saveLevel(row.email, el.value as AccessLevel)
  el.value = levels.value.find(l => l.email === row.email)?.level ?? row.level
}

function saveLevel(email: string, level: AccessLevel) {
  return mutateLevels(() => serverAccessLevelsApi.set({ server_id: props.serverId, email, level }))
}

async function addLevel() {
  await saveLevel(newEmail.value.trim(), newLevel.value)
  if (!levelsError.value) newEmail.value = ''
}

function removeLevel(email: string) {
  return mutateLevels(() => serverAccessLevelsApi.remove(props.serverId, email))
}
</script>
