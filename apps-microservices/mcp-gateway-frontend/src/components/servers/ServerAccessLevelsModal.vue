<template>
  <div class="fixed inset-0 bg-black/50 z-50 flex items-center justify-center" @click.self="emit('close')">
    <div class="bg-white dark:bg-gray-900 rounded-lg shadow-theme-xl p-6 max-w-2xl w-full max-h-[90vh] overflow-y-auto">
      <div class="flex items-center justify-between mb-4">
        <h2 class="text-lg font-semibold text-gray-900 dark:text-white">Accès — {{ serverName }}</h2>
        <button class="p-1.5 rounded hover:bg-gray-100 dark:hover:bg-white/5 text-gray-500 dark:text-gray-400" @click="emit('close')">
          <i class="pi pi-times" />
        </button>
      </div>

      <div class="mb-6">
        <label for="protected-group" class="block text-sm font-semibold text-gray-900 dark:text-white mb-1">Groupe protégé</label>
        <div v-if="protectedError" class="text-sm text-error-600 dark:text-error-400 mb-2" role="alert">{{ protectedError }}</div>
        <select
          v-if="protectedLoaded"
          id="protected-group"
          data-test="protected-group"
          :value="protectedId"
          :disabled="protectedSaving"
          aria-describedby="protected-group-help"
          class="text-sm rounded border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-900 text-gray-800 dark:text-gray-200 px-2 py-1"
          @change="changeProtected($event.target as HTMLSelectElement)"
        >
          <option value="">Aucun</option>
          <option v-for="g in groups" :key="g.id" :value="g.id">{{ g.name }} ({{ g.members.length }} {{ g.members.length > 1 ? 'membres' : 'membre' }})</option>
        </select>
        <p id="protected-group-help" class="mt-1 text-xs text-gray-500 dark:text-gray-400">
          Les appels des membres de ce groupe ne sont visibles que par leurs participants et par les membres du groupe.
        </p>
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

    <ConfirmDialog
      :open="pendingGroup !== undefined"
      :title="pendingGroup === null ? 'Retirer la protection' : 'Remplacer le groupe protégé'"
      :message="confirmMessage"
      :confirm-label="pendingGroup === null ? 'Retirer la protection' : 'Remplacer le groupe'"
      @update:open="cancelPending"
      @confirm="confirmPending"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { serverAccessLevelsApi, accessLevelErrorMessage } from '@/api/server-access-levels'
import { userGroupsApi } from '@/api/user-groups'
import ConfirmDialog from '@/components/shared/ConfirmDialog.vue'
import { useAuthStore } from '@/stores/auth'
import { ACCESS_LEVEL_LABELS } from '@/types/server-access-level'
import type { AccessLevel, ServerAccessLevel } from '@/types/server-access-level'
import type { UserGroup } from '@/types/user-group'

const props = defineProps<{ serverId: string; serverName: string }>()
const emit = defineEmits<{ close: [] }>()

const auth = useAuthStore()

const levels = ref<ServerAccessLevel[]>([])
const levelsError = ref('')
const newEmail = ref('')
const newLevel = ref<AccessLevel>('self')

// Protected group: protectedLoaded stays false until the real value is known,
// so a failed load never shows "Aucun" (= no protection) by default.
const groups = ref<UserGroup[]>([])
const protectedId = ref('')
const protectedLoaded = ref(false)
const protectedError = ref('')
const protectedSaving = ref(false)
// undefined = no dialog; null = clearing ("Aucun"); string = replacing by that group.
const pendingGroup = ref<string | null | undefined>(undefined)
const confirmMessage = computed(() => {
  if (pendingGroup.value === null) {
    return "Sans groupe protégé, les appels des membres de ce groupe redeviennent visibles selon le niveau d'accès de chacun. Confirmer ?"
  }
  const old = groups.value.find(g => g.id === protectedId.value)?.name ?? ''
  return `Les appels des membres de l'ancien groupe « ${old} » ne seront plus protégés. Confirmer ?`
})
let protectedEl: HTMLSelectElement | undefined

onMounted(() => {
  loadLevels()
  loadProtected()
})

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

async function loadProtected() {
  try {
    const [list, current] = await Promise.all([userGroupsApi.list(), userGroupsApi.getProtected(props.serverId)])
    if (current !== null && !list.some(g => g.id === current)) {
      throw new Error('Le groupe protégé enregistré est introuvable dans la liste des groupes.')
    }
    groups.value = list
    protectedId.value = current ?? ''
    protectedLoaded.value = true
  } catch (err) {
    protectedLoaded.value = false
    protectedError.value = accessLevelErrorMessage(err)
  }
}

function changeProtected(el: HTMLSelectElement) {
  protectedEl = el
  // Clearing or replacing a stored group widens visibility: ask first.
  if (el.value === '' || protectedId.value !== '') {
    pendingGroup.value = el.value === '' ? null : el.value
    return
  }
  return saveProtected(el.value)
}

async function saveProtected(groupId: string | null) {
  protectedError.value = ''
  protectedSaving.value = true
  try {
    await userGroupsApi.setProtected(props.serverId, groupId)
    protectedId.value = groupId ?? ''
  } catch (err) {
    protectedError.value = accessLevelErrorMessage(err)
  } finally {
    protectedSaving.value = false
  }
  // Failed or not, show the stored value in the select.
  if (protectedEl) protectedEl.value = protectedId.value
}

function cancelPending() {
  pendingGroup.value = undefined
  if (protectedEl) protectedEl.value = protectedId.value
}

async function confirmPending() {
  const target = pendingGroup.value
  pendingGroup.value = undefined
  if (target !== undefined) await saveProtected(target)
}
</script>
