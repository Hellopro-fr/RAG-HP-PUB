<template>
  <div>
    <PageBreadcrumb page-title="Groupes" />

    <p class="mb-6 text-sm text-gray-600 dark:text-gray-400">
      Un groupe est une appartenance, pas un droit : il ne donne aucun accès. Il sert à protéger les appels
      de ses membres sur un serveur (voir « Accès » d'un serveur Leexi).
    </p>

    <div v-if="error" class="mb-4 text-sm text-error-600 dark:text-error-400" role="alert">{{ error }}</div>

    <form data-test="new-group" class="mb-6 flex items-center gap-2" @submit.prevent="createGroup">
      <input
        v-model="newName"
        type="text"
        required
        maxlength="100"
        placeholder="Nouveau groupe"
        aria-label="Nouveau groupe"
        class="h-11 w-72 rounded-lg border border-gray-300 bg-transparent px-4 py-2.5 text-sm text-gray-800 placeholder:text-gray-400 dark:border-gray-700 dark:bg-gray-900 dark:text-white/90"
      />
      <button type="submit" class="px-4 py-2 text-sm font-medium text-white bg-brand-500 rounded-md hover:bg-brand-600">
        Nouveau groupe
      </button>
    </form>

    <div v-if="loading" class="text-center py-12">
      <i class="pi pi-spinner pi-spin text-2xl text-brand-500" />
    </div>

    <div
      v-else-if="groups.length === 0 && !error"
      class="rounded-lg border border-dashed border-gray-300 bg-white py-12 text-center text-gray-500 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-400"
    >
      Aucun groupe.
    </div>

    <div v-else class="space-y-4">
      <section
        v-for="g in groups"
        :key="g.id"
        class="rounded-lg border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-900"
      >
        <div class="flex items-center justify-between gap-2 mb-3">
          <form v-if="renamingId === g.id" data-test="rename-form" class="flex items-center gap-2" @submit.prevent="renameGroup(g)">
            <input
              v-model="renameValue"
              data-test="rename"
              type="text"
              required
              maxlength="100"
              aria-label="Nom du groupe"
              class="text-sm rounded border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-900 text-gray-800 dark:text-gray-200 px-2 py-1"
            />
            <button type="submit" class="text-sm px-3 py-1 rounded bg-brand-500 hover:bg-brand-600 text-white">Enregistrer</button>
            <button type="button" class="text-sm px-3 py-1 text-gray-600 dark:text-gray-300" @click="renamingId = ''">Annuler</button>
          </form>
          <h2 v-else class="text-base font-semibold text-gray-900 dark:text-white">{{ g.name }}</h2>
          <div class="flex items-center gap-1">
            <button
              title="Renommer"
              aria-label="Renommer"
              class="p-1.5 rounded hover:bg-gray-100 dark:hover:bg-white/5 text-gray-500 dark:text-gray-400"
              @click="startRename(g)"
            >
              <i class="pi pi-pencil" />
            </button>
            <button
              title="Supprimer le groupe"
              aria-label="Supprimer le groupe"
              class="p-1.5 rounded hover:bg-gray-100 dark:hover:bg-white/5 text-gray-500 dark:text-gray-400"
              @click="pendingDelete = g"
            >
              <i class="pi pi-trash" />
            </button>
          </div>
        </div>

        <h3 class="text-sm font-semibold text-gray-900 dark:text-white mb-2">Membres</h3>
        <div v-if="g.members.length === 0" class="text-sm text-gray-500 dark:text-gray-400 mb-2">Aucun membre</div>
        <ul v-else class="space-y-1 mb-3">
          <li
            v-for="email in g.members"
            :key="email"
            class="flex items-center justify-between gap-2 p-2 rounded border border-gray-100 dark:border-gray-800 bg-gray-50 dark:bg-gray-800"
          >
            <span class="text-sm text-gray-800 dark:text-gray-200 truncate">
              {{ email }}
              <span v-if="isSelf(email)" class="text-xs text-gray-500 dark:text-gray-400">(vous)</span>
            </span>
            <button
              v-if="!isSelf(email)"
              :title="`Retirer ${email}`"
              :aria-label="`Retirer ${email}`"
              class="p-1 rounded hover:bg-gray-200 dark:hover:bg-gray-700 text-gray-500 dark:text-gray-400 text-xs"
              @click="removeMember(g, email)"
            >
              <i class="pi pi-trash" />
            </button>
          </li>
        </ul>
        <form :data-test="`add-member-${g.id}`" class="flex items-center gap-2" @submit.prevent="addMember(g)">
          <input
            v-model="memberInputs[g.id]"
            :data-test="`member-${g.id}`"
            type="email"
            required
            placeholder="email@exemple.fr"
            aria-label="Ajouter un membre"
            class="flex-1 text-sm rounded border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-900 text-gray-800 dark:text-gray-200 px-2 py-1"
          />
          <button type="submit" class="text-sm px-3 py-1 rounded bg-brand-500 hover:bg-brand-600 text-white">Ajouter un membre</button>
        </form>
      </section>
    </div>

    <ConfirmDialog
      :open="!!pendingDelete"
      title="Supprimer le groupe"
      :message="`Supprimer le groupe « ${pendingDelete?.name ?? ''} » ? Ses membres perdent cette appartenance : les appels qu'il protégeait peuvent devenir visibles à d'autres. Action irréversible.`"
      confirm-label="Supprimer"
      @update:open="pendingDelete = undefined"
      @confirm="confirmDelete"
    />
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { userGroupsApi } from '@/api/user-groups'
import { accessLevelErrorMessage } from '@/api/server-access-levels'
import { useAuthStore } from '@/stores/auth'
import PageBreadcrumb from '@/components/common/PageBreadcrumb.vue'
import ConfirmDialog from '@/components/shared/ConfirmDialog.vue'
import type { UserGroup } from '@/types/user-group'

const auth = useAuthStore()

const groups = ref<UserGroup[]>([])
// Spinner on the first load only: later refreshes keep the list mounted (keeps keyboard focus).
const loading = ref(true)
const error = ref('')
const newName = ref('')
const renamingId = ref('')
const renameValue = ref('')
const memberInputs = reactive<Record<string, string>>({})
const pendingDelete = ref<UserGroup | undefined>(undefined)

onMounted(load)

// The backend answers 403 on the caller's own email; hide the button up front.
function isSelf(email: string): boolean {
  return email.toLowerCase() === (auth.user?.email ?? '').toLowerCase()
}

async function load() {
  try {
    groups.value = await userGroupsApi.list()
  } catch (err) {
    error.value = accessLevelErrorMessage(err)
  } finally {
    loading.value = false
  }
}

// Reload on failure too so the screen shows the stored state, not the attempted one.
async function mutate(action: () => Promise<unknown>): Promise<boolean> {
  error.value = ''
  let ok = true
  try {
    await action()
  } catch (err) {
    ok = false
    error.value = accessLevelErrorMessage(err)
  }
  const failed = error.value
  await load()
  if (failed) error.value = failed
  return ok
}

async function createGroup() {
  if (await mutate(() => userGroupsApi.create(newName.value.trim()))) newName.value = ''
}

function startRename(g: UserGroup) {
  renamingId.value = g.id
  renameValue.value = g.name
}

async function renameGroup(g: UserGroup) {
  if (await mutate(() => userGroupsApi.rename(g.id, renameValue.value.trim()))) renamingId.value = ''
}

async function confirmDelete() {
  const g = pendingDelete.value
  pendingDelete.value = undefined
  if (g) await mutate(() => userGroupsApi.remove(g.id))
}

async function addMember(g: UserGroup) {
  if (await mutate(() => userGroupsApi.addMember(g.id, (memberInputs[g.id] ?? '').trim()))) memberInputs[g.id] = ''
}

function removeMember(g: UserGroup, email: string) {
  return mutate(() => userGroupsApi.removeMember(g.id, email))
}
</script>
