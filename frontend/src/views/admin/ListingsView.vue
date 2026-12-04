<template>
  <AppLayout>
    <div class="space-y-6">
      <!-- Header -->
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 class="text-xl font-bold text-gray-900 dark:text-white">AI 导航收录管理</h1>
          <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">
            管理 AI 导航站收录申请，追踪各来源带来的访问量
          </p>
        </div>
        <div class="flex items-center gap-2">
          <button
            type="button"
            class="btn btn-secondary"
            :disabled="statsLoading"
            @click="loadStats"
          >
            {{ statsLoading ? '刷新中…' : '刷新统计' }}
          </button>
          <button type="button" class="btn btn-primary" @click="openCreateModal">
            + 添加站点
          </button>
        </div>
      </div>

      <!-- Stats cards -->
      <div v-if="stats" class="grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-7">
        <div class="card p-4 text-center">
          <div class="text-2xl font-bold text-gray-900 dark:text-white">{{ stats.total_sites }}</div>
          <div class="mt-1 text-xs text-gray-500 dark:text-gray-400">总站点</div>
        </div>
        <div class="card p-4 text-center">
          <div class="text-2xl font-bold text-yellow-600 dark:text-yellow-400">{{ stats.pending_sites }}</div>
          <div class="mt-1 text-xs text-gray-500 dark:text-gray-400">待提交</div>
        </div>
        <div class="card p-4 text-center">
          <div class="text-2xl font-bold text-blue-600 dark:text-blue-400">{{ stats.submitted_sites }}</div>
          <div class="mt-1 text-xs text-gray-500 dark:text-gray-400">已提交</div>
        </div>
        <div class="card p-4 text-center">
          <div class="text-2xl font-bold text-green-600 dark:text-green-400">{{ stats.approved_sites }}</div>
          <div class="mt-1 text-xs text-gray-500 dark:text-gray-400">已收录</div>
        </div>
        <div class="card p-4 text-center">
          <div class="text-2xl font-bold text-red-600 dark:text-red-400">{{ stats.rejected_sites }}</div>
          <div class="mt-1 text-xs text-gray-500 dark:text-gray-400">已拒绝</div>
        </div>
        <div class="card p-4 text-center">
          <div class="text-2xl font-bold text-purple-600 dark:text-purple-400">{{ stats.total_referrals }}</div>
          <div class="mt-1 text-xs text-gray-500 dark:text-gray-400">总访问</div>
        </div>
        <div class="card p-4 text-center">
          <div class="text-2xl font-bold text-indigo-600 dark:text-indigo-400">{{ stats.unique_referrals }}</div>
          <div class="mt-1 text-xs text-gray-500 dark:text-gray-400">独立访客</div>
        </div>
      </div>

      <!-- Top referrers -->
      <div v-if="stats?.top_sites?.length" class="card p-4">
        <h2 class="mb-3 text-sm font-semibold text-gray-700 dark:text-gray-300">流量来源 TOP 10</h2>
        <div class="space-y-2">
          <div
            v-for="(site, i) in stats.top_sites"
            :key="site.site_id"
            class="flex items-center gap-3"
          >
            <span class="w-5 text-right text-xs text-gray-400">{{ i + 1 }}</span>
            <div class="min-w-0 flex-1">
              <div class="flex items-center justify-between gap-2">
                <span class="truncate text-sm text-gray-700 dark:text-gray-300">{{ site.site_name }}</span>
                <span class="shrink-0 text-sm font-medium tabular-nums text-gray-900 dark:text-white">
                  {{ site.visits.toLocaleString() }}
                </span>
              </div>
              <div class="mt-1 h-1.5 overflow-hidden rounded-full bg-gray-100 dark:bg-dark-700">
                <div
                  class="h-full rounded-full bg-indigo-500"
                  :style="{ width: topBarWidth(site.visits) + '%' }"
                />
              </div>
            </div>
            <code
              v-if="site.ref_code"
              class="shrink-0 rounded bg-gray-100 px-1.5 py-0.5 text-xs text-gray-500 dark:bg-dark-700 dark:text-gray-400"
            >?ref={{ site.ref_code }}</code>
          </div>
        </div>
      </div>

      <!-- Filters -->
      <div class="card p-4">
        <div class="flex flex-wrap items-end gap-3">
          <div>
            <label class="mb-1 block text-xs font-medium text-gray-600 dark:text-gray-400">状态</label>
            <select v-model="filters.status" class="input" @change="reload">
              <option value="">全部</option>
              <option value="pending">待提交</option>
              <option value="submitted">已提交</option>
              <option value="approved">已收录</option>
              <option value="rejected">已拒绝</option>
            </select>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-gray-600 dark:text-gray-400">分类</label>
            <select v-model="filters.category" class="input" @change="reload">
              <option value="">全部</option>
              <option value="free">免费</option>
              <option value="paid">付费</option>
            </select>
          </div>
          <button type="button" class="btn btn-secondary" @click="resetFilters">重置</button>
        </div>
      </div>

      <!-- Sites table -->
      <div class="card overflow-hidden">
        <div v-if="loading" class="p-8 text-center text-sm text-gray-500">加载中…</div>
        <div v-else-if="error" class="p-8 text-center text-sm text-red-500">{{ error }}</div>
        <div v-else-if="!sites.length" class="p-8 text-center text-sm text-gray-500">
          暂无数据，点击「添加站点」开始录入
        </div>
        <table v-else class="w-full text-sm">
          <thead class="border-b border-gray-200 bg-gray-50 dark:border-dark-600 dark:bg-dark-800">
            <tr>
              <th class="px-4 py-3 text-left font-medium text-gray-500 dark:text-gray-400">站点名称</th>
              <th class="hidden px-4 py-3 text-left font-medium text-gray-500 dark:text-gray-400 md:table-cell">分类</th>
              <th class="px-4 py-3 text-left font-medium text-gray-500 dark:text-gray-400">状态</th>
              <th class="hidden px-4 py-3 text-left font-medium text-gray-500 dark:text-gray-400 lg:table-cell">追踪链</th>
              <th class="hidden px-4 py-3 text-right font-medium text-gray-500 dark:text-gray-400 sm:table-cell">优先级</th>
              <th class="px-4 py-3 text-right font-medium text-gray-500 dark:text-gray-400">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-gray-100 dark:divide-dark-700">
            <tr
              v-for="site in sites"
              :key="site.id"
              class="hover:bg-gray-50 dark:hover:bg-dark-800/50"
            >
              <td class="px-4 py-3">
                <div class="font-medium text-gray-900 dark:text-white">{{ site.name }}</div>
                <a
                  :href="site.url"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="text-xs text-indigo-600 hover:underline dark:text-indigo-400"
                >{{ site.url }}</a>
              </td>
              <td class="hidden px-4 py-3 text-gray-500 dark:text-gray-400 md:table-cell">
                {{ categoryLabel(site.category) }}
              </td>
              <td class="px-4 py-3">
                <span :class="statusClass(site.status)" class="rounded-full px-2 py-0.5 text-xs font-medium">
                  {{ statusLabel(site.status) }}
                </span>
              </td>
              <td class="hidden px-4 py-3 lg:table-cell">
                <div v-if="site.ref_code" class="flex items-center gap-2">
                  <code
                    :title="trackLink(site)"
                    class="max-w-[320px] truncate rounded bg-gray-100 px-1.5 py-0.5 text-xs text-gray-600 dark:bg-dark-700 dark:text-gray-300"
                  >{{ trackLink(site) }}</code>
                  <button
                    type="button"
                    class="shrink-0 rounded border border-gray-200 px-2 py-0.5 text-xs text-gray-600 hover:bg-gray-50 dark:border-dark-600 dark:text-gray-300 dark:hover:bg-dark-700"
                    @click="copyTrackLink(site)"
                  >复制</button>
                </div>
                <span v-else class="text-xs text-gray-400">—</span>
              </td>
              <td class="hidden px-4 py-3 text-right tabular-nums text-gray-500 dark:text-gray-400 sm:table-cell">
                {{ site.priority }}
              </td>
              <td class="px-4 py-3">
                <div class="flex items-center justify-end gap-2">
                  <button
                    type="button"
                    class="text-xs text-gray-500 hover:text-gray-700 dark:text-gray-400 dark:hover:text-gray-200"
                    @click="openSubmissions(site)"
                  >提交记录</button>
                  <button
                    type="button"
                    class="text-xs text-indigo-600 hover:text-indigo-800 dark:text-indigo-400 dark:hover:text-indigo-200"
                    @click="openEditModal(site)"
                  >编辑</button>
                  <button
                    type="button"
                    class="text-xs text-red-500 hover:text-red-700 dark:text-red-400 dark:hover:text-red-300"
                    @click="confirmDelete(site)"
                  >删除</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>

        <!-- Pagination -->
        <div v-if="total > pageSize" class="flex items-center justify-between border-t border-gray-200 px-4 py-3 dark:border-dark-600">
          <span class="text-sm text-gray-500 dark:text-gray-400">
            共 {{ total }} 条，第 {{ page }} / {{ totalPages }} 页
          </span>
          <div class="flex gap-2">
            <button
              type="button"
              class="btn btn-secondary"
              :disabled="page <= 1"
              @click="page--; reload()"
            >上一页</button>
            <button
              type="button"
              class="btn btn-secondary"
              :disabled="page >= totalPages"
              @click="page++; reload()"
            >下一页</button>
          </div>
        </div>
      </div>
    </div>

    <!-- Site create/edit modal -->
    <Teleport to="body">
      <div
        v-if="showSiteModal"
        class="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
        @click.self="closeSiteModal"
      >
        <div class="card w-full max-w-lg overflow-y-auto" style="max-height: 90vh">
          <div class="flex items-center justify-between border-b border-gray-200 p-4 dark:border-dark-600">
            <h2 class="font-semibold text-gray-900 dark:text-white">
              {{ editingId ? '编辑站点' : '添加站点' }}
            </h2>
            <button type="button" class="text-gray-400 hover:text-gray-600" @click="closeSiteModal">✕</button>
          </div>
          <form class="space-y-4 p-4" @submit.prevent="saveSite">
            <div>
              <label class="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">站点名称 <span class="text-red-500">*</span></label>
              <input v-model="form.name" type="text" class="input w-full" required placeholder="例：TOOLIFY.AI" />
            </div>
            <div>
              <label class="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">站点 URL <span class="text-red-500">*</span></label>
              <input v-model="form.url" type="url" class="input w-full" required placeholder="https://example.com" />
            </div>
            <div>
              <label class="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">提交页 URL</label>
              <input v-model="form.submit_url" type="url" class="input w-full" placeholder="https://example.com/submit" />
            </div>
            <div class="grid grid-cols-2 gap-4">
              <div>
                <label class="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">分类</label>
                <select v-model="form.category" class="input w-full">
                  <option value="free">免费</option>
                  <option value="paid">付费</option>
                </select>
              </div>
              <div>
                <label class="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">状态</label>
                <select v-model="form.status" class="input w-full">
                  <option value="pending">待提交</option>
                  <option value="submitted">已提交</option>
                  <option value="approved">已收录</option>
                  <option value="rejected">已拒绝</option>
                </select>
              </div>
            </div>
            <div class="grid grid-cols-2 gap-4">
              <div>
                <label class="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">追踪码 (ref_code)</label>
                <input v-model="form.ref_code" type="text" class="input w-full" placeholder="例：toolify" />
              </div>
              <div>
                <label class="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">优先级</label>
                <input v-model.number="form.priority" type="number" class="input w-full" min="0" />
              </div>
            </div>
            <div>
              <label class="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">备注</label>
              <textarea v-model="form.notes" rows="2" class="input w-full" placeholder="可选备注信息" />
            </div>
            <div v-if="formError" class="text-sm text-red-500">{{ formError }}</div>
            <div class="flex justify-end gap-2 pt-2">
              <button type="button" class="btn btn-secondary" @click="closeSiteModal">取消</button>
              <button type="submit" class="btn btn-primary" :disabled="saving">
                {{ saving ? '保存中…' : '保存' }}
              </button>
            </div>
          </form>
        </div>
      </div>
    </Teleport>

    <!-- Submissions modal -->
    <Teleport to="body">
      <div
        v-if="showSubmissionsModal"
        class="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
        @click.self="showSubmissionsModal = false"
      >
        <div class="card w-full max-w-2xl overflow-y-auto" style="max-height: 85vh">
          <div class="flex items-center justify-between border-b border-gray-200 p-4 dark:border-dark-600">
            <h2 class="font-semibold text-gray-900 dark:text-white">
              提交记录 — {{ selectedSite?.name }}
            </h2>
            <button type="button" class="text-gray-400 hover:text-gray-600" @click="showSubmissionsModal = false">✕</button>
          </div>
          <div class="p-4">
            <!-- Add submission form -->
            <details class="mb-4">
              <summary class="cursor-pointer text-sm font-medium text-indigo-600 hover:text-indigo-800 dark:text-indigo-400">
                + 记录新提交
              </summary>
              <form class="mt-3 space-y-3" @submit.prevent="saveSubmission">
                <div class="grid grid-cols-2 gap-3">
                  <div>
                    <label class="mb-1 block text-xs font-medium text-gray-600 dark:text-gray-400">提交时间</label>
                    <input v-model="subForm.submit_time" type="datetime-local" class="input w-full text-sm" required />
                  </div>
                  <div>
                    <label class="mb-1 block text-xs font-medium text-gray-600 dark:text-gray-400">结果</label>
                    <select v-model="subForm.result" class="input w-full text-sm">
                      <option value="waiting">等待中</option>
                      <option value="success">成功</option>
                      <option value="failed">失败</option>
                    </select>
                  </div>
                  <div>
                    <label class="mb-1 block text-xs font-medium text-gray-600 dark:text-gray-400">提交方式</label>
                    <input v-model="subForm.submission_method" type="text" class="input w-full text-sm" placeholder="表单/邮件/API" />
                  </div>
                  <div>
                    <label class="mb-1 block text-xs font-medium text-gray-600 dark:text-gray-400">提交人</label>
                    <input v-model="subForm.submitter" type="text" class="input w-full text-sm" />
                  </div>
                </div>
                <div>
                  <label class="mb-1 block text-xs font-medium text-gray-600 dark:text-gray-400">备注/回复</label>
                  <textarea v-model="subForm.response_text" rows="2" class="input w-full text-sm" />
                </div>
                <div class="flex justify-end">
                  <button type="submit" class="btn btn-primary text-sm" :disabled="savingSub">
                    {{ savingSub ? '保存中…' : '记录提交' }}
                  </button>
                </div>
              </form>
            </details>

            <!-- Submissions list -->
            <div v-if="submissionsLoading" class="py-4 text-center text-sm text-gray-500">加载中…</div>
            <div v-else-if="!submissions.length" class="py-4 text-center text-sm text-gray-500">暂无提交记录</div>
            <table v-else class="w-full text-sm">
              <thead class="border-b border-gray-200 dark:border-dark-600">
                <tr>
                  <th class="pb-2 text-left text-xs font-medium text-gray-500">时间</th>
                  <th class="pb-2 text-left text-xs font-medium text-gray-500">方式</th>
                  <th class="pb-2 text-left text-xs font-medium text-gray-500">结果</th>
                  <th class="pb-2 text-left text-xs font-medium text-gray-500">备注</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-gray-100 dark:divide-dark-700">
                <tr v-for="sub in submissions" :key="sub.id">
                  <td class="py-2 pr-3 text-xs text-gray-600 dark:text-gray-300 whitespace-nowrap">
                    {{ formatDate(sub.submit_time) }}
                  </td>
                  <td class="py-2 pr-3 text-xs text-gray-500">{{ sub.submission_method || '—' }}</td>
                  <td class="py-2 pr-3">
                    <span :class="subResultClass(sub.result)" class="rounded-full px-2 py-0.5 text-xs font-medium">
                      {{ subResultLabel(sub.result) }}
                    </span>
                  </td>
                  <td class="py-2 text-xs text-gray-500 max-w-xs truncate">{{ sub.response_text || '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- Delete confirm modal -->
    <Teleport to="body">
      <div
        v-if="showDeleteModal"
        class="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
        @click.self="showDeleteModal = false"
      >
        <div class="card w-full max-w-sm p-6 text-center">
          <div class="mb-3 text-lg font-semibold text-gray-900 dark:text-white">确认删除</div>
          <p class="mb-6 text-sm text-gray-500 dark:text-gray-400">
            删除「{{ deletingName }}」及其所有提交和访问记录，此操作不可撤销。
          </p>
          <div class="flex justify-center gap-3">
            <button type="button" class="btn btn-secondary" @click="showDeleteModal = false">取消</button>
            <button type="button" class="btn btn-danger" :disabled="deleting" @click="doDelete">
              {{ deleting ? '删除中…' : '确认删除' }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>
  </AppLayout>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import AppLayout from '@/components/layout/AppLayout.vue'
import { useClipboard } from '@/composables/useClipboard'
import {
  listSites,
  createSite,
  updateSite,
  deleteSite,
  getStats,
  getSubmissions,
  createSubmission,
  type ListingSite,
  type ListingSubmission,
  type StatsResponse,
} from '@/api/admin/listings'

// --- Track link ---
const { copyToClipboard } = useClipboard()

function trackLink(site: ListingSite): string {
  const params = new URLSearchParams({
    ref: site.ref_code,
    utm_source: site.ref_code,
    utm_medium: site.category || 'free',
  })
  return `${window.location.origin}/login?${params.toString()}`
}

function copyTrackLink(site: ListingSite) {
  copyToClipboard(trackLink(site), '追踪链已复制')
}

// --- Stats ---
const stats = ref<StatsResponse | null>(null)
const statsLoading = ref(false)

async function loadStats() {
  statsLoading.value = true
  try {
    stats.value = await getStats()
  } finally {
    statsLoading.value = false
  }
}

function topBarWidth(visits: number): number {
  const max = stats.value?.top_sites?.[0]?.visits ?? 1
  return max > 0 ? Math.round((visits / max) * 100) : 0
}

// --- Sites list ---
const sites = ref<ListingSite[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = 20
const loading = ref(false)
const error = ref('')
const filters = ref({ status: '', category: '' })
const totalPages = computed(() => Math.ceil(total.value / pageSize))

async function reload() {
  loading.value = true
  error.value = ''
  try {
    const res = await listSites({
      page: page.value,
      page_size: pageSize,
      status: filters.value.status || undefined,
      category: filters.value.category || undefined,
    })
    sites.value = res.sites ?? []
    total.value = res.total ?? 0
  } catch (e: unknown) {
    error.value = e instanceof Error ? e.message : '加载失败'
  } finally {
    loading.value = false
  }
}

function resetFilters() {
  filters.value = { status: '', category: '' }
  page.value = 1
  reload()
}

// --- Create / edit modal ---
const showSiteModal = ref(false)
const editingId = ref<number | null>(null)
const saving = ref(false)
const formError = ref('')

const emptyForm = () => ({
  name: '',
  url: '',
  submit_url: '',
  category: 'free',
  status: 'pending',
  ref_code: '',
  priority: 0,
  notes: '',
})
const form = ref(emptyForm())

function openCreateModal() {
  editingId.value = null
  form.value = emptyForm()
  formError.value = ''
  showSiteModal.value = true
}

function openEditModal(site: ListingSite) {
  editingId.value = site.id
  form.value = {
    name: site.name,
    url: site.url,
    submit_url: site.submit_url,
    category: site.category,
    status: site.status,
    ref_code: site.ref_code,
    priority: site.priority,
    notes: site.notes,
  }
  formError.value = ''
  showSiteModal.value = true
}

function closeSiteModal() {
  showSiteModal.value = false
}

async function saveSite() {
  saving.value = true
  formError.value = ''
  try {
    if (editingId.value) {
      await updateSite(editingId.value, form.value)
    } else {
      await createSite(form.value)
    }
    closeSiteModal()
    reload()
    loadStats()
  } catch (e: unknown) {
    formError.value = e instanceof Error ? e.message : '保存失败'
  } finally {
    saving.value = false
  }
}

// --- Delete ---
const showDeleteModal = ref(false)
const deletingId = ref<number | null>(null)
const deletingName = ref('')
const deleting = ref(false)

function confirmDelete(site: ListingSite) {
  deletingId.value = site.id
  deletingName.value = site.name
  showDeleteModal.value = true
}

async function doDelete() {
  if (!deletingId.value) return
  deleting.value = true
  try {
    await deleteSite(deletingId.value)
    showDeleteModal.value = false
    reload()
    loadStats()
  } finally {
    deleting.value = false
  }
}

// --- Submissions modal ---
const showSubmissionsModal = ref(false)
const selectedSite = ref<ListingSite | null>(null)
const submissions = ref<ListingSubmission[]>([])
const submissionsLoading = ref(false)
const savingSub = ref(false)

const emptySubForm = () => ({
  submit_time: new Date().toISOString().slice(0, 16),
  result: 'waiting',
  submission_method: '',
  submitter: '',
  response_text: '',
  screenshot_url: '',
})
const subForm = ref(emptySubForm())

async function openSubmissions(site: ListingSite) {
  selectedSite.value = site
  subForm.value = emptySubForm()
  showSubmissionsModal.value = true
  submissionsLoading.value = true
  try {
    submissions.value = await getSubmissions(site.id)
  } finally {
    submissionsLoading.value = false
  }
}

async function saveSubmission() {
  if (!selectedSite.value) return
  savingSub.value = true
  try {
    const payload = {
      ...subForm.value,
      submit_time: new Date(subForm.value.submit_time).toISOString(),
    }
    const sub = await createSubmission(selectedSite.value.id, payload)
    submissions.value.unshift(sub)
    subForm.value = emptySubForm()
  } finally {
    savingSub.value = false
  }
}

// --- Helpers ---
function formatDate(s: string) {
  return new Date(s).toLocaleString('zh-CN', { hour12: false })
}

function statusLabel(s: string) {
  return { pending: '待提交', submitted: '已提交', approved: '已收录', rejected: '已拒绝' }[s] ?? s
}

function statusClass(s: string) {
  return {
    pending: 'bg-yellow-100 text-yellow-700 dark:bg-yellow-900/30 dark:text-yellow-400',
    submitted: 'bg-blue-100 text-blue-700 dark:bg-blue-900/30 dark:text-blue-400',
    approved: 'bg-green-100 text-green-700 dark:bg-green-900/30 dark:text-green-400',
    rejected: 'bg-red-100 text-red-700 dark:bg-red-900/30 dark:text-red-400',
  }[s] ?? 'bg-gray-100 text-gray-600'
}

function categoryLabel(c: string) {
  return { free: '免费', paid: '付费' }[c] ?? c
}

function subResultLabel(r: string) {
  return { waiting: '等待中', success: '成功', failed: '失败' }[r] ?? r
}

function subResultClass(r: string) {
  return {
    waiting: 'bg-gray-100 text-gray-600 dark:bg-dark-700 dark:text-gray-400',
    success: 'bg-green-100 text-green-700 dark:bg-green-900/30 dark:text-green-400',
    failed: 'bg-red-100 text-red-700 dark:bg-red-900/30 dark:text-red-400',
  }[r] ?? 'bg-gray-100 text-gray-600'
}

onMounted(() => {
  reload()
  loadStats()
})
</script>
