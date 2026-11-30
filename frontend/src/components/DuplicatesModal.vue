<script setup>
/**
 * DuplicatesModal - Review duplicate models (same xxh128 hash) and keep one.
 *
 * Each group shows all copies; "Keep this" deletes the others in the group.
 * Built on GET /api/models/duplicates (paginated) + bulk delete.
 */
import { ref, watch } from 'vue';
import { apiFindDuplicates, apiFindNearDuplicates, apiBulkDelete } from '../api.js';
import { formatFileSize, formatNumber } from '../search.js';
import { ICONS } from '../icons.js';
import AppDialog from './AppDialog.vue';

const props = defineProps({
    show: { type: Boolean, default: false },
    // Parent-owned confirm dialog: (opts) => Promise<boolean>
    confirmFn: { type: Function, required: true },
});
const emit = defineEmits(['close', 'changed']);

const mode = ref('exact'); // 'exact' | 'near'
const groups = ref([]);
const totalGroups = ref(0);
const loading = ref(false);
const loadError = ref(false);
const offset = ref(0);
const limit = 25;
const busyKey = ref(null);

function groupKey(group) {
    return group.file_hash || `${group.vertex_count}-${group.face_count}`;
}

async function load() {
    loading.value = true;
    loadError.value = false;
    try {
        if (mode.value === 'near') {
            const data = await apiFindNearDuplicates(limit, offset.value);
            groups.value = data.near_duplicate_groups || [];
            totalGroups.value = data.total_groups || 0;
        } else {
            const data = await apiFindDuplicates(limit, offset.value);
            groups.value = data.duplicate_groups || [];
            totalGroups.value = data.total_groups || 0;
        }
    } catch {
        // An empty list here would claim "No duplicates", which is not
        // what happened.
        groups.value = [];
        loadError.value = true;
    } finally {
        loading.value = false;
    }
}

function setMode(m) {
    if (mode.value === m) return;
    mode.value = m;
    offset.value = 0;
    load();
}

watch(() => props.show, (v) => {
    if (v) {
        mode.value = 'exact';
        offset.value = 0;
        load();
    }
});

function thumbUrl(model) {
    if (model.thumbnail_path) return `/thumbnails/${model.thumbnail_path}`;
    return `/api/models/${model.id}/thumbnail`;
}

async function keepOne(group, keepId) {
    const toDelete = group.models.filter((m) => m.id !== keepId).map((m) => m.id);
    if (!toDelete.length) return;
    const keepName = group.models.find((m) => m.id === keepId)?.name;
    const noun = group.file_hash ? 'cop' : 'variant';
    const plural = toDelete.length === 1 ? (group.file_hash ? 'y' : '') : (group.file_hash ? 'ies' : 's');
    const confirmed = await props.confirmFn({
        title: group.file_hash ? 'Delete duplicates' : 'Delete near-duplicates',
        message: `Delete ${toDelete.length} ${noun}${plural}, keeping "${keepName}"?`
            + (group.file_hash ? '' : ' (these have identical geometry but different files.)'),
        action: 'Delete',
        danger: true,
    });
    if (!confirmed) return;
    busyKey.value = groupKey(group);
    try {
        await apiBulkDelete(toDelete);
        emit('changed');
        await load();
    } finally {
        busyKey.value = null;
    }
}

function nextPage() {
    if (offset.value + limit < totalGroups.value) {
        offset.value += limit;
        load();
    }
}
function prevPage() {
    if (offset.value > 0) {
        offset.value = Math.max(0, offset.value - limit);
        load();
    }
}
</script>

<template>
    <AppDialog :show="show" title="Duplicate review" size="lg" full-height-mobile @close="emit('close')">
        <template #headerExtra>
            <div class="dup-mode-toggle" role="tablist" aria-label="Duplicate type">
                <button class="dup-mode-btn" role="tab" :aria-selected="String(mode === 'exact')"
                        :class="{ active: mode === 'exact' }" @click="setMode('exact')">Exact</button>
                <button class="dup-mode-btn" role="tab" :aria-selected="String(mode === 'near')"
                        :class="{ active: mode === 'near' }" @click="setMode('near')">Near</button>
            </div>
        </template>

        <div v-if="loading && !groups.length" class="dup-loading"><div class="spinner spinner-sm"></div></div>

        <div v-else-if="loadError" class="dialog-empty" role="alert">
            <div class="dialog-empty-title">Couldn't check for duplicates</div>
            <p class="dialog-empty-text">The server didn't answer. Check that YASTL is running, then try again.</p>
            <button type="button" class="btn btn-secondary btn-sm" @click="load">Try again</button>
        </div>

        <div v-else-if="!groups.length" class="dialog-empty">
            <div class="dialog-empty-icon" v-html="ICONS.check"></div>
            <div class="dialog-empty-title">No duplicates</div>
            <p class="dialog-empty-text">
                <template v-if="mode === 'near'">No two models share identical geometry with different file content.</template>
                <template v-else>Every model has a unique file hash.</template>
            </p>
        </div>

        <template v-else>
            <p class="dup-count">
                {{ totalGroups }} group{{ totalGroups === 1 ? '' : 's' }}:
                <template v-if="mode === 'near'">same vertex and face count, different file content.</template>
                <template v-else>files with identical content. Keep one copy to delete the rest.</template>
            </p>

            <div v-for="group in groups" :key="groupKey(group)" class="dup-group">
                <div class="dup-group-head">
                    <code v-if="group.file_hash" class="dup-hash">{{ group.file_hash.slice(0, 12) }}</code>
                    <code v-else class="dup-hash">{{ formatNumber(group.vertex_count) }} verts · {{ formatNumber(group.face_count) }} faces</code>
                    <span class="dup-badge">{{ group.count }} {{ mode === 'near' ? 'variants' : 'copies' }}</span>
                </div>
                <div class="dup-copies">
                    <div v-for="model in group.models" :key="model.id" class="dup-copy">
                        <img
                            :src="thumbUrl(model)"
                            class="dup-thumb"
                            alt=""
                            @error="(e) => (e.target.style.visibility = 'hidden')"
                        >
                        <div class="dup-info">
                            <div class="dup-name" :title="model.file_path">{{ model.name }}</div>
                            <div class="dup-meta">
                                {{ model.file_format }} · {{ formatFileSize(model.file_size) }}
                            </div>
                            <div class="dup-path" :title="model.file_path">{{ model.file_path }}</div>
                        </div>
                        <button
                            class="btn btn-secondary dup-keep"
                            :disabled="busyKey === groupKey(group)"
                            @click="keepOne(group, model.id)"
                        >
                            Keep this one
                        </button>
                    </div>
                </div>
            </div>
        </template>

        <template v-if="totalGroups > limit" #footer>
            <button class="btn btn-secondary" :disabled="offset === 0" @click="prevPage">Previous</button>
            <span class="dup-pager-text">{{ offset + 1 }}–{{ Math.min(offset + limit, totalGroups) }} of {{ totalGroups }}</span>
            <button class="btn btn-secondary" :disabled="offset + limit >= totalGroups" @click="nextPage">Next</button>
        </template>
    </AppDialog>
</template>

<style scoped>
.dup-loading { display: flex; justify-content: center; padding: 40px 0; }
.dup-count { color: var(--text-muted); font-size: var(--fs-sm); margin: 0 0 12px; }
.dup-group { border: 1px solid var(--border); border-radius: var(--radius); margin-bottom: 12px; overflow: hidden; }
.dup-group-head { display: flex; align-items: center; gap: 10px; padding: 8px 12px; background: var(--bg-card); }
.dup-hash { font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--info); }
.dup-badge { font-size: var(--fs-xs); padding: 2px 8px; border-radius: 999px; background: var(--warning-dim); color: var(--warning); }
.dup-copies { display: flex; flex-direction: column; }
.dup-copy { display: flex; align-items: center; gap: 12px; padding: 10px 12px; border-top: 1px solid var(--border); }
.dup-thumb { width: 48px; height: 48px; object-fit: contain; border-radius: var(--radius-sm); background: var(--bg-input); flex: none; }
.dup-info { flex: 1; min-width: 0; }
.dup-name { font-weight: 600; font-size: var(--fs-sm); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.dup-meta { font-size: var(--fs-xs); color: var(--text-muted); }
.dup-path { font-size: var(--fs-xs); color: var(--text-muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; opacity: 0.7; }
.dup-keep { flex: none; min-height: 36px; }
.dup-pager-text { font-size: var(--fs-xs); color: var(--text-muted); font-variant-numeric: tabular-nums; margin: 0 auto; }
.dup-mode-toggle { display: inline-flex; border: 1px solid var(--border); border-radius: var(--radius); overflow: hidden; flex: none; }
.dup-mode-btn { background: transparent; color: var(--text-secondary); padding: 0 14px; min-height: 36px; font-size: var(--fs-xs); font-weight: 500; }
.dup-mode-btn + .dup-mode-btn { border-left: 1px solid var(--border); }
.dup-mode-btn.active { background: var(--accent-dim); color: var(--accent-hover); }
@media (max-width: 560px) {
    .dup-copy { flex-wrap: wrap; }
    .dup-keep { width: 100%; }
}
</style>
