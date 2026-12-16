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
        <h3 class="text-sm font-semibold text-gray-900 dark:text-white mb-1">Priorité des groupes</h3>
        <p id="group-order-help" class="mb-2 text-xs text-gray-500 dark:text-gray-400">
          Le rang 1 est le plus haut. Plusieurs groupes peuvent avoir le même rang. Un groupe sans rang n'est pas classé.
          Les appels d'une personne d'un rang plus haut ne sont visibles que par leurs participants.
        </p>
        <div v-if="orderError" class="text-sm text-error-600 dark:text-error-400 mb-2" role="alert">{{ orderError }}</div>
        <!-- Always in the page, only its text changes: screen readers announce text changes, not new elements. -->
        <div class="text-sm text-success-600 dark:text-success-400 mb-2 empty:mb-0" role="status">{{ orderSaved ? 'Priorité des groupes enregistrée.' : '' }}</div>
        <template v-if="orderLoaded">
          <table class="w-full text-sm mb-3" aria-describedby="group-order-help">
            <thead>
              <tr class="text-left text-xs text-gray-500 dark:text-gray-400">
                <th scope="col" class="font-medium py-1 pr-2">Groupe</th>
                <th scope="col" class="font-medium py-1 pr-2">Membres</th>
                <th scope="col" class="font-medium py-1 pr-2">Rang</th>
                <th scope="col" class="font-medium py-1 pr-2">Niveau</th>
                <th scope="col" class="py-1"><span class="sr-only">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in orderRows" :key="row.id" class="border-t border-gray-100 dark:border-gray-800">
                <td class="py-1 pr-2 text-gray-800 dark:text-gray-200" :class="{ italic: row.members === null }">{{ row.name }}</td>
                <td class="py-1 pr-2 text-gray-800 dark:text-gray-200">{{ row.members ?? '' }}</td>
                <td class="py-1 pr-2">
                  <input
                    v-model.trim="row.rank"
                    :data-test="`rank-${row.id}`"
                    :aria-label="`Rang de ${row.name}`"
                    inputmode="numeric"
                    class="w-16 text-sm rounded border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-900 text-gray-800 dark:text-gray-200 px-2 py-1"
                  />
                </td>
                <td class="py-1 pr-2">
                  <select
                    v-model="row.level"
                    :data-test="`level-${row.id}`"
                    :aria-label="`Niveau de ${row.name}`"
                    :disabled="row.rank === ''"
                    class="text-sm rounded border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-900 text-gray-800 dark:text-gray-200 px-2 py-1 disabled:opacity-50"
                  >
                    <option v-for="(label, value) in ACCESS_LEVEL_LABELS" :key="value" :value="value">{{ label }}</option>
                  </select>
                </td>
                <td class="py-1 text-right">
                  <button
                    v-if="row.members === null"
                    :data-test="`remove-${row.id}`"
                    :aria-label="`Retirer ${row.name}`"
                    title="Retirer"
                    class="p-1 rounded hover:bg-gray-200 dark:hover:bg-gray-700 text-gray-500 dark:text-gray-400 text-xs"
                    @click="removeOrderRow(row.id)"
                  >
                    <i class="pi pi-trash" />
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
          <button
            data-test="save-order"
            :disabled="orderSaving"
            class="text-sm px-3 py-1 rounded bg-brand-500 hover:bg-brand-600 text-white disabled:opacity-50"
            @click="saveOrder"
          >Enregistrer</button>
        </template>
      </div>

      <div data-test="user-levels">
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
      :open="pendingOrder !== undefined"
      title="Modifier la priorité des groupes"
      message="Retirer un groupe de l'ordre ou changer son rang modifie qui voit quels appels. Confirmer ?"
      confirm-label="Confirmer"
      @update:open="pendingOrder = undefined"
      @confirm="confirmPending"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, watch, onMounted } from 'vue'
import { serverAccessLevelsApi, accessLevelErrorMessage } from '@/api/server-access-levels'
import { serverGroupLevelsApi } from '@/api/server-group-levels'
import type { GroupLevel } from '@/api/server-group-levels'
import ConfirmDialog from '@/components/shared/ConfirmDialog.vue'
import { useAuthStore } from '@/stores/auth'
import { ApiError } from '@/types/api'
import { ACCESS_LEVEL_LABELS } from '@/types/server-access-level'
import type { AccessLevel, ServerAccessLevel } from '@/types/server-access-level'

const props = defineProps<{ serverId: string; serverName: string }>()
const emit = defineEmits<{ close: [] }>()

const auth = useAuthStore()

const levels = ref<ServerAccessLevel[]>([])
const levelsError = ref('')
const newEmail = ref('')
const newLevel = ref<AccessLevel>('self')

// Order of the groups: orderLoaded stays false until the real order is known,
// so a failed load never shows an empty order that a save would then write.
interface OrderRow { id: string; name: string; members: number | null; rank: string; level: AccessLevel }
const orderRows = ref<OrderRow[]>([])
let storedOrder: GroupLevel[] = []
const orderLoaded = ref(false)
const orderError = ref('')
const orderSaved = ref(false)
const orderSaving = ref(false)
// undefined = no dialog; else the validated order waiting for confirmation.
const pendingOrder = ref<GroupLevel[] | undefined>(undefined)

watch(orderRows, () => { orderSaved.value = false }, { deep: true })

onMounted(() => {
  loadLevels()
  loadOrder()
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

async function loadOrder() {
  try {
    const { groups, levels } = await serverGroupLevelsApi.list(props.serverId)
    const stored = new Map(levels.map(l => [l.group_id, l]))
    const known = new Set(groups.map(g => g.id))
    orderRows.value = [
      ...groups.map(g => ({
        id: g.id,
        name: g.name,
        members: g.member_count,
        rank: String(stored.get(g.id)?.rank ?? ''),
        level: stored.get(g.id)?.level ?? 'self',
      })),
      // A configured group that no longer exists stays visible until an admin removes it.
      ...levels
        .filter(l => !known.has(l.group_id))
        .map(l => ({ id: l.group_id, name: `Groupe supprimé (${l.group_id.slice(0, 8)})`, members: null, rank: String(l.rank), level: l.level })),
    ]
    storedOrder = levels
    orderLoaded.value = true
  } catch (err) {
    orderLoaded.value = false
    orderError.value = orderErrorMessage(err)
  }
}

// French text for the errors an admin can act on; the backend text is English and carries UUIDs.
function orderErrorMessage(err: unknown): string {
  if (err instanceof ApiError && err.status === 502) {
    return "L'annuaire account-service est indisponible. Réessayez plus tard."
  }
  if (err instanceof ApiError && err.status === 404 && orderLoaded.value) {
    return orderRows.value.some(r => r.members === null)
      ? "Un groupe de la liste n'existe plus dans account-service. Cliquez sur « Retirer » sur la ligne « Groupe supprimé », puis enregistrez."
      : "Un groupe ou le serveur n'existe plus. Fermez la fenêtre et rouvrez-la."
  }
  return accessLevelErrorMessage(err)
}

function removeOrderRow(id: string) {
  orderRows.value = orderRows.value.filter(r => r.id !== id)
}

// The API refuses a rank above the int32 maximum.
const MAX_RANK = 2147483647

function isRank(text: string): boolean {
  return /^\d+$/.test(text) && Number(text) >= 1 && Number(text) <= MAX_RANK
}

function saveOrder() {
  orderError.value = ''
  orderSaved.value = false
  const ranked = orderRows.value.filter(r => r.rank !== '')
  if (!ranked.every(r => isRank(r.rank))) {
    orderError.value = 'Le rang doit être un nombre entier compris entre 1 et 2147483647.'
    return
  }
  const levels = ranked.map(r => ({ group_id: r.id, rank: Number(r.rank), level: r.level }))
  // Removing a stored ranked group or moving it changes who sees what: ask first.
  if (storedOrder.some(s => levels.find(l => l.group_id === s.group_id)?.rank !== s.rank)) {
    pendingOrder.value = levels
    return
  }
  return commitOrder(levels)
}

async function commitOrder(levels: GroupLevel[]) {
  orderSaving.value = true
  try {
    await serverGroupLevelsApi.set(props.serverId, levels)
    storedOrder = levels
    orderSaved.value = true
  } catch (err) {
    orderError.value = orderErrorMessage(err)
  } finally {
    orderSaving.value = false
  }
}

async function confirmPending() {
  const levels = pendingOrder.value
  pendingOrder.value = undefined
  if (levels) await commitOrder(levels)
}
</script>
