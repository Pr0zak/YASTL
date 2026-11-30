<script setup>
/**
 * YASTL - Yet Another STL Library
 * Main Vue 3 Application (Vite SFC)
 */
import { ref, reactive, computed, onMounted, nextTick, watch } from 'vue';
import { debounce } from './search.js';
import { ICONS } from './icons.js';
import { useToast } from './composables/useToast.js';
import { useConfirm } from './composables/useConfirm.js';
// useViewer (and all of Three.js) is loaded on demand — see ensureViewer().

/* ---- Child components ---- */
import ConfirmDialog from './components/ConfirmDialog.vue';
import NavBar from './components/NavBar.vue';
import SideBar from './components/SideBar.vue';
import FilterBar from './components/FilterBar.vue';
import ModelGrid from './components/ModelGrid.vue';
import DetailPanel from './components/DetailPanel.vue';
import SettingsModal from './components/SettingsModal.vue';
import StatsModal from './components/StatsModal.vue';
import FilamentModal from './components/FilamentModal.vue';
import QueueModal from './components/QueueModal.vue';
import DuplicatesModal from './components/DuplicatesModal.vue';
import AppDialog from './components/AppDialog.vue';
import ImportModal from './components/ImportModal.vue';
import CollectionModal from './components/CollectionModal.vue';
import SmartCollectionModal from './components/SmartCollectionModal.vue';
import SelectionBar from './components/SelectionBar.vue';
import {
    apiGetModels,
    apiGetModel,
    apiGetModelPlates,
    apiUpdateModel,
    apiDeleteModel,
    apiRenameModelFile,
    apiGetTags,
    apiCleanupTags,
    apiAddTagsToModel,
    apiRemoveTagFromModel,
    apiSuggestTags,
    apiGetCategories,
    apiSearchModels,
    apiTriggerScan,
    apiGetScanStatus,
    apiGetJobs,
    apiCancelScan,
    apiToggleFavorite,
    apiGetFavoritesCount,
    apiGetSavedSearches,
    apiSaveSearch,
    apiDeleteSavedSearch,
    apiGetSystemStatus,
    apiGetStats,
    apiRegenerateThumbnail,
    apiGetRelatedModels,
    apiRestartApp,
    apiToggleCollectionPin,
    apiLogPrint,
    apiUndoPrint,
    apiListPrints,
    apiDeletePrint,
    apiGetPrintInventory,
    apiGetRelatedTags,
    apiGetModelDocs,
    apiBulkAddToCollection,
    apiClearAutoTags,
    apiAiTagModel,
    apiGetVariantCandidates,
    apiLinkVariant,
    apiUnlinkVariant,
    apiListFilaments,
    apiCreateFilament,
    apiUpdateFilament,
    apiDeleteFilament,
    apiGetQueue,
    apiAddToQueue,
    apiUpdateQueueItem,
    apiDeleteQueueItem,
    apiReorderQueue,
} from './api.js';
import { useImport } from './composables/useImport.js';
import { useCollections } from './composables/useCollections.js';
import { useSelection } from './composables/useSelection.js';
import { useSettings } from './composables/useSettings.js';
import { useUpdates } from './composables/useUpdates.js';

/* ---- Toast ---- */
const { toasts, showToast, dismissToast } = useToast();

/* ---- Confirm dialog ---- */
const {
    confirmVisible, confirmTitle, confirmMessage, confirmAction, confirmDanger,
    showConfirm, onConfirm, onCancel,
} = useConfirm();

/* ---- 3D Viewer (lazy-loaded) ----
 * Three.js is ~600 KB — the largest slice of the bundle and only needed
 * once a model detail is opened. The viewer composable is imported
 * dynamically so it splits into its own chunk and never blocks initial
 * page load. viewerLoading stays local so the template is reactive
 * before the module resolves. */
const viewerLoading = ref(false);
// True when every way of showing the model in 3D failed; the panel then
// offers Retry and Download instead of a blank canvas.
const viewerFailed = ref(false);
const viewerProgress = ref(null);   // 0..1 while loading, else null
const viewerDecimated = ref(false); // showing a decimated preview of a big mesh
// Meshes above this face count load as a decimated GLB preview (fast,
// no browser freeze) with an opt-in "Load full resolution" control.
const DECIMATE_FACES = 250000;
let viewer = null;

async function ensureViewer() {
    if (!viewer) {
        const mod = await import('./composables/useViewer.js');
        viewer = mod.useViewer();
    }
    return viewer;
}

const initViewer = (...a) => viewer?.initViewer(...a);
const loadModel = (...a) => viewer?.loadModel(...a);
const resetCamera = (...a) => viewer?.resetCamera(...a);
const setView = (...a) => viewer?.setView(...a);
const setViewerTheme = (...a) => viewer?.setViewerTheme(...a);
const setBedOverlay = (...a) => viewer?.setBedOverlay(...a);
const clearBedOverlay = (...a) => viewer?.clearBedOverlay(...a);
const disposeViewer = (...a) => viewer?.dispose(...a);

// Cross-section clip state (resets each time a model opens)
const viewerClipping = ref(false);
const viewerClipPos = ref(0.55);
function toggleClipping() {
    viewerClipping.value = !viewerClipping.value;
    viewer?.setClipping(viewerClipping.value);
    if (viewerClipping.value) viewer?.setClipPosition(viewerClipPos.value);
}
function onClipPosition(t) {
    viewerClipPos.value = t;
    viewer?.setClipPosition(t);
}
function setViewPreset(preset) { viewer?.setView(preset); }

/**
 * Copy text on an insecure origin, where navigator.clipboard does not exist.
 *
 * Browsers only expose the async clipboard API over HTTPS or on localhost, so
 * on a typical LAN deployment it is simply absent. The old execCommand path
 * still works there, but only from inside a user gesture — which is why the
 * caller must reach it without awaiting anything first.
 */
function copyViaSelection(text) {
    const field = document.createElement('textarea');
    field.value = text;
    field.setAttribute('readonly', '');
    // Off-screen rather than hidden: a display:none element cannot be selected.
    field.style.cssText = 'position:fixed;top:-1000px;left:-1000px;opacity:0';
    document.body.appendChild(field);
    try {
        field.select();
        field.setSelectionRange(0, text.length);
        return document.execCommand('copy');
    } catch {
        return false;
    } finally {
        document.body.removeChild(field);
    }
}

/**
 * Copy a Connect setup value to the clipboard.
 */
async function copyText({ text, label = 'Value' }) {
    if (!text) return;

    const done = (ok) => showToast(
        ok ? `${label} copied` : 'Could not copy — click the field and press Ctrl+C',
        ok ? 'success' : 'warning',
    );

    // No await before this branch: execCommand is only honoured inside the
    // click that triggered it, and awaiting first loses the gesture.
    if (!window.isSecureContext || !navigator.clipboard) {
        done(copyViaSelection(text));
        return;
    }

    try {
        await navigator.clipboard.writeText(text);
        done(true);
    } catch {
        done(copyViaSelection(text));
    }
}

function toastIcon(type) {
    if (type === 'error') return ICONS.warning;
    if (type === 'info') return ICONS.activity;
    return ICONS.check;
}

// 'shaded' | 'wireframe' | 'normals' | 'xray' — diagnostic material swap.
const viewerRenderMode = ref('shaded');
function setViewerRenderMode(mode) {
    viewerRenderMode.value = mode;
    viewer?.setRenderMode(mode);
}

const viewerOrtho = ref(false);
function toggleViewerOrtho() {
    const r = viewer?.toggleOrtho();
    if (r !== undefined) viewerOrtho.value = r;
}

const viewerMeasuring = ref(false);
const viewerMeasuredMm = ref(null);
let measureWatchStop = null;
function toggleMeasuring() {
    viewerMeasuring.value = !viewerMeasuring.value;
    viewer?.setMeasuring(viewerMeasuring.value);
    // Mirror the viewer's reactive measured value into a local ref.
    if (viewer && !measureWatchStop) {
        measureWatchStop = watch(viewer.measuredDistanceMm, (v) => {
            viewerMeasuredMm.value = v;
        });
    }
    if (!viewerMeasuring.value) viewerMeasuredMm.value = null;
}

/* ---- Core reactive state ---- */
const models = ref([]);
const selectedModel = ref(null);
const searchQuery = ref('');
// Semantic (AI) search toggle — 'keyword' or 'semantic' (sends mode=hybrid).
const searchMode = ref(localStorage.getItem('yastl_search_mode') || 'keyword');
function toggleSearchMode() {
    searchMode.value = searchMode.value === 'semantic' ? 'keyword' : 'semantic';
    localStorage.setItem('yastl_search_mode', searchMode.value);
    if (searchQuery.value.trim()) fetchModels();
}
const viewMode = ref('grid');
const gridDensity = ref(localStorage.getItem('yastl_grid_density') || 'comfortable');
function toggleGridDensity() {
    // Cycle comfortable → compact → minimal → comfortable. Unknown/legacy
    // values fall through to 'comfortable' (indexOf -1 → +1 → 0).
    const order = ['comfortable', 'compact', 'minimal'];
    gridDensity.value = order[(order.indexOf(gridDensity.value) + 1) % order.length];
    localStorage.setItem('yastl_grid_density', gridDensity.value);
}
const loading = ref(false);
const showDetail = ref(false);
const allTags = ref([]);
const allCategories = ref([]);
const newTagInput = ref('');
const tagSuggestions = ref([]);
const tagSuggestionsLoading = ref(false);
const relatedModels = ref([]);
const relatedTags = ref([]);
const modelDocs = ref(null);
// Variant pairing picker state
const variantPickerOpen = ref(false);
const variantQuery = ref('');
const variantCandidates = ref([]);
const variantSearching = ref(false);

function fetchRelatedTags(modelId, seq) {
    apiGetRelatedTags(modelId).then(data => {
        if (seq !== undefined && seq !== viewSeq) return;
        relatedTags.value = data.suggestions || [];
    }).catch(() => { relatedTags.value = []; });
}
const sidebarOpen = ref(window.innerWidth > 768);

// Editable field state
const editName = ref('');
const editDesc = ref('');
const editSourceUrl = ref('');
const editLicense = ref('');
const isEditingName = ref(false);
const isEditingDesc = ref(false);
const isEditingSourceUrl = ref(false);
const isEditingLicense = ref(false);

// Detail panel tab state
const detailTab = ref('overview');
const showFileDetails = ref(false);

// Category expansion state (by category id)
const expandedCategories = reactive({});


const filters = reactive({
    format: '',
    tags: [],
    tagMatch: 'and',
    categories: [],
    // Ids for the same selection. Names are not unique — this library has 42
    // duplicated category names — so the API filters on these and treats the
    // names above as the legacy path.
    categoryIds: [],
    library_id: null,
    favoritesOnly: false,
    duplicatesOnly: false,
    collection: null,
    zipPath: null,
    sortBy: 'updated_at',
    sortOrder: 'desc',
});

const PAGE_SIZE_OPTIONS = [25, 50, 100, 200];
const savedPageSize = parseInt(localStorage.getItem('yastl_page_size')) || 50;

const pagination = reactive({
    limit: PAGE_SIZE_OPTIONS.includes(savedPageSize) ? savedPageSize : 50,
    offset: 0,
    total: 0,
    // Files behind `total` once multi-model zips are grouped into one card.
    totalFiles: 0,
});

const scanStatus = reactive({
    scanning: false,
    total_files: 0,
    processed_files: 0,
});

let scanPollTimer = null;

// Favorites count
const favoritesCount = ref(0);

// Saved searches
const savedSearches = ref([]);
const showSaveSearchModal = ref(false);
const saveSearchName = ref('');

// Stats dashboard
const showStats = ref(false);
const showDuplicates = ref(false);
function openDuplicatesReview() { showDuplicates.value = true; }
async function onDuplicatesChanged() {
    await fetchModels();
    await fetchFavoritesCount();
}
const statsData = ref(null);
// Format facet counts. The sidebar used to hardcode eleven formats, five of
// which match nothing in this library; these come from the real histogram.
const formatCounts = ref([]);
const duplicateGroups = ref(0);

/** What an unfiltered view returns, for "All models" and the "of N" beside a
 *  filtered count. Not the raw model count: the grid groups zip archives into
 *  one card, so summing the format histogram reported 2,444 where the grid
 *  showed 1,241 for the same view. Captured from the last unfiltered fetch so
 *  the two numbers are the same number. */
const libraryTotal = ref(0);

async function loadFormatCounts() {
    try {
        const stats = await apiGetStats();
        formatCounts.value = stats.formats || [];
        duplicateGroups.value = stats.duplicate_groups || 0;
    } catch {
        formatCounts.value = [];
    }
}
const statsLoading = ref(false);
const statsError = ref(false);

// System status indicator
const systemStatus = reactive({
    health: 'unknown',
    scanner: { status: 'unknown' },
    watcher: { status: 'unknown' },
    database: { status: 'unknown' },
    thumbnails: { status: 'unknown' },
});
// eslint-disable-next-line no-unused-vars -- interval ref kept for root component lifecycle
let statusPollTimer = null;

/* ---- Composables ---- */
const settingsComposable = useSettings(showToast, () => fetchModels(), showConfirm, () => fetchTags());
const {
    showSettings, libraries, newLibName, newLibPath, addingLibrary,
    thumbnailMode, regeneratingThumbnails, regenProgress,
    autoTagging, autoTagProgress,
    extractingMetadata, metadataProgress,
    generatingPreviews, previewProgress, generatePreviews,
    scanIntervalMinutes, webhookUrl, setScanInterval, setWebhookUrl, testWebhook,
    previewDetail, setPreviewDetail,
    connect, connectFullToken, saveConnectSettings, rotateConnectToken,
    ai, aiTesting, aiTestResult, saveAiSettings, testAiConnection,
    buildingEmbeddings, embedProgress, buildEmbeddings,
    aiTaggingAll, aiTagProgress, aiAutoTagAll,
    bedConfig, bedPreset, colorTheme, favoritesFirst, collectionCardTint, preferredSlicer,
    autoTagOnScan,
    fetchLibraries, addLibrary, deleteLibrary, fetchSettings,
    setThumbnailMode, regenerateThumbnails, autoTagAll, extractMetadata,
    setBedPreset, saveBedSettings, setColorTheme: _setColorTheme, toggleFavoritesFirst, toggleCollectionCardTint,
    setPreferredSlicer, toggleAutoTagOnScan,
} = settingsComposable;
const settingsLastSavedAt = settingsComposable.lastSavedAt;

function setColorTheme(theme) {
    _setColorTheme(theme);
    // Update the 3D viewer if it's currently active
    if (showDetail.value) {
        setViewerTheme(theme);
    }
}

const updatesComposable = useUpdates(showToast, showConfirm);
const { updateInfo, checkForUpdates, applyUpdate } = updatesComposable;

const collectionsComposable = useCollections(showToast, showConfirm);
const {
    collections, COLLECTION_COLORS,
    addToCollectionModelId, showAddToCollectionModal,
    editingCollectionId, editCollectionName, inlineNewCollection,
    showSmartCollectionModal, editingSmartCollection, smartCollectionForm,
    fetchCollections,
    startInlineNewCollection, cancelInlineNewCollection,
    deleteCollection: _deleteCollection,
    startEditCollection, saveCollectionName,
    openAddToCollection,
    addModelToCollection: _addModelToCollection,
    removeModelFromCollection: _removeModelFromCollection,
    openSmartCollectionModal, saveSmartCollection,
} = collectionsComposable;

// Wrap collection functions that need extra context
function deleteCollection(id) {
    _deleteCollection(id, filters);
}

async function refreshSelectedModel(modelId) {
    if (!selectedModel.value) return;
    if (modelId && selectedModel.value.id !== modelId) return;
    try {
        const data = await apiGetModel(selectedModel.value.id);
        selectedModel.value = enrichWithSmartCollections(data);
    } catch { /* ignore */ }
}

function addModelToCollection(collectionId) {
    _addModelToCollection(collectionId, refreshSelectedModel);
}

function removeModelFromCollection(collectionId, modelId) {
    _removeModelFromCollection(collectionId, modelId, refreshSelectedModel);
}

const selectionComposable = useSelection(
    showToast,
    () => fetchModels(),
    models,
    () => fetchTags(),
    () => fetchFavoritesCount(),
    fetchCollections,
    showConfirm,
);
const {
    selectionMode, selectedModels, showBulkTagModal, bulkTagInput,
    toggleSelectionMode, toggleModelSelection, selectAll, deselectAll,
    pruneToVisible,
    bulkFavorite, bulkAutoTag, bulkAddTags,
    bulkAddToCollection: _bulkAddToCollection,
    bulkDelete,
} = selectionComposable;

// Any change to the visible model list (search, filters, collection
// click) invalidates selections of now-hidden models.
watch(models, () => pruneToVisible());

function bulkAddToCollection(collectionId) {
    _bulkAddToCollection(collectionId, showAddToCollectionModal);
}

function refreshImportData() {
    fetchModels();
    fetchTags();
    fetchCategories();
}

const importComposable = useImport(
    showToast, refreshImportData, libraries, collections, fetchCollections,
);
const {
    showImportModal, importMode, importUrls, importLibraryId, importSubfolder,
    importRunning, importDone, importPreview, importProgress,
    uploadFiles, uploadResults, uploadTags, uploadTagSuggestions,
    uploadCollectionId, uploadName, uploadSourceUrl, uploadDescription, uploadZipMeta,
    importCredentials, credentialInputs,
    openImportModal: _openImportModal,
    closeImportModal: _closeImportModal,
    previewImportUrl, startImport, onFilesSelected, setImportUrls, clearUploadFiles, startUpload,
    addUploadTagSuggestion, fetchImportCredentials,
    saveImportCredential, deleteImportCredential,
} = importComposable;

function openImportModal(prefill) {
    fetchLibraries();
    // Emitted from a click handler, `prefill` can arrive as an Event.
    _openImportModal(prefill && !(prefill instanceof Event) ? prefill : {});
}

/* ---- Drop anywhere / paste anywhere to import ----
   Dragging files from the desktop over any part of the library shows a
   full-window drop target; pasting a link while not typing in a field opens
   Import with it filled in. Card drags (to collections) carry no files, so
   they never trigger this. */
const fileDragActive = ref(false);
let fileDragDepth = 0;

function isFileDrag(e) {
    return !!e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files');
}
function importBlocked() {
    return showImportModal.value || showSettings.value || document.body.classList.contains('dialog-open');
}
function onWindowDragEnter(e) {
    if (!isFileDrag(e) || importBlocked()) return;
    fileDragDepth++;
    fileDragActive.value = true;
}
function onWindowDragOver(e) {
    if (fileDragActive.value) e.preventDefault();
}
function onWindowDragLeave(e) {
    if (!fileDragActive.value) return;
    fileDragDepth = Math.max(0, fileDragDepth - 1);
    if (fileDragDepth === 0 || e.relatedTarget === null) {
        fileDragDepth = 0;
        fileDragActive.value = false;
    }
}
function onWindowDrop(e) {
    if (!fileDragActive.value) return;
    e.preventDefault();
    fileDragActive.value = false;
    fileDragDepth = 0;
    const files = e.dataTransfer?.files;
    if (files && files.length) openImportModal({ files });
}
function onWindowPaste(e) {
    if (isTypingTarget(e.target) || importBlocked() || showDetail.value) return;
    const text = (e.clipboardData?.getData('text') || '').trim();
    const urls = text.split(/\s+/).filter((t) => /^https?:\/\/\S+$/i.test(t));
    if (!urls.length) return;
    e.preventDefault();
    openImportModal({ urls: urls.join('\n') });
}
/** Models the selection bar's "All" can pick: loaded cards minus zip groups. */
const selectableCount = computed(() =>
    displayModels.value.filter((m) => !(m.zip_model_count != null && m.zip_model_count > 1)).length);

const importDestinationName = computed(() => {
    const lib = libraries.value.find((l) => l.id === importLibraryId.value) || libraries.value[0];
    return lib ? lib.name : 'your library';
});

function closeImportModal() {
    cancelInlineNewCollection();
    _closeImportModal(showDetail.value, showSettings.value);
}

/* ---- Inline collection callback for upload/addToCollection contexts ---- */
function confirmInlineNewCollection(context) {
    collectionsComposable.confirmInlineNewCollection(context, (newId, ctx) => {
        if (ctx === 'upload') {
            uploadCollectionId.value = newId;
        } else if (ctx === 'addToCollection') {
            handleCollectionSelect(newId);
        }
    });
}

/* ---- Computed ---- */
const hasLibraries = computed(() => libraries.value.length > 0);
const scanProgress = computed(() => {
    if (!scanStatus.total_files) return 0;
    return Math.round(
        (scanStatus.processed_files / scanStatus.total_files) * 100
    );
});

// A job started from this tab shows in the banner at once, not on the next
// idle poll.
watch(
    () => [regeneratingThumbnails.value, autoTagging.value, extractingMetadata.value,
        generatingPreviews.value, aiTaggingAll.value].some(Boolean),
    (busy) => { if (busy) fetchJobs(); },
);

const hasMore = computed(() => {
    return pagination.offset + pagination.limit < pagination.total;
});

/* ---- Infinite scroll ----
   A marker below the grid loads the next page when it comes within 800px
   of the viewport, so the next batch is usually in before you reach the
   bottom. An observer only fires on changes, so after each load we check
   again: a tall screen may still show the marker when a page arrives. */
const loadMoreSentinel = ref(null);
const loadMoreFailed = ref(false);
let loadMoreObserver = null;

function sentinelNearViewport() {
    const el = loadMoreSentinel.value;
    if (!el) return false;
    return el.getBoundingClientRect().top < window.innerHeight + 800;
}
function maybeLoadMore() {
    if (loading.value || !hasMore.value || loadMoreFailed.value) return;
    if (showDetail.value || showSettings.value) return;
    if (sentinelNearViewport()) loadMore();
}
watch(loadMoreSentinel, (el) => {
    loadMoreObserver?.disconnect();
    if (!el || typeof IntersectionObserver === 'undefined') return;
    loadMoreObserver = new IntersectionObserver(
        (entries) => { if (entries.some((e) => e.isIntersecting)) maybeLoadMore(); },
        { rootMargin: '0px 0px 800px 0px' },
    );
    loadMoreObserver.observe(el);
});
watch(loading, async (busy) => {
    if (busy) return;
    await nextTick();
    maybeLoadMore();
});

const shownCount = computed(() => {
    return Math.min(pagination.offset + pagination.limit, pagination.total);
});

const hasActiveFilters = computed(() => {
    return !!(filters.format || filters.library_id || filters.tags.length || filters.categories.length || filters.categoryIds.length || filters.favoritesOnly || filters.duplicatesOnly || filters.collection || filters.zipPath);
});

// Find the library object for the currently selected library_id
const selectedLibrary = computed(() => {
    if (!filters.library_id) return null;
    return libraries.value.find(l => l.id === filters.library_id) || null;
});

// Enrich models with matching smart collections
function matchesSmartRules(model, rules) {
    // Models carry category names, not ids, so an id rule can't be checked
    // here. Claim no match rather than tag every card with the collection.
    if (rules.category_ids && rules.category_ids.length) return false;
    if (rules.format && (model.file_format || '').toLowerCase() !== rules.format.toLowerCase()) return false;
    if (rules.tags && rules.tags.length) {
        const modelTags = model.tags || [];
        if (rules.tagMatch === 'or') {
            if (!rules.tags.some(t => modelTags.includes(t))) return false;
        } else {
            if (!rules.tags.every(t => modelTags.includes(t))) return false;
        }
    }
    if (rules.categories && rules.categories.length) {
        const modelCats = model.categories || [];
        if (!rules.categories.some(c => modelCats.includes(c))) return false;
    }
    if (rules.library_id && model.library_id !== rules.library_id) return false;
    if (rules.favoritesOnly && !model.is_favorite) return false;
    if (rules.duplicatesOnly && !model.is_duplicate) return false;
    if (rules.sizeMin && (model.file_size || 0) < rules.sizeMin) return false;
    if (rules.sizeMax && (model.file_size || 0) > rules.sizeMax) return false;
    if (rules.dateRange) {
        // Same windows as the server (created_at is stored in UTC).
        const days = { last_7d: 7, last_30d: 30, last_90d: 90, last_365d: 365 }[rules.dateRange];
        if (days) {
            const created = Date.parse(String(model.created_at || '').replace(' ', 'T') + 'Z');
            if (!(created >= Date.now() - days * 86400000)) return false;
        }
    }
    return true;
}

function enrichWithSmartCollections(model) {
    const smartCols = collections.value.filter(c => c.is_smart);
    if (!smartCols.length) return model;
    const matched = smartCols.filter(c => {
        const rules = typeof c.rules === 'string' ? JSON.parse(c.rules || '{}') : (c.rules || {});
        return matchesSmartRules(model, rules);
    });
    if (!matched.length) return model;
    const existing = model.collections || [];
    const existingNames = new Set(existing.map(c => c.name));
    const extra = matched.filter(c => !existingNames.has(c.name)).map(c => ({ name: c.name, color: c.color, is_smart: true }));
    if (!extra.length) return model;
    const extraColors = extra.map(c => c.color).filter(Boolean);
    return {
        ...model,
        collections: [...existing, ...extra],
        collection_colors: [...(model.collection_colors || []), ...extraColors],
    };
}

const displayModels = computed(() => {
    const smartCols = collections.value.filter(c => c.is_smart);
    if (!smartCols.length) return models.value;
    return models.value.map(enrichWithSmartCollections);
});

// Build breadcrumb trail from current filters
const breadcrumbTrail = computed(() => {
    const trail = [];
    // Library
    if (selectedLibrary.value) {
        trail.push({ type: 'library', label: selectedLibrary.value.name });
    }
    // Collection (regular or smart)
    if (filters.collection) {
        const col = collections.value.find(c => c.id === filters.collection);
        trail.push({ type: 'collection', label: col ? col.name : 'Collection' });
    }
    // Zip group
    if (filters.zipPath) {
        const parts = filters.zipPath.replace(/\\/g, '/').split('/');
        const filename = parts[parts.length - 1] || '';
        const zipLabel = filename.replace(/\.zip$/i, '') || 'Zip';
        trail.push({ type: 'zip', label: zipLabel });
    }
    // Favorites / Duplicates
    if (filters.favoritesOnly) {
        trail.push({ type: 'favorites', label: 'Favorites' });
    }
    if (filters.duplicatesOnly) {
        trail.push({ type: 'duplicates', label: 'Duplicates' });
    }
    // Format
    if (filters.format) {
        trail.push({ type: 'format', label: filters.format.toUpperCase() });
    }
    // Categories chosen by id, resolved to their names for display.
    for (const id of filters.categoryIds) {
        const node = findCategoryById(allCategories.value, id);
        trail.push({ type: 'categoryId', id, label: node ? node.name : 'Category' });
    }
    // Categories (plural array)
    for (const cat of filters.categories) {
        trail.push({ type: 'category', label: cat, value: cat });
    }
    // Tags (plural array)
    for (const tag of filters.tags) {
        trail.push({ type: 'tag', label: tag, value: tag });
    }
    return trail;
});

/* ==============================================================
   Core data fetching
   ============================================================== */

let fetchGeneration = 0;

async function fetchModels(append = false) {
    const myGen = ++fetchGeneration;
    // A fresh (non-append) fetch always starts from the top. Without this,
    // a refresh after infinite scroll (bulk actions, scan complete, search
    // mode toggle) reloaded just the single page at the scrolled offset.
    if (!append) {
        pagination.offset = 0;
        loadMoreFailed.value = false;
    }
    loading.value = true;
    try {
        const params = new URLSearchParams({
            limit: String(pagination.limit),
            offset: String(pagination.offset),
        });
        if (filters.format) params.append('format', filters.format);
        if (filters.library_id) params.append('library_id', String(filters.library_id));
        if (filters.tags.length > 0) {
            params.append('tags', filters.tags.join(','));
            if (filters.tagMatch === 'or') params.append('tag_match', 'or');
        }
        if (filters.categoryIds.length > 0) {
            params.append('category_ids', filters.categoryIds.join(','));
        } else if (filters.categories.length > 0) {
            params.append('categories', filters.categories.join(','));
        }
        if (filters.favoritesOnly) params.append('favorites_only', 'true');
        if (filters.duplicatesOnly) params.append('duplicates_only', 'true');
        // The server evaluates smart collections from their stored rules
        // (all of them, size and date included) and manual ones by membership.
        if (filters.collection) {
            const col = collections.value.find(c => c.id === filters.collection);
            params.append('collection', filters.collection);
            // "Failed to Process" collection contains error-status models
            if (col && col.name === 'Failed to Process') {
                params.append('status', 'error');
            }
        }
        // Zip grouping / filtering
        if (filters.zipPath) {
            params.append('zip_path', filters.zipPath);
        } else {
            params.append('group_zips', 'true');
        }
        // A search query routes through /api/search with the SAME filter
        // set — searching no longer drops filters, and filters no longer
        // drop the search.
        const q = searchQuery.value.trim();
        let data;
        if (q) {
            // "Relevance" is the server's BM25 default for a search; any
            // other choice overrides it.
            if (filters.sortBy !== 'relevance') {
                params.append('sort_by', filters.sortBy);
                params.append('sort_order', filters.sortOrder);
            }
            params.append('q', q);
            if (searchMode.value === 'semantic' && ai.enabled) {
                params.append('mode', 'hybrid');
            }
            data = await apiSearchModels(params);
        } else {
            params.append('sort_by', filters.sortBy === 'relevance' ? 'updated_at' : filters.sortBy);
            params.append('sort_order', filters.sortOrder);
            if (favoritesFirst.value) params.append('favorites_first', 'true');
            data = await apiGetModels(params);
        }

        if (myGen !== fetchGeneration) return; // stale response, discard
        if (append) {
            models.value = [...models.value, ...(data.models || [])];
        } else {
            models.value = data.models || [];
        }
        pagination.total = data.total || 0;
        pagination.totalFiles = data.total_files ?? pagination.total;
        // An unfiltered result IS the library total, counted the same way the
        // grid counts — grouped zips included.
        if (!hasActiveFilters.value && !searchQuery.value.trim()) {
            libraryTotal.value = pagination.total;
        }
    } catch (err) {
        if (myGen !== fetchGeneration) return;
        if (append) {
            // Undo the page step so a retry asks for the same page, and stop
            // infinite scroll from re-firing into the same failure.
            pagination.offset = Math.max(0, pagination.offset - pagination.limit);
            loadMoreFailed.value = true;
        }
        showToast('Failed to load models', 'error');
        console.error('fetchModels error:', err);
    } finally {
        if (myGen === fetchGeneration) loading.value = false;
    }
}

// Kept as an alias: search and listing share one unified fetch now.
async function searchModels(append = false) {
    return fetchModels(append);
}

const debouncedSearch = debounce(() => {
    pagination.offset = 0;
    if (searchQuery.value.trim()) {
        searchModels();
    } else {
        fetchModels();
    }
}, 300);

function onSearchInput(e) {
    searchQuery.value = e.target.value;
    debouncedSearch();
}

function clearSearch() {
    searchQuery.value = '';
    pagination.offset = 0;
    fetchModels();
}

async function fetchTags() {
    try {
        const data = await apiGetTags();
        allTags.value = data.tags || [];
    } catch (err) {
        console.error('fetchTags error:', err);
    }
}

async function fetchCategories() {
    try {
        const data = await apiGetCategories();
        allCategories.value = data.categories || [];
    } catch (err) {
        console.error('fetchCategories error:', err);
    }
}

// Background jobs (thumbnails, previews, tagging, imports...) from the
// server, so the banner shows them whichever tab started them.
const backgroundJobs = ref([]);
let jobsPollTimer = null;
async function fetchJobs() {
    try {
        backgroundJobs.value = (await apiGetJobs()).jobs || [];
    } catch {
        // Keep the last known list; the next poll tries again.
    }
    clearTimeout(jobsPollTimer);
    // Quick while something runs, slow while idle; skip hidden tabs.
    const delay = backgroundJobs.value.length ? 2000 : 15000;
    jobsPollTimer = setTimeout(() => {
        if (document.visibilityState === 'visible') fetchJobs();
        else jobsPollTimer = setTimeout(fetchJobs, delay);
    }, delay);
}
function jobPercent(job) {
    return job.total > 0 ? Math.round((job.completed / job.total) * 100) : 0;
}

async function fetchScanStatus() {
    try {
        const data = await apiGetScanStatus();
        scanStatus.scanning = data.scanning;
        scanStatus.total_files = data.total_files;
        scanStatus.processed_files = data.processed_files;

        if (data.scanning && !scanPollTimer) {
            scanPollTimer = setInterval(fetchScanStatus, 2000);
        } else if (!data.scanning && scanPollTimer) {
            clearInterval(scanPollTimer);
            scanPollTimer = null;
            fetchModels();
            fetchTags();
            fetchCategories();
            showToast('Library scan complete');
        }
    } catch (err) {
        console.error('fetchScanStatus error:', err);
    }
}

/* ==============================================================
   System Status
   ============================================================== */

async function fetchSystemStatus() {
    try {
        const data = await apiGetSystemStatus();
        systemStatus.health = data.health || 'unknown';
        systemStatus.scanner = data.scanner || { status: 'unknown' };
        systemStatus.watcher = data.watcher || { status: 'unknown' };
        systemStatus.database = data.database || { status: 'unknown' };
        systemStatus.thumbnails = data.thumbnails || { status: 'unknown' };
    } catch (err) {
        systemStatus.health = 'error';
        console.error('fetchSystemStatus error:', err);
    }
}

async function openStats() {
    showStats.value = true;
    document.body.classList.add('modal-open');
    statsLoading.value = true;
    statsError.value = false;
    fetchSystemStatus();
    apiGetPrintInventory()
        .then(({ ok, data }) => { printInventory.value = ok ? (data.locations || []) : []; })
        .catch(() => { printInventory.value = []; });
    try {
        statsData.value = await apiGetStats();
    } catch (err) {
        statsError.value = true;
        console.error('fetchStats error:', err);
    } finally {
        statsLoading.value = false;
    }
}

function closeStats() {
    showStats.value = false;
    if (!showDetail.value && !showSettings.value) {
        document.body.classList.remove('modal-open');
    }
}

/* ---- Filament inventory (print pipeline) ---- */
const showFilament = ref(false);
const filaments = ref([]);
const filamentSaving = ref(false);

async function refreshFilaments() {
    const { ok, data } = await apiListFilaments();
    if (ok) filaments.value = data.filaments || [];
}
async function openFilament() {
    showFilament.value = true;
    document.body.classList.add('modal-open');
    await refreshFilaments();
}
function closeFilament() {
    showFilament.value = false;
    if (!showDetail.value && !showSettings.value) {
        document.body.classList.remove('modal-open');
    }
}
async function saveFilament({ id, data }) {
    filamentSaving.value = true;
    try {
        const res = id
            ? await apiUpdateFilament(id, data)
            : await apiCreateFilament(data);
        if (res.ok) {
            await refreshFilaments();
            showToast(id ? 'Filament updated' : 'Filament added');
        } else {
            showToast(res.data.detail || 'Failed to save filament', 'error');
        }
    } finally {
        filamentSaving.value = false;
    }
}
async function deleteFilamentRow(spool) {
    const name = [spool.brand, spool.material, spool.color_name].filter(Boolean).join(' ') || 'this spool';
    const ok = await showConfirm({
        title: 'Delete spool',
        message: `Delete ${name} from your filament inventory?`,
        action: 'Delete',
        danger: true,
    });
    if (!ok) return;
    const res = await apiDeleteFilament(spool.id);
    if (res.ok) {
        await refreshFilaments();
        showToast('Filament removed');
    } else {
        showToast('Failed to remove filament', 'error');
    }
}

/* ---- Print queue (print pipeline) ---- */
const showQueue = ref(false);
const queue = ref([]);
/** Items still to print, shown as a badge on the "More" menu. */
const queueActiveCount = computed(() =>
    queue.value.filter((q) => q.status === 'queued' || q.status === 'printing').length);

async function refreshQueue() {
    const { ok, data } = await apiGetQueue();
    if (ok) queue.value = data.queue || [];
}
async function openQueue() {
    showQueue.value = true;
    document.body.classList.add('modal-open');
    await refreshQueue();
}
function closeQueue() {
    showQueue.value = false;
    if (!showDetail.value && !showSettings.value) {
        document.body.classList.remove('modal-open');
    }
}
async function addToQueue(model) {
    const id = typeof model === 'object' ? model.id : model;
    const { ok, data } = await apiAddToQueue(id);
    if (ok) {
        showToast('Added to print queue', 'success');
        await refreshQueue();
    } else {
        showToast(data.detail || 'Failed to add to queue', 'error');
    }
}
async function updateQueueItem({ id, payload }) {
    const { ok } = await apiUpdateQueueItem(id, payload);
    if (ok) {
        await refreshQueue();
        if (payload.status === 'done') {
            // print_count changed on the model; refresh grid + open detail
            fetchModels();
            if (selectedModel.value) refreshSelectedModel(selectedModel.value.id);
        }
    } else {
        showToast('Failed to update queue item', 'error');
    }
}
async function removeQueueItem(id) {
    const { ok } = await apiDeleteQueueItem(id);
    if (ok) await refreshQueue();
}
async function reorderQueue(ids) {
    // optimistic: reorder locally, then persist
    queue.value = ids.map((id) => queue.value.find((q) => q.id === id)).filter(Boolean);
    await apiReorderQueue(ids);
}
function openModelFromQueue(modelId) {
    closeQueue();
    const inGrid = models.value.find((m) => m.id === modelId);
    viewModel(inGrid || { id: modelId });
}

// Stats rows jump to the library narrowed to what was clicked. The setters
// toggle, so only call one when that filter is not already applied.
function onStatsFilter({ type, value }) {
    closeStats();
    if (type === 'format' && filters.format !== value) setFormatFilter(value);
    else if (type === 'library' && filters.library_id !== value) setLibraryFilter(value);
    else if (type === 'collection' && filters.collection !== value) setCollectionFilter(value);
    else if (type === 'tag') filterByTag(value);
    else if (type === 'duplicates' && !filters.duplicatesOnly) toggleDuplicatesFilter();
}

function openModelFromStats(modelId) {
    closeStats();
    const inGrid = models.value.find((m) => m.id === modelId);
    viewModel(inGrid || { id: modelId });
}

async function restartApp() {
    const ok = await showConfirm({
        title: 'Restart YASTL?',
        message: 'The service stops for a few seconds and any scan or background job in progress is interrupted. The page reloads when it is back.',
        action: 'Restart',
        danger: true,
    });
    if (!ok) return;
    try {
        showToast('Restarting service...', 'info');
        await apiRestartApp();
        // Service will go down — poll until it comes back
        setTimeout(async () => {
            for (let i = 0; i < 30; i++) {
                try {
                    const res = await fetch('/health');
                    if (res.ok) {
                        window.location.reload();
                        return;
                    }
                } catch { /* expected while restarting */ }
                await new Promise(r => setTimeout(r, 2000));
            }
            showToast('Service did not come back — check server', 'error');
        }, 1000);
    } catch (err) {
        showToast('Failed to restart: ' + err.message, 'error');
    }
}

/* ==============================================================
   Tag Suggestions
   ============================================================== */

async function fetchTagSuggestions() {
    if (!selectedModel.value) return;
    tagSuggestionsLoading.value = true;
    tagSuggestions.value = [];
    try {
        const data = await apiSuggestTags(selectedModel.value.id);
        tagSuggestions.value = data.suggestions || [];
    } catch (e) {
        console.error('fetchTagSuggestions error:', e);
    } finally {
        tagSuggestionsLoading.value = false;
    }
}

async function applyTagSuggestion(tag) {
    newTagInput.value = tag;
    await addTag();
    tagSuggestions.value = tagSuggestions.value.filter(t => t !== tag);
}

/* ==============================================================
   Duplicate filter toggle
   ============================================================== */

function toggleDuplicatesFilter() {
    closeSidebarIfMobile();
    filters.duplicatesOnly = !filters.duplicatesOnly;
    pagination.offset = 0;
    fetchModels();
}

/* ==============================================================
   Actions
   ============================================================== */

async function triggerScan(mode = 'full', libraryId = null) {
    try {
        const { ok, data } = await apiTriggerScan(mode, libraryId);
        if (ok) {
            const label = libraryId != null
                ? `Scanning library...`
                : mode === 'update' ? 'Quick scan started — checking for new files' : 'Library scan started';
            showToast(label, 'info');
            scanStatus.scanning = true;
            if (!scanPollTimer) {
                scanPollTimer = setInterval(fetchScanStatus, 2000);
            }
        } else {
            showToast(data.detail || 'Could not start scan', 'error');
        }
    } catch (err) {
        showToast('Failed to start scan', 'error');
        console.error('triggerScan error:', err);
    }
}

async function scanLibrary(libraryId) {
    await triggerScan('full', libraryId);
}

async function quickScan() {
    await triggerScan('update');
}

// Folder-first onboarding: add the first library and immediately scan it,
// so a brand-new user is one step from a populated library.
async function onboardAddFolder() {
    const before = libraries.value.length;
    await addLibrary();
    if (libraries.value.length > before) {
        await triggerScan('full');
    }
}

async function cancelScan() {
    try {
        const data = await apiCancelScan();
        if (data.cancelled) {
            showToast('Scan cancellation requested', 'info');
        }
    } catch (err) {
        showToast('Failed to cancel scan', 'error');
        console.error('cancelScan error:', err);
    }
}

// Monotonic token: rapid open/close/open leaves async work from the
// previous model in flight — stale callbacks must not touch the panel.
let viewSeq = 0;

async function viewModel(model) {
    const seq = ++viewSeq;
    // Show detail panel immediately with grid data for instant feedback
    selectedModel.value = { ...model };
    editName.value = model.name || '';
    editDesc.value = model.description || '';
    editSourceUrl.value = model.source_url || '';
    editLicense.value = model.license || '';
    isEditingName.value = false;
    isEditingDesc.value = false;
    isEditingSourceUrl.value = false;
    isEditingLicense.value = false;
    tagSuggestions.value = [];
    relatedModels.value = [];
    relatedTags.value = [];
    modelDocs.value = null;
    variantPickerOpen.value = false;
    variantQuery.value = '';
    variantCandidates.value = [];
    printHistory.value = [];
    modelPlates.value = [];
    activePlate.value = null;
    detailTab.value = 'overview';
    showFileDetails.value = false;
    showDetail.value = true;
    document.body.classList.add('modal-open');
    syncUrl(true);
    loadPrintHistory(model.id);
    loadModelPlates(model);

    // Fetch full model data — await if we're missing file_format (e.g. related model click),
    // otherwise fire-and-forget to enrich tags/categories in background
    const needsAwait = !model.file_format;
    const modelPromise = apiGetModel(model.id).then(data => {
        if (seq !== viewSeq) return;
        selectedModel.value = enrichWithSmartCollections(data);
        editName.value = data.name || '';
        editDesc.value = data.description || '';
        editSourceUrl.value = data.source_url || '';
    }).catch((err) => {
        if (seq !== viewSeq) return;
        // A stale link or a model deleted elsewhere: say so instead of
        // showing an empty panel with a blank viewer.
        if (String(err && err.message).includes('404')) {
            closeDetail();
            showToast('Model not found. It may have been deleted or moved.', 'error');
        }
    });

    if (needsAwait) await modelPromise;
    if (seq !== viewSeq) return;

    // Fetch related models in background
    apiGetRelatedModels(selectedModel.value.id).then(data => {
        if (seq !== viewSeq) return;
        relatedModels.value = data.related || [];
    }).catch(() => {});

    // Fetch co-occurring tag suggestions in background
    fetchRelatedTags(selectedModel.value.id, seq);

    // Fetch adjacent docs (README/license/photos) in background
    apiGetModelDocs(selectedModel.value.id).then(data => {
        if (seq !== viewSeq) return;
        modelDocs.value = data;
    }).catch(() => { if (seq === viewSeq) modelDocs.value = null; });

    await nextTick();
    if (seq !== viewSeq) return;

    // Skip 3D loading for error models — they may be oversized or corrupted
    // and would lock up the browser or OOM the worker during GLB conversion.
    const isErrorModel = selectedModel.value.status === 'error';
    if (isErrorModel) {
        viewerLoading.value = false;
        bedVisible.value = false;
        // The composable resets its own render mode on dispose, so reset the
        // toolbar's copy too — otherwise the select keeps showing the previous
        // model's mode for as long as the error model is open.
        viewerRenderMode.value = 'shaded';
        return;
    }

    viewerLoading.value = true;
    viewerFailed.value = false;
    viewerProgress.value = 0;
    viewerDecimated.value = false;
    viewerClipping.value = false;
    viewerOrtho.value = false;
    viewerRenderMode.value = 'shaded';
    viewerMeasuring.value = false;
    viewerMeasuredMm.value = null;
    await ensureViewer();
    if (seq !== viewSeq) return;
    initViewer('viewer-container', colorTheme.value);

    const cur = selectedModel.value;
    const fmt = (cur.file_format || '').toLowerCase();
    const faceCount = cur.face_count || 0;
    const fileSize = cur.file_size || 0;
    const fileUrl = `/api/models/${cur.id}/file`;
    const glbUrl = `/api/models/${cur.id}/file/glb`;
    const onProgress = (f) => { if (seq === viewSeq) viewerProgress.value = f; };

    // Load strategy — prefer full resolution, decimate only when necessary:
    //  - STL/PLY parse off the main thread in a Web Worker, so they load at
    //    full res without freezing unless the raw file is too big to transfer.
    //  - OBJ (text) parses quickly on the main thread; same size guard.
    //  - FBX/DAE must load natively: trimesh has no FBX loader at all, and its
    //    Collada loader needs pycollada, so server-side GLB conversion fails
    //    for both. Main-thread parse, so they take the same size guard as OBJ.
    //  - GLB/glTF parse on the main thread, so decimate only very high-poly ones.
    //  - Everything else (3MF/STEP/…) must be server-converted to GLB, which
    //    decimates server-side only when the mesh exceeds the target.
    const HUGE_FILE = 120 * 1024 * 1024;
    let useDecimated;
    if (['stl', 'ply', 'obj', 'fbx', 'dae'].includes(fmt)) {
        useDecimated = fileSize > HUGE_FILE;
    } else if (['glb', 'gltf'].includes(fmt)) {
        useDecimated = faceCount > 800000;
    } else {
        useDecimated = true;
    }

    let loaded = false;
    if (useDecimated) {
        try {
            await loadModel(glbUrl, 'glb', { onProgress });
            loaded = true;
            // Only a genuinely reduced mesh counts as "decimated" for the UI.
            viewerDecimated.value = faceCount > DECIMATE_FACES;
        } catch (err) {
            console.warn('GLB preview failed, trying native:', err);
            if (fmt) {
                try { await loadModel(fileUrl, fmt, { onProgress }); loaded = true; }
                catch (e) { console.error('Native load also failed:', e); }
            }
        }
    } else {
        try {
            await loadModel(fileUrl, fmt, { onProgress });
            loaded = true;
        } catch (err) {
            console.warn('Native loader failed for', fmt, '-- trying GLB fallback:', err);
            try { await loadModel(glbUrl, 'glb', { onProgress }); loaded = true; viewerDecimated.value = faceCount > DECIMATE_FACES; }
            catch (e) { console.error('GLB fallback also failed:', e); }
        }
    }
    if (seq !== viewSeq) return;
    viewerLoading.value = false;
    viewerProgress.value = null;
    viewerFailed.value = !loaded;

    // Auto-show bed overlay if enabled
    if (loaded && bedConfig.enabled) {
        const result = setBedOverlay({
            width: bedConfig.width,
            depth: bedConfig.depth,
            height: bedConfig.height,
            shape: bedConfig.shape,
        });
        bedFits.value = result?.fits ?? true;
        bedVisible.value = true;
    } else {
        bedVisible.value = false;
    }
}

// Reload the current model at full resolution (native file, parsed off
// the main thread with flat shading). Offered for decimated previews.
// Loading a different mesh into the open viewer (full resolution, another
// plate) clears the model-bound overlays in the composable: the bed box,
// the section plane and any measurement. Put back the ones the toolbar
// still shows as on, sized to the new mesh.
function resyncViewerTools() {
    if (bedVisible.value) {
        const result = setBedOverlay({
            width: bedConfig.width,
            depth: bedConfig.depth,
            height: bedConfig.height,
            shape: bedConfig.shape,
        });
        bedFits.value = result?.fits ?? true;
    }
    if (viewerClipping.value) {
        viewer?.setClipping(true);
        viewer?.setClipPosition(viewerClipPos.value);
    }
}

async function loadFullResolution() {
    const model = selectedModel.value;
    if (!model) return;
    const fmt = (model.file_format || '').toLowerCase();
    const nativeFormats = ['stl', 'obj', 'gltf', 'glb', 'ply', '3mf'];
    if (!nativeFormats.includes(fmt)) return;
    viewerLoading.value = true;
    viewerProgress.value = 0;
    try {
        await loadModel(`/api/models/${model.id}/file`, fmt, {
            flat: true,
            onProgress: (f) => { viewerProgress.value = f; },
        });
        viewerDecimated.value = false;
        resyncViewerTools();
    } catch (err) {
        console.error('Full-resolution load failed:', err);
        showToast('Could not load full resolution', 'error');
    } finally {
        viewerLoading.value = false;
        viewerProgress.value = null;
    }
}

async function openRelatedModel(modelId) {
    // Close current and open the related model
    bedVisible.value = false;
    disposeViewer();
    viewerLoading.value = false;
    const fakeModel = { id: modelId };
    await viewModel(fakeModel);
}

// Variant pairing — open, search candidates, link, unlink.
function openVariant(modelId) {
    openRelatedModel(modelId);
}

const debouncedVariantSearch = debounce(async (query) => {
    if (!selectedModel.value) return;
    const targetId = selectedModel.value.id;
    try {
        const data = await apiGetVariantCandidates(targetId, query);
        if (selectedModel.value && selectedModel.value.id === targetId) {
            variantCandidates.value = data.candidates || [];
        }
    } catch {
        variantCandidates.value = [];
    } finally {
        variantSearching.value = false;
    }
}, 300);

function searchVariants(query) {
    variantSearching.value = true;
    if (!query.trim()) {
        variantCandidates.value = [];
        variantSearching.value = false;
        return;
    }
    debouncedVariantSearch(query);
}

async function linkVariant(variantId) {
    if (!selectedModel.value) return;
    try {
        const updated = await apiLinkVariant(selectedModel.value.id, variantId);
        selectedModel.value = enrichWithSmartCollections(updated);
        variantQuery.value = '';
        variantCandidates.value = [];
        variantPickerOpen.value = false;
        showToast('Variant linked', 'success');
    } catch (e) {
        showToast(e.message || 'Failed to link variant', 'error');
    }
}

async function unlinkVariant(variantId) {
    if (!selectedModel.value) return;
    try {
        const updated = await apiUnlinkVariant(selectedModel.value.id, variantId);
        selectedModel.value = enrichWithSmartCollections(updated);
        showToast('Variant unlinked', 'success');
    } catch (e) {
        showToast(e.message || 'Failed to unlink variant', 'error');
    }
}

function closeDetail() {
    viewSeq++;
    viewerFailed.value = false;
    showDetail.value = false;
    syncUrl(false);
    bedVisible.value = false;
    disposeViewer();
    selectedModel.value = null;
    isEditingName.value = false;
    isEditingDesc.value = false;
    isEditingSourceUrl.value = false;
    viewerLoading.value = false;
    if (!showSettings.value) {
        document.body.classList.remove('modal-open');
    }
}

async function addTag() {
    const tag = newTagInput.value.trim();
    if (!tag || !selectedModel.value) return;
    try {
        const updated = await apiAddTagsToModel(selectedModel.value.id, [tag]);
        selectedModel.value = updated;
        updateModelInList(updated);
        newTagInput.value = '';
        fetchTags();
        fetchRelatedTags(updated.id);
        showToast(`Tag "${tag}" added`);
    } catch (err) {
        showToast(err.message || 'Failed to add tag', 'error');
    }
}

async function clearAutoTags() {
    if (!selectedModel.value) return;
    try {
        const data = await apiClearAutoTags(selectedModel.value.id);
        selectedModel.value = data.model;
        updateModelInList(data.model);
        fetchTags();
        showToast(`Removed ${data.removed} auto tag${data.removed === 1 ? '' : 's'}`, 'success');
    } catch {
        showToast('Failed to clear auto tags', 'error');
    }
}

const aiTagging = ref(false);
async function aiTagModel() {
    if (!selectedModel.value) return;
    aiTagging.value = true;
    try {
        const data = await apiAiTagModel(selectedModel.value.id);
        selectedModel.value = data.model;
        updateModelInList(data.model);
        fetchTags();
        const n = data.result?.tags_added || 0;
        showToast(n ? `AI added ${n} tag${n === 1 ? '' : 's'}` : 'AI found no new tags',
                  n ? 'success' : 'info');
    } catch (err) {
        showToast(err.message || 'AI tagging failed', 'error');
    } finally {
        aiTagging.value = false;
    }
}

async function removeTag(tagName) {
    if (!selectedModel.value) return;
    try {
        await apiRemoveTagFromModel(selectedModel.value.id, tagName);
        selectedModel.value.tags = (selectedModel.value.tags || []).filter(
            (t) => t !== tagName
        );
        updateModelInList(selectedModel.value);
        fetchTags();
        fetchRelatedTags(selectedModel.value.id);
    } catch (err) {
        showToast('Failed to remove tag', 'error');
    }
}

async function updateModel(modelId, data) {
    if (!modelId) return;
    try {
        const updated = await apiUpdateModel(modelId, data);
        selectedModel.value = updated;
        editName.value = updated.name || '';
        editDesc.value = updated.description || '';
        editSourceUrl.value = updated.source_url || '';
        editLicense.value = updated.license || '';
        updateModelInList(updated);
        showToast('Model updated');
    } catch (err) {
        showToast(err.message || 'Failed to update model', 'error');
    }
    isEditingName.value = false;
    isEditingDesc.value = false;
    isEditingSourceUrl.value = false;
    isEditingLicense.value = false;
}

async function renameModelFile() {
    if (!selectedModel.value) return;
    const model = selectedModel.value;
    const oldName = model.file_path?.split('/').pop() || '';
    const ext = oldName.includes('.') ? oldName.slice(oldName.lastIndexOf('.')) : '';
    const newName = model.name.replace(/[^\w\s.-]/g, '').replace(/\s+/g, '_') + ext;
    if (!await showConfirm({
        title: 'Rename File',
        message: `"${oldName}" \u2192 "${newName}"`,
        action: 'Rename',
    })) return;
    try {
        const updated = await apiRenameModelFile(model.id);
        selectedModel.value = updated;
        updateModelInList(updated);
        showToast('File renamed');
    } catch (e) {
        showToast(e.message || 'Failed to rename file', 'error');
    }
}

async function regenerateThumbnail() {
    if (!selectedModel.value) return;
    const model = selectedModel.value;
    try {
        showToast('Regenerating thumbnail...', 'info');
        await apiRegenerateThumbnail(model.id);
        // Refresh model data to get new thumbnail info
        const updated = await apiGetModel(model.id);
        selectedModel.value = updated;
        updateModelInList(updated);
        showToast('Thumbnail regenerated');
    } catch (e) {
        showToast(e.message || 'Failed to regenerate thumbnail', 'error');
    }
}

async function deleteModel(model) {
    const isZip = !!model.zip_path;
    const fileName = model.file_path ? model.file_path.split(/[/\\]/).pop() : model.name;

    // First confirmation
    if (!await showConfirm({
        title: 'Delete Model',
        message: isZip
            ? `Delete "${model.name}"? This will remove it from the library. (Source file is inside a zip archive and will not be modified.)`
            : `Delete "${model.name}"? This will permanently delete the file from disk.`,
        action: 'Delete',
        danger: true,
    })) return;

    // Second confirmation — strong warning for permanent disk deletion
    if (!isZip) {
        if (!await showConfirm({
            title: 'Permanently Delete File?',
            message: `This cannot be undone. "${fileName}" will be permanently deleted from disk.`,
            action: 'Delete Forever',
            danger: true,
        })) return;
    }

    try {
        const result = await apiDeleteModel(model.id);
        models.value = models.value.filter((m) => m.id !== model.id);
        pagination.total = Math.max(0, pagination.total - 1);
        if (showDetail.value) closeDetail();
        showToast(result.file_deleted ? 'Model and file deleted from disk' : 'Model removed from library');
    } catch (err) {
        showToast(err.message || 'Failed to delete model', 'error');
    }
}

/* ---- Helpers ---- */

function updateModelInList(updated) {
    const idx = models.value.findIndex((m) => m.id === updated.id);
    if (idx !== -1) {
        models.value[idx] = { ...updated };
    }
}

function closeSidebarIfMobile() {
    if (window.innerWidth <= 768) {
        sidebarOpen.value = false;
    }
}

function setFormatFilter(fmt) {
    filters.format = filters.format === fmt ? '' : fmt;
    pagination.offset = 0;
    refreshCurrentView();
    closeSidebarIfMobile();
}

function setLibraryFilter(libId) {
    closeSidebarIfMobile();
    filters.library_id = filters.library_id === libId ? null : libId;
    pagination.offset = 0;
    refreshCurrentView();
}

function clearFilters() {
    filters.format = '';
    filters.library_id = null;
    filters.categoryIds = [];
    filters.tags = [];
    filters.tagMatch = 'and';
    filters.categories = [];
    filters.favoritesOnly = false;
    filters.duplicatesOnly = false;
    filters.collection = null;
    filters.zipPath = null;
    filters.sortBy = 'updated_at';
    filters.sortOrder = 'desc';
    pagination.offset = 0;
    refreshCurrentView();
}

function clearAllFilters() {
    searchQuery.value = '';
    clearFilters();
}

function setTagMatch(mode) {
    if (filters.tagMatch === mode) return;
    filters.tagMatch = mode;
    pagination.offset = 0;
    refreshCurrentView();
}

function setZipFilter(zipPathValue) {
    if (!zipPathValue) return;
    filters.zipPath = zipPathValue;
    // Clear all other filters so drill-in shows full zip contents
    filters.format = '';
    filters.tags = [];
    filters.categories = [];
    filters.categoryIds = [];
    filters.library_id = null;
    filters.collection = null;
    filters.favoritesOnly = false;
    filters.duplicatesOnly = false;
    searchQuery.value = '';
    pagination.offset = 0;
    fetchModels();
}

function clearZipFilter() {
    filters.zipPath = null;
    pagination.offset = 0;
    refreshCurrentView();
}

/** Clear every value of one facet, from the picker's Clear button. */
function clearFacet(key) {
    if (key === 'format') filters.format = '';
    else if (key === 'tags') filters.tags = [];
    else if (key === 'categories') { filters.categories = []; filters.categoryIds = []; }
    else if (key === 'library') filters.library_id = null;
    pagination.offset = 0;
    refreshCurrentView();
}

function removeBreadcrumb(crumb) {
    if (crumb.type === 'categoryId') {
        filters.categoryIds = filters.categoryIds.filter((id) => id !== crumb.id);
        pagination.offset = 0;
        refreshCurrentView();
        return;
    }
    if (crumb.type === 'format') {
        filters.format = '';
    } else if (crumb.type === 'tag') {
        const idx = filters.tags.indexOf(crumb.value);
        if (idx >= 0) filters.tags.splice(idx, 1);
    } else if (crumb.type === 'category') {
        const idx = filters.categories.indexOf(crumb.value);
        if (idx >= 0) filters.categories.splice(idx, 1);
    } else if (crumb.type === 'library') {
        filters.library_id = null;
    } else if (crumb.type === 'collection') {
        filters.collection = null;
    } else if (crumb.type === 'zip') {
        filters.zipPath = null;
    } else if (crumb.type === 'favorites') {
        filters.favoritesOnly = false;
    } else if (crumb.type === 'duplicates') {
        filters.duplicatesOnly = false;
    }
    pagination.offset = 0;
    refreshCurrentView();
}

function refreshCurrentView() {
    if (searchQuery.value.trim()) {
        searchModels();
    } else {
        fetchModels();
    }
}

function loadMore() {
    if (loading.value || !hasMore.value) return;
    loadMoreFailed.value = false;
    pagination.offset += pagination.limit;
    if (searchQuery.value.trim()) {
        searchModels(true);
    } else {
        fetchModels(true);
    }
}

function toggleCategory(catId) {
    expandedCategories[catId] = !expandedCategories[catId];
}

// ---- Print bed overlay state ----
const bedVisible = ref(false);
const bedFits = ref(true);

function toggleBed() {
    if (bedVisible.value) {
        clearBedOverlay();
        bedVisible.value = false;
    } else {
        if (!bedConfig.enabled) {
            showToast('Enable print bed in Settings first', 'error');
            return;
        }
        const result = setBedOverlay({
            width: bedConfig.width,
            depth: bedConfig.depth,
            height: bedConfig.height,
            shape: bedConfig.shape,
        });
        bedFits.value = result?.fits ?? true;
        bedVisible.value = true;
    }
}

function updateBedConfig(key, value) {
    bedConfig[key] = value;
    // Editing dimensions switches preset to "Custom"
    if (['width', 'depth', 'height', 'shape'].includes(key)) {
        bedPreset.value = 'Custom';
    }
}

function handleResetView() {
    resetCamera();
}

function saveName() {
    if (!selectedModel.value) return;
    const val = editName.value.trim();
    if (val && val !== selectedModel.value.name) {
        updateModel(selectedModel.value.id, { name: val });
    } else {
        isEditingName.value = false;
    }
}

function saveDesc() {
    if (!selectedModel.value) return;
    const val = editDesc.value;
    if (val !== selectedModel.value.description) {
        updateModel(selectedModel.value.id, { description: val });
    } else {
        isEditingDesc.value = false;
    }
}

function startEditName() {
    editName.value = selectedModel.value?.name || '';
    isEditingName.value = true;
}

function startEditDesc() {
    editDesc.value = selectedModel.value?.description || '';
    isEditingDesc.value = true;
}

function saveSourceUrl() {
    if (!selectedModel.value) return;
    const val = editSourceUrl.value.trim();
    // Allow clearing (empty string → null) or setting a URL
    if (val !== (selectedModel.value.source_url || '')) {
        updateModel(selectedModel.value.id, { source_url: val || null });
    } else {
        isEditingSourceUrl.value = false;
    }
}

function startEditSourceUrl() {
    editSourceUrl.value = selectedModel.value?.source_url || '';
    isEditingSourceUrl.value = true;
}

function saveLicense() {
    if (!selectedModel.value) return;
    const val = editLicense.value.trim();
    if (val !== (selectedModel.value.license || '')) {
        updateModel(selectedModel.value.id, { license: val || null });
    } else {
        isEditingLicense.value = false;
    }
}

function startEditLicense() {
    editLicense.value = selectedModel.value?.license || '';
    isEditingLicense.value = true;
}

// ---- Favorites count ----
async function fetchFavoritesCount() {
    try {
        const data = await apiGetFavoritesCount();
        favoritesCount.value = data.total || 0;
    } catch (e) {
        console.error('Failed to fetch favorites count', e);
    }
}

function setCollectionFilter(collectionId) {
    closeSidebarIfMobile();
    if (filters.collection === collectionId) {
        filters.collection = null;
    } else {
        if (!collections.value.some(c => c.id === collectionId)) return;
        // Smart collections are evaluated on the server from their rules;
        // their rules are no longer copied into the filter chips.
        filters.collection = collectionId;
    }
    pagination.offset = 0;
    fetchModels();
}

// ---- Saved Searches ----
async function fetchSavedSearches() {
    try {
        const data = await apiGetSavedSearches();
        savedSearches.value = data.saved_searches || [];
    } catch (e) {
        console.error('Failed to fetch saved searches', e);
    }
}

async function saveCurrentSearch() {
    const name = saveSearchName.value.trim();
    if (!name) return;
    try {
        await apiSaveSearch({
            name,
            query: searchQuery.value,
            filters: {
                format: filters.format,
                tags: filters.tags,
                tagMatch: filters.tagMatch,
                categories: filters.categories,
                categoryIds: filters.categoryIds,
                favoritesOnly: filters.favoritesOnly,
                duplicatesOnly: filters.duplicatesOnly,
                library_id: filters.library_id,
                collection: filters.collection,
            },
            sort_by: filters.sortBy,
            sort_order: filters.sortOrder,
        });
        showSaveSearchModal.value = false;
        saveSearchName.value = '';
        await fetchSavedSearches();
        showToast('Search saved', 'success');
    } catch (e) {
        showToast('Failed to save search', 'error');
    }
}

function applySavedSearch(search) {
    searchQuery.value = search.query || '';
    const f = search.filters || {};
    filters.format = f.format || '';
    filters.tags = f.tags || [];
    filters.tagMatch = f.tagMatch || 'and';
    filters.categories = f.categories || [];
    filters.categoryIds = f.categoryIds || [];
    filters.favoritesOnly = f.favoritesOnly || false;
    filters.duplicatesOnly = f.duplicatesOnly || false;
    filters.library_id = f.library_id ?? null;
    filters.collection = f.collection || null;
    // Zip drill-in is a transient view, not part of a saved search.
    filters.zipPath = null;
    // Searches saved before the Relevance option stored the library default
    // (date modified, descending), which then meant "relevance".
    const legacyDefault = !search.sort_by
        || (search.sort_by === 'updated_at' && (search.sort_order || 'desc') === 'desc');
    filters.sortBy = search.query && legacyDefault ? 'relevance' : (search.sort_by || 'updated_at');
    filters.sortOrder = search.sort_order || 'desc';
    pagination.offset = 0;
    fetchModels();
}

async function deleteSavedSearch(id) {
    try {
        await apiDeleteSavedSearch(id);
        await fetchSavedSearches();
        showToast('Saved search deleted', 'success');
    } catch (e) {
        showToast('Failed to delete saved search', 'error');
    }
}

// ---- Favorites ----
async function toggleFavorite(model, e) {
    if (e) e.stopPropagation();
    const wasFav = model.is_favorite;
    // The card object and selectedModel are separate copies of the same
    // model — sync both so the grid heart and detail panel agree.
    const setFav = (val) => {
        model.is_favorite = val;
        const gridModel = models.value.find((m) => m.id === model.id);
        if (gridModel) gridModel.is_favorite = val;
        if (selectedModel.value?.id === model.id) {
            selectedModel.value.is_favorite = val;
        }
    };
    setFav(!wasFav);
    try {
        await apiToggleFavorite(model.id, wasFav);
        favoritesCount.value += wasFav ? -1 : 1;
    } catch {
        setFav(wasFav);
    }
}

function toggleFavoritesFilter() {
    closeSidebarIfMobile();
    filters.favoritesOnly = !filters.favoritesOnly;
    pagination.offset = 0;
    fetchModels();
}

async function handleToggleFavoritesFirst() {
    await toggleFavoritesFirst();
    pagination.offset = 0;
    fetchModels();
}

function openBulkAddToCollection() {
    addToCollectionModelId.value = null;
    showAddToCollectionModal.value = true;
}

function handleCollectionSelect(collectionId) {
    if (addToCollectionModelId.value) {
        addModelToCollection(collectionId);
    } else {
        bulkAddToCollection(collectionId);
    }
}

// ---- Sort / Filter helpers ----
function setSortBy(value) {
    filters.sortBy = value;
    pagination.offset = 0;
    fetchModels();
}

function toggleSortOrder() {
    filters.sortOrder = filters.sortOrder === 'asc' ? 'desc' : 'asc';
    pagination.offset = 0;
    fetchModels();
}

function toggleTagFilter(tagName) {
    const idx = filters.tags.indexOf(tagName);
    if (idx >= 0) {
        filters.tags.splice(idx, 1);
    } else {
        filters.tags.push(tagName);
    }
    pagination.offset = 0;
    fetchModels();
}

async function cleanupTags() {
    if (!await showConfirm({
        title: 'Clean Up Tags',
        message: 'Delete all tags not attached to any model?',
        action: 'Clean up',
    })) return;
    try {
        const data = await apiCleanupTags();
        showToast(`Removed ${data.removed} unused tag(s)`, 'success');
        await fetchTags();
    } catch {
        showToast('Tag cleanup failed', 'error');
    }
}

// Click a tag chip anywhere → add it to the active tag filter (and, from
// the detail panel, drop back to the grid to show the results).
function filterByTag(tagName) {
    if (!filters.tags.includes(tagName)) {
        filters.tags.push(tagName);
        pagination.offset = 0;
        fetchModels();
    }
    if (showDetail.value) closeDetail();
}

// Collect a category node's name plus all descendant names (rollup).
/** Depth-first lookup of a category node by id, at any depth. */
function findCategoryById(nodes, id) {
    for (const n of nodes || []) {
        if (n.id === id) return n;
        const hit = findCategoryById(n.children, id);
        if (hit) return hit;
    }
    return null;
}

function collectCategoryNames(node) {
    const names = [node.name];
    for (const child of node.children || []) {
        names.push(...collectCategoryNames(child));
    }
    return names;
}

function toggleCategoryFilter(cat) {
    // Accept a category node (from the picker), or a bare name from a saved
    // search or a deep link.
    const node = typeof cat === 'string' ? { name: cat, children: [] } : cat;

    if (node.id != null) {
        // Id path. The server expands the subtree itself with a recursive
        // query, so the client neither walks the tree nor cares how deep it
        // goes — which is also what makes categories past level three
        // reachable at all.
        const on = filters.categoryIds.includes(node.id);
        filters.categoryIds = on
            ? filters.categoryIds.filter((id) => id !== node.id)
            : [...filters.categoryIds, node.id];
        filters.categories = [];
    } else {
        const names = collectCategoryNames(node);
        const active = filters.categories.includes(node.name);
        filters.categories = active
            ? filters.categories.filter((n) => !names.includes(n))
            : [...new Set([...filters.categories, ...names])];
    }
    pagination.offset = 0;
    refreshCurrentView();
}

function removeTagFilter(tagName) {
    const idx = filters.tags.indexOf(tagName);
    if (idx >= 0) {
        filters.tags.splice(idx, 1);
        pagination.offset = 0;
        fetchModels();
    }
}

function removeCategoryFilter(catName) {
    const idx = filters.categories.indexOf(catName);
    if (idx >= 0) {
        filters.categories.splice(idx, 1);
        pagination.offset = 0;
        fetchModels();
    }
}

// Settings wrappers
function openSettings() {
    settingsComposable.openSettings(checkForUpdates, updateInfo);
}

function closeSettings() {
    settingsComposable.closeSettings(showDetail.value);
}

/**
 * True when the event came from somewhere the user is typing.
 *
 * The arrow-key model navigation used to be gated on three specific editing
 * flags, which missed the license field, the add-tag input and the variant
 * search — pressing Left to fix a typo in any of those jumped to a different
 * model and tore the panel down mid-edit. Asking the element is both shorter
 * and complete: it covers every input the panel has now and any added later.
 *
 * @param {EventTarget|null} el
 * @returns {boolean}
 */
function isTypingTarget(el) {
    if (!el || !el.tagName) return false;
    const tag = el.tagName.toUpperCase();
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable;
}

/* ---- Keyboard handler for modals ---- */
function onKeydown(e) {
    // Every dialog built on AppDialog handles its own Escape (capture phase)
    // and stops it there, so only the panels that are not dialogs remain.
    if (e.key === 'Escape') {
        if (showSettings.value) {
            closeSettings();
        } else if (showDetail.value) {
            closeDetail();
        } else if (selectionMode.value) {
            toggleSelectionMode();
        }
    } else if ((e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey && !isTypingTarget(e.target))
        || (e.key.toLowerCase() === 'k' && (e.ctrlKey || e.metaKey))) {
        // "/" or Ctrl/Cmd+K jumps to search from anywhere in the library.
        if (showSettings.value || showDetail.value || document.body.classList.contains('dialog-open')) return;
        const input = document.querySelector('.search-container input');
        if (input) {
            e.preventDefault();
            input.focus();
            input.select();
        }
    } else if (showDetail.value && !isTypingTarget(e.target)
        && !document.body.classList.contains('dialog-open')) {
        // Arrow keys page through the current result list without closing.
        if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
            e.preventDefault();
            navigateModel(1);
        } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
            e.preventDefault();
            navigateModel(-1);
        }
    }
}

// Open the next/prev model in the current result list from the detail panel.
function navigateModel(dir) {
    const list = displayModels.value;
    if (!selectedModel.value || !list.length) return;
    const idx = list.findIndex((m) => m.id === selectedModel.value.id);
    if (idx === -1) return;
    const target = list[idx + dir];
    if (target) viewModel(target);
}

const detailNavPosition = computed(() => {
    const list = displayModels.value;
    if (!selectedModel.value || !list.length) return { index: -1, total: 0 };
    return { index: list.findIndex((m) => m.id === selectedModel.value.id), total: list.length };
});

/* ---- Lifecycle ---- */
// ---- URL state sync -------------------------------------------------
// Search, filters, and the open model serialize to the query string so
// filtered views are shareable and the back button works.

function parseIdList(raw) {
    if (!raw) return [];
    return String(raw).split(',').map((v) => parseInt(v, 10)).filter((n) => Number.isInteger(n));
}

function stateToParams() {
    const p = new URLSearchParams();
    const q = searchQuery.value.trim();
    if (q) p.set('q', q);
    if (filters.format) p.set('format', filters.format);
    if (filters.tags.length) p.set('tags', filters.tags.join(','));
    if (filters.tagMatch !== 'and') p.set('tag_match', filters.tagMatch);
    if (filters.categoryIds.length) p.set('category_ids', filters.categoryIds.join(','));
    if (filters.categories.length) p.set('categories', filters.categories.join(','));
    if (filters.library_id) p.set('library', String(filters.library_id));
    if (filters.collection) p.set('collection', String(filters.collection));
    if (filters.favoritesOnly) p.set('favorites', '1');
    if (filters.duplicatesOnly) p.set('duplicates', '1');
    if (filters.zipPath) p.set('zip', filters.zipPath);
    // The default sort is relevance for a search and date modified otherwise;
    // only a different choice goes into the link.
    if (filters.sortBy !== (q ? 'relevance' : 'updated_at')) p.set('sort', filters.sortBy);
    if (filters.sortOrder !== 'desc') p.set('order', filters.sortOrder);
    if (showDetail.value && selectedModel.value) {
        p.set('model', String(selectedModel.value.id));
    }
    return p;
}

function syncUrl(push = false) {
    const qs = stateToParams().toString();
    if (qs === location.search.replace(/^\?/, '')) return;
    const url = qs ? `?${qs}` : location.pathname;
    if (push) {
        history.pushState(null, '', url);
    } else {
        history.replaceState(null, '', url);
    }
}

function applyUrlState() {
    const p = new URLSearchParams(location.search);
    searchQuery.value = p.get('q') || '';
    filters.format = p.get('format') || '';
    filters.tags = p.get('tags') ? p.get('tags').split(',') : [];
    filters.tagMatch = p.get('tag_match') || 'and';
    filters.categories = p.get('categories') ? p.get('categories').split(',') : [];
    filters.categoryIds = parseIdList(p.get('category_ids'));
    filters.library_id = p.get('library') ? parseInt(p.get('library')) : null;
    filters.collection = p.get('collection') ? parseInt(p.get('collection')) : null;
    filters.favoritesOnly = p.get('favorites') === '1';
    filters.duplicatesOnly = p.get('duplicates') === '1';
    filters.zipPath = p.get('zip') || null;
    // Set in the same tick as the query, before the fetch: the watcher that
    // switches to relevance runs too late for a link opened with ?q=.
    filters.sortBy = p.get('sort') || (p.get('q') ? 'relevance' : 'updated_at');
    filters.sortOrder = p.get('order') || 'desc';
    return p;
}

async function onPopState() {
    const p = applyUrlState();
    pagination.offset = 0;
    await fetchModels();
    const modelId = p.get('model') ? parseInt(p.get('model')) : null;
    if (modelId && selectedModel.value?.id !== modelId) {
        await viewModel({ id: modelId });
    } else if (!modelId && showDetail.value) {
        closeDetail();
    }
}

// One history entry per user action that changes the view; syncUrl
// no-ops when the URL already matches, so restores don't re-push.
watch(filters, () => syncUrl(true), { deep: true });
watch(searchQuery, () => syncUrl(false));
// A search ranks by relevance unless the user picked another sort; leaving
// the search puts the library's default back.
watch(() => !!searchQuery.value.trim(), (searching) => {
    if (searching && filters.sortBy === 'updated_at' && filters.sortOrder === 'desc') {
        filters.sortBy = 'relevance';
    } else if (!searching && filters.sortBy === 'relevance') {
        filters.sortBy = 'updated_at';
        filters.sortOrder = 'desc';
    }
}, { immediate: true });

onMounted(() => {
    const initialParams = applyUrlState();
    fetchSettings();
    fetchLibraries();
    loadFormatCounts();
    fetchModels();
    fetchTags();
    fetchCategories();
    fetchScanStatus();
    fetchJobs();
    fetchSystemStatus();
    fetchCollections();
    fetchFavoritesCount();
    fetchSavedSearches();
    fetchImportCredentials();
    refreshFilaments();
    refreshQueue();
    statusPollTimer = setInterval(fetchSystemStatus, 30000);
    document.addEventListener('keydown', onKeydown);
    window.addEventListener('dragenter', onWindowDragEnter);
    window.addEventListener('dragover', onWindowDragOver);
    window.addEventListener('dragleave', onWindowDragLeave);
    window.addEventListener('drop', onWindowDrop);
    document.addEventListener('paste', onWindowPaste);
    window.addEventListener('popstate', onPopState);
    const initialModel = initialParams.get('model');
    if (initialModel) {
        viewModel({ id: parseInt(initialModel) });
    }
});

// Smart collection form helpers
function createCollectionFromCurrentView() {
    openSmartCollectionModal(); // reset to a fresh smart collection
    const r = smartCollectionForm.rules;
    r.format = filters.format || '';
    r.tags = [...filters.tags];
    r.tagMatch = filters.tagMatch || 'and';
    r.categories = [...filters.categories];
    r.category_ids = [...filters.categoryIds];
    r.library_id = filters.library_id || null;
    r.favoritesOnly = filters.favoritesOnly || false;
    r.duplicatesOnly = filters.duplicatesOnly || false;
    smartCollectionForm.name = searchQuery.value.trim()
        ? `"${searchQuery.value.trim()}"`
        : 'Filtered view';
}

function updateSmartRuleName(val) { smartCollectionForm.name = val; }
function updateSmartRuleColor(val) { smartCollectionForm.color = val; }
function updateSmartRule(key, val) { smartCollectionForm.rules[key] = val; }
function addSmartRuleTag(tag) {
    if (!smartCollectionForm.rules.tags.includes(tag)) {
        smartCollectionForm.rules.tags.push(tag);
    }
}
function removeSmartRuleTag(tag) {
    const idx = smartCollectionForm.rules.tags.indexOf(tag);
    if (idx >= 0) smartCollectionForm.rules.tags.splice(idx, 1);
}
// Numbers are category ids; strings are legacy name rules from older collections.
function addSmartRuleCategory(id) {
    if (!smartCollectionForm.rules.category_ids.includes(id)) {
        smartCollectionForm.rules.category_ids.push(id);
    }
}
function removeSmartRuleCategory(cat) {
    const list = typeof cat === 'number'
        ? smartCollectionForm.rules.category_ids
        : smartCollectionForm.rules.categories;
    const idx = list.indexOf(cat);
    if (idx >= 0) list.splice(idx, 1);
}
async function applyPrintResult(data) {
    if (!selectedModel.value) return;
    selectedModel.value.print_count = data.print_count;
    selectedModel.value.last_printed_at = data.last_printed_at;
    const gridModel = models.value.find((m) => m.id === selectedModel.value.id);
    if (gridModel) {
        gridModel.print_count = data.print_count;
        gridModel.last_printed_at = data.last_printed_at;
    }
}

const printHistory = ref([]);
const printInventory = ref([]);
const modelPlates = ref([]);

async function loadModelPlates(model) {
    modelPlates.value = [];
    const is3mf = (model.file_format || '').toLowerCase() === '3mf';
    if ((model.plate_count || 0) > 1 || is3mf) {
        const data = await apiGetModelPlates(model.id);
        modelPlates.value = data.plates || [];
    }
}

// Per-plate viewer: null = the whole project, else a plate index.
const activePlate = ref(null);
async function selectViewerPlate(index) {
    if (!selectedModel.value || activePlate.value === index) return;
    activePlate.value = index;
    viewerLoading.value = true;
    viewerProgress.value = 0;
    const id = selectedModel.value.id;
    const url = index === null
        ? `/api/models/${id}/file/glb`
        : `/api/models/${id}/plates/${index}/glb`;
    try {
        await loadModel(url, 'glb', { onProgress: (f) => { viewerProgress.value = f; } });
        viewerDecimated.value = true;
        resyncViewerTools();
    } catch (err) {
        showToast('Failed to load plate', 'error');
        console.error('plate load error', err);
    } finally {
        viewerLoading.value = false;
        viewerProgress.value = null;
    }
}

async function loadPrintHistory(modelId) {
    if (!modelId) { printHistory.value = []; return; }
    const { ok, data } = await apiListPrints(modelId);
    printHistory.value = ok ? (data.prints || []) : [];
}

async function logPrint(details = null) {
    if (!selectedModel.value) return;
    try {
        applyPrintResult(await apiLogPrint(selectedModel.value.id, details));
        await loadPrintHistory(selectedModel.value.id);
        if (details && details.filament_id) await refreshFilaments();
        showToast('Marked as printed', 'success');
    } catch {
        showToast('Failed to log print', 'error');
    }
}

async function undoPrint() {
    if (!selectedModel.value) return;
    try {
        applyPrintResult(await apiUndoPrint(selectedModel.value.id));
        await loadPrintHistory(selectedModel.value.id);
        await refreshFilaments();
    } catch {
        showToast('Failed to undo print', 'error');
    }
}

async function deletePrintEntry(printId) {
    if (!selectedModel.value) return;
    const { ok } = await apiDeletePrint(printId);
    if (!ok) { showToast('Failed to delete print', 'error'); return; }
    try {
        const fresh = await apiGetModel(selectedModel.value.id);
        if (fresh) {
            applyPrintResult({
                print_count: fresh.print_count,
                last_printed_at: fresh.last_printed_at,
            });
        }
    } catch { /* ignore refetch failure */ }
    await loadPrintHistory(selectedModel.value.id);
    await refreshFilaments();
}

// Drag-and-drop model cards onto sidebar collections
const draggedModelIds = ref([]);
function onDragModelStart(model) {
    // If the dragged card is part of the current selection, drag them all.
    if (selectionMode.value && selectedModels.has(model.id)) {
        draggedModelIds.value = [...selectedModels];
    } else {
        draggedModelIds.value = [model.id];
    }
}
function onDragModelEnd() {
    draggedModelIds.value = [];
}
async function onDropOnCollection(collectionId) {
    const ids = draggedModelIds.value;
    draggedModelIds.value = [];
    if (!ids.length) return;
    try {
        await apiBulkAddToCollection(ids, collectionId);
        await fetchCollections();
        showToast(`Added ${ids.length} model${ids.length === 1 ? '' : 's'} to collection`, 'success');
    } catch {
        showToast('Failed to add to collection', 'error');
    }
}

async function togglePinCollection(col) {
    try {
        await apiToggleCollectionPin(col.id);
        await fetchCollections();
    } catch {
        showToast('Failed to pin collection', 'error');
    }
}

function editSmartCollection(col) {
    openSmartCollectionModal(col);
}

</script>

<template>
<div class="app-layout">
    <a href="#main" class="skip-link">Skip to models</a>
    <!-- ============================================================
         Navbar
         ============================================================ -->
    <NavBar
        :searchQuery="searchQuery"
        :scanStatus="scanStatus"
        :systemStatus="systemStatus"
        :selectionMode="selectionMode"
        :sidebarOpen="sidebarOpen"
        :queueCount="queueActiveCount"
        @update:searchQuery="searchQuery = $event"
        @update:sidebarOpen="sidebarOpen = $event"
        @openSettings="openSettings"
        @openImportModal="openImportModal"
        @toggleSelectionMode="toggleSelectionMode"
        @openStats="openStats"
        @openFilament="openFilament"
        @openQueue="openQueue"
        @searchInput="onSearchInput"
        @clearSearch="clearSearch"
        @quickScan="quickScan"
    />

    <!-- ============================================================
         Filter bar: facet chips, count, sort and view
         ============================================================ -->
    <FilterBar
        :filters="filters"
        :searching="!!searchQuery.trim()"
        :activeFilters="breadcrumbTrail"
        :hasActiveFilters="hasActiveFilters"
        :allTags="allTags"
        :allCategories="allCategories"
        :libraries="libraries"
        :collections="collections"
        :formatCounts="formatCounts"
        :total="pagination.total"
        :totalFiles="pagination.totalFiles"
        :loading="loading"
        :viewMode="viewMode"
        :gridDensity="gridDensity"
        :searchQuery="searchQuery"
        :aiEnabled="ai.enabled"
        :searchMode="searchMode"
        @setFormatFilter="setFormatFilter"
        @toggleTagFilter="toggleTagFilter"
        @setTagMatch="setTagMatch"
        @toggleCategoryFilter="toggleCategoryFilter"
        @setLibraryFilter="setLibraryFilter"
        @toggleFavoritesFilter="toggleFavoritesFilter"
        @removeFilter="removeBreadcrumb"
        @clearFilters="clearFilters"
        @clearFacet="clearFacet"
        @setSortBy="setSortBy"
        @toggleSortOrder="toggleSortOrder"
        @update:viewMode="viewMode = $event"
        @toggleGridDensity="toggleGridDensity"
        @toggleSearchMode="toggleSearchMode"
        @saveSearch="showSaveSearchModal = true"
        @saveAsCollection="createCollectionFromCurrentView"
    />

    <!-- ============================================================
         Body: Sidebar + Main
         ============================================================ -->
    <div class="app-body">

        <SideBar
            :sidebarOpen="sidebarOpen"
            :filters="filters"
            :hasActiveFilters="hasActiveFilters"
            :collections="collections"
            :favoritesCount="favoritesCount"
            :savedSearches="savedSearches"
            :editingCollectionId="editingCollectionId"
            :editCollectionName="editCollectionName"
            :totalCount="libraryTotal"
            :duplicateGroups="duplicateGroups"
            @update:sidebarOpen="sidebarOpen = $event"
            @update:editCollectionName="editCollectionName = $event"
            @clearFilters="clearFilters"
            @setCollectionFilter="setCollectionFilter"
            @toggleFavoritesFilter="toggleFavoritesFilter"
            @toggleDuplicatesFilter="toggleDuplicatesFilter"
            @openDuplicatesReview="openDuplicatesReview"
            @openCollectionModal="() => openSmartCollectionModal()"
            @editCollection="editSmartCollection"
            @togglePinCollection="togglePinCollection"
            @dropOnCollection="onDropOnCollection"
            @startEditCollection="startEditCollection"
            @saveCollectionName="saveCollectionName"
            @cancelEditCollection="editingCollectionId = null"
            @deleteCollection="deleteCollection"
            @applySavedSearch="applySavedSearch"
            @deleteSavedSearch="deleteSavedSearch"
        />

        <!-- Main Content -->
        <main id="main" tabindex="-1" class="main-content" :class="{ 'has-float': selectionMode }">

            <!-- Scan Progress Banner -->
            <div v-if="scanStatus.scanning" class="scan-banner">
                <div class="spinner spinner-sm"></div>
                <span class="scan-text">Scanning library...</span>
                <div class="scan-progress-bar">
                    <div class="scan-progress-fill" :style="{ width: scanProgress + '%' }"></div>
                </div>
                <span class="scan-stats">
                    {{ scanStatus.processed_files }} / {{ scanStatus.total_files }} files
                </span>
                <button class="btn btn-sm btn-danger scan-cancel-btn" @click="cancelScan" title="Cancel scan">
                    <span v-html="ICONS.close"></span>
                </button>
            </div>

            <!-- Background jobs: one row per running job -->
            <div v-for="job in backgroundJobs" :key="job.key" class="scan-banner" role="status">
                <div class="spinner spinner-sm"></div>
                <span class="scan-text">{{ job.label }}…</span>
                <div class="scan-progress-bar">
                    <div class="scan-progress-fill" :style="{ width: jobPercent(job) + '%' }"></div>
                </div>
                <span class="scan-stats">{{ job.completed.toLocaleString() }} / {{ job.total.toLocaleString() }}</span>
            </div>

            <!-- Loading State (list view uses a spinner; grid uses skeleton cards) -->
            <div v-if="loading && models.length === 0 && viewMode === 'list'" class="loading-overlay">
                <div class="spinner"></div>
                <span>Loading models...</span>
            </div>

            <!-- Empty State -->
            <div v-else-if="!loading && models.length === 0" class="empty-state">
                <div class="empty-icon" v-html="ICONS.cube"></div>
                <div class="empty-title">No models found</div>
                <div class="empty-message" v-if="searchQuery">
                    No results for "{{ searchQuery }}". Try a different search term or adjust your filters.
                </div>
                <div class="empty-message" v-else-if="hasActiveFilters">
                    No models match the current filters.
                </div>
                <div class="empty-message" v-else-if="!hasLibraries">
                    Get started by adding a library. Point YASTL at a local directory containing your 3D model files.
                </div>
                <div class="empty-message" v-else>
                    Your library is empty. Scan your folders to find 3D models, or use Import to add files.
                </div>
                <button v-if="searchQuery || hasActiveFilters"
                        class="btn btn-primary"
                        @click="clearAllFilters">
                    <span v-html="ICONS.close"></span>
                    Clear search &amp; filters
                </button>
                <div v-else-if="!hasLibraries" class="onboarding-form">
                    <input v-model="newLibName" type="text" class="form-input" aria-label="Library name"
                           placeholder="Library name (e.g. My 3D Models)"
                           @keydown.enter="onboardAddFolder">
                    <input v-model="newLibPath" type="text" class="form-input" aria-label="Folder path on the server"
                           placeholder="/path/to/your/models"
                           @keydown.enter="onboardAddFolder">
                    <button class="btn btn-primary"
                            :disabled="addingLibrary || !newLibName.trim() || !newLibPath.trim()"
                            @click="onboardAddFolder">
                        <span v-html="ICONS.plus"></span>
                        {{ addingLibrary ? 'Adding…' : 'Add folder &amp; scan' }}
                    </button>
                </div>
                <button v-else-if="!searchQuery && !hasActiveFilters && hasLibraries"
                        class="btn btn-primary"
                        @click="triggerScan"
                        :disabled="scanStatus.scanning">
                    <span v-html="ICONS.refresh"></span>
                    Scan library
                </button>
            </div>

            <!-- ============================================================
                 Model Grid / List
                 ============================================================ -->
            <ModelGrid
                v-else
                :models="displayModels"
                :viewMode="viewMode"
                :selectionMode="selectionMode"
                :selectedModels="selectedModels"
                :thumbnailMode="thumbnailMode"
                :collectionCardTint="collectionCardTint"
                :loading="loading"
                :density="gridDensity"
                @viewModel="viewModel"
                @toggleSelect="toggleModelSelection"
                @toggleFavorite="toggleFavorite"
                @expandZipGroup="setZipFilter"
                @filterByTag="filterByTag"
                @dragStart="onDragModelStart"
                @dragEnd="onDragModelEnd"
            />

            <!-- Load More / Pagination Info -->
            <!-- Infinite scroll: the marker loads the next page as it nears the
                 viewport; the button stays as a fallback for keyboard use and
                 for retrying after a failed load. -->
            <div v-if="models.length > 0" ref="loadMoreSentinel" class="load-more" aria-live="polite">
                <template v-if="loading">
                    <div class="spinner spinner-sm"></div>
                    <span>Loading more…</span>
                </template>
                <template v-else-if="loadMoreFailed">
                    <span>Couldn't load more models.</span>
                    <button class="btn btn-secondary btn-sm" @click="loadMore">Try again</button>
                </template>
                <template v-else-if="hasMore">
                    <span>{{ shownCount.toLocaleString() }} of {{ pagination.total.toLocaleString() }}</span>
                    <button class="btn btn-ghost btn-sm" @click="loadMore">Load more</button>
                </template>
                <span v-else-if="pagination.total > pagination.limit">All {{ pagination.total.toLocaleString() }} shown</span>
            </div>
        </main>
    </div>

    <!-- ============================================================
         Detail Modal / Overlay
         ============================================================ -->
    <DetailPanel
        :selectedModel="selectedModel"
        :showDetail="showDetail"
        :viewerLoading="viewerLoading"
        :viewerFailed="viewerFailed"
        @retryViewer="selectedModel && openRelatedModel(selectedModel.id)"
        :viewerProgress="viewerProgress"
        :viewerDecimated="viewerDecimated"
        :navIndex="detailNavPosition.index"
        :navTotal="detailNavPosition.total"
        :viewerClipping="viewerClipping"
        :viewerClipPos="viewerClipPos"
        :viewerOrtho="viewerOrtho"
        :viewerRenderMode="viewerRenderMode"
        :viewerMeasuring="viewerMeasuring"
        :viewerMeasuredMm="viewerMeasuredMm"
        :editName="editName"
        :editDesc="editDesc"
        :editSourceUrl="editSourceUrl"
        :isEditingName="isEditingName"
        :isEditingDesc="isEditingDesc"
        :isEditingSourceUrl="isEditingSourceUrl"
        :editLicense="editLicense"
        :isEditingLicense="isEditingLicense"
        :tagSuggestions="tagSuggestions"
        :relatedTags="relatedTags"
        :modelDocs="modelDocs"
        :tagSuggestionsLoading="tagSuggestionsLoading"
        :newTagInput="newTagInput"
        :allTags="allTags"
        :allCategories="allCategories"
        :collections="collections"
        :printHistory="printHistory"
        :filaments="filaments"
        :modelPlates="modelPlates"
        :activePlate="activePlate"
        :aiEnabled="ai.enabled"
        :aiTagging="aiTagging"
        :relatedModels="relatedModels"
        :variantCandidates="variantCandidates"
        :variantPickerOpen="variantPickerOpen"
        :variantQuery="variantQuery"
        :variantSearching="variantSearching"
        :detailTab="detailTab"
        :showFileDetails="showFileDetails"
        :bedConfig="bedConfig"
        :bedVisible="bedVisible"
        :bedFits="bedFits"
        :preferredSlicer="preferredSlicer"
        @close="closeDetail"
        @update:detailTab="detailTab = $event"
        @update:showFileDetails="showFileDetails = $event"
        @update:editName="editName = $event"
        @update:editDesc="editDesc = $event"
        @update:editSourceUrl="editSourceUrl = $event"
        @update:isEditingName="isEditingName = $event"
        @update:isEditingDesc="isEditingDesc = $event"
        @update:isEditingSourceUrl="isEditingSourceUrl = $event"
        @update:editLicense="editLicense = $event"
        @update:isEditingLicense="isEditingLicense = $event"
        @update:newTagInput="newTagInput = $event"
        @saveName="saveName"
        @saveDesc="saveDesc"
        @saveSourceUrl="saveSourceUrl"
        @startEditName="startEditName"
        @startEditDesc="startEditDesc"
        @startEditSourceUrl="startEditSourceUrl"
        @saveLicense="saveLicense"
        @startEditLicense="startEditLicense"
        @resetView="handleResetView"
        @toggleFavorite="toggleFavorite"
        @openAddToCollection="openAddToCollection"
        @removeModelFromCollection="removeModelFromCollection"
        @addTag="addTag"
        @removeTag="removeTag"
        @fetchTagSuggestions="fetchTagSuggestions"
        @applyTagSuggestion="applyTagSuggestion"
        @renameModelFile="renameModelFile"
        @deleteModel="deleteModel"
        @toggleBed="toggleBed"
        @openRelatedModel="openRelatedModel"
        @openVariant="openVariant"
        @linkVariant="linkVariant"
        @unlinkVariant="unlinkVariant"
        @searchVariants="searchVariants"
        @update:variantPickerOpen="variantPickerOpen = $event"
        @update:variantQuery="variantQuery = $event"
        @filterByTag="filterByTag"
        @loadFullResolution="loadFullResolution"
        @navigate="navigateModel"
        @setView="setViewPreset"
        @setRenderMode="setViewerRenderMode"
        @toggleClipping="toggleClipping"
        @setClipPosition="onClipPosition"
        @toggleOrtho="toggleViewerOrtho"
        @toggleMeasuring="toggleMeasuring"
        @logPrint="logPrint"
        @undoPrint="undoPrint"
        @deletePrint="deletePrintEntry"
        @aiTagModel="aiTagModel"
        @addToQueue="addToQueue(selectedModel)"
        @selectPlate="selectViewerPlate"
        @clearAutoTags="clearAutoTags"
        @regenerateThumbnail="regenerateThumbnail"
    />

    <!-- ============================================================
         Settings Modal
         ============================================================ -->
    <SettingsModal
        @restartApp="restartApp"
        :showSettings="showSettings"
        :libraries="libraries"
        :newLibName="newLibName"
        :newLibPath="newLibPath"
        :addingLibrary="addingLibrary"
        :thumbnailMode="thumbnailMode"
        :regeneratingThumbnails="regeneratingThumbnails"
        :regenProgress="regenProgress"
        :generatingPreviews="generatingPreviews"
        :previewProgress="previewProgress"
        :scanIntervalMinutes="scanIntervalMinutes"
        :webhookUrl="webhookUrl"
        :preview-detail="previewDetail"
        :connect="connect"
        :connect-full-token="connectFullToken"
        :ai="ai"
        :aiTesting="aiTesting"
        :aiTestResult="aiTestResult"
        :buildingEmbeddings="buildingEmbeddings"
        :embedProgress="embedProgress"
        :aiTaggingAll="aiTaggingAll"
        :aiTagProgress="aiTagProgress"
        :autoTagging="autoTagging"
        :autoTagProgress="autoTagProgress"
        :extractingMetadata="extractingMetadata"
        :metadataProgress="metadataProgress"
        :updateInfo="updateInfo"
        :scanStatus="scanStatus"
        :importCredentials="importCredentials"
        :credentialInputs="credentialInputs"
        :bedConfig="bedConfig"
        :bedPreset="bedPreset"
        :colorTheme="colorTheme"
        :favoritesFirst="favoritesFirst"
        :collectionCardTint="collectionCardTint"
        :preferredSlicer="preferredSlicer"
        :autoTagOnScan="autoTagOnScan"
        :lastSavedAt="settingsLastSavedAt"
        @close="closeSettings"
        @update:newLibName="newLibName = $event"
        @update:newLibPath="newLibPath = $event"
        @addLibrary="addLibrary"
        @deleteLibrary="deleteLibrary"
        @triggerScan="triggerScan"
        @scanLibrary="scanLibrary"
        @setThumbnailMode="setThumbnailMode"
        @regenerateThumbnails="regenerateThumbnails"
        @generatePreviews="generatePreviews"
        @setScanInterval="setScanInterval"
        @setWebhookUrl="setWebhookUrl"
        @testWebhook="testWebhook"
        @setPreviewDetail="setPreviewDetail"
        @saveConnectSettings="saveConnectSettings"
        @rotateConnectToken="rotateConnectToken"
        @copyText="copyText"
        @saveAiSettings="saveAiSettings"
        @testAi="testAiConnection"
        @buildEmbeddings="buildEmbeddings"
        @aiAutoTagAll="aiAutoTagAll"
        @autoTagAll="autoTagAll"
        @extractMetadata="extractMetadata"
        @cleanupTags="cleanupTags"
        @checkForUpdates="checkForUpdates"
        @applyUpdate="applyUpdate"
        @saveImportCredential="saveImportCredential"
        @deleteImportCredential="deleteImportCredential"
        @updateCredentialInput="(site, val) => credentialInputs[site] = val"
        @setBedPreset="setBedPreset"
        @updateBedConfig="updateBedConfig"
        @saveBedSettings="saveBedSettings"
        @setColorTheme="setColorTheme"
        @toggleFavoritesFirst="handleToggleFavoritesFirst"
        @toggleCollectionCardTint="toggleCollectionCardTint"
        @setPreferredSlicer="setPreferredSlicer"
        @toggleAutoTagOnScan="toggleAutoTagOnScan"
    />

    <!-- ============================================================
         Stats Modal
         ============================================================ -->
    <StatsModal
        :showStats="showStats"
        :stats="statsData"
        :statsLoading="statsLoading"
        :statsError="statsError"
        @retry="openStats"
        :systemStatus="systemStatus"
        :printInventory="printInventory"
        @close="closeStats"
        @filter="onStatsFilter"
        @openModel="openModelFromStats"
    />

    <FilamentModal
        :showFilament="showFilament"
        :filaments="filaments"
        :saving="filamentSaving"
        @close="closeFilament"
        @save="saveFilament"
        @delete="deleteFilamentRow"
    />

    <QueueModal
        :showQueue="showQueue"
        :queue="queue"
        @close="closeQueue"
        @updateItem="updateQueueItem"
        @removeItem="removeQueueItem"
        @reorder="reorderQueue"
        @openModel="openModelFromQueue"
    />

    <DuplicatesModal
        :show="showDuplicates"
        :confirmFn="showConfirm"
        @close="showDuplicates = false"
        @changed="onDuplicatesChanged"
    />

    <!-- ============================================================
         Selection Bar
         ============================================================ -->
    <SelectionBar
        :selectionMode="selectionMode"
        :selectedModels="selectedModels"
        :total="selectableCount"
        @selectAll="selectAll"
        @deselectAll="deselectAll"
        @bulkFavorite="bulkFavorite"
        @showBulkTagModal="showBulkTagModal = true"
        @bulkAutoTag="bulkAutoTag"
        @openBulkAddToCollection="openBulkAddToCollection"
        @bulkDelete="bulkDelete"
        @exit="toggleSelectionMode"
    />

    <!-- Phone: Import lives on a floating button, in thumb reach. -->
    <button v-if="!selectionMode" class="fab-import" :class="{ 'fab-hidden': sidebarOpen }" @click="openImportModal()" title="Import models">
        <span v-html="ICONS.plus"></span><span>Import</span>
    </button>

    <!-- Drop anywhere to import -->
    <div v-if="fileDragActive" class="drop-anywhere" aria-hidden="true">
        <div class="drop-anywhere-inner">
            <span class="drop-anywhere-icon" v-html="ICONS.upload"></span>
            <strong>Drop to import</strong>
            <span>into {{ importDestinationName }}</span>
        </div>
    </div>

    <!-- ============================================================
         Collection Modals
         ============================================================ -->
    <CollectionModal
        :show="showAddToCollectionModal"
        :collections="collections"
        :COLLECTION_COLORS="COLLECTION_COLORS"
        :inlineNewCollection="inlineNewCollection"
        @close="showAddToCollectionModal = false"
        @handleCollectionSelect="handleCollectionSelect"
        @startInlineNewCollection="startInlineNewCollection"
        @confirmInlineNewCollection="confirmInlineNewCollection"
        @cancelInlineNewCollection="cancelInlineNewCollection"
        @updateInlineNewCollectionName="inlineNewCollection.name = $event"
        @updateInlineNewCollectionColor="inlineNewCollection.color = $event"
    />

    <!-- ============================================================
         Collection Modal (unified — supports optional smart rules)
         ============================================================ -->
    <SmartCollectionModal
        :show="showSmartCollectionModal"
        :form="smartCollectionForm"
        :editing="editingSmartCollection"
        :allTags="allTags"
        :allCategories="allCategories"
        :libraries="libraries"
        :COLLECTION_COLORS="COLLECTION_COLORS"
        @close="showSmartCollectionModal = false"
        @save="saveSmartCollection"
        @updateName="updateSmartRuleName"
        @updateColor="updateSmartRuleColor"
        @updateRule="updateSmartRule"
        @addRuleTag="addSmartRuleTag"
        @removeRuleTag="removeSmartRuleTag"
        @addRuleCategory="addSmartRuleCategory"
        @removeRuleCategory="removeSmartRuleCategory"
    />

    <!-- ============================================================
         Save Search Modal
         ============================================================ -->
    <AppDialog :show="showSaveSearchModal" title="Save search" size="sm" @close="showSaveSearchModal = false">
        <form id="save-search-form" @submit.prevent="saveCurrentSearch">
            <label class="form-label" for="save-search-name">Name</label>
            <input id="save-search-name" class="form-input" v-model="saveSearchName" placeholder="e.g. Dragons in 3MF">
        </form>
        <template #footer>
            <button class="btn btn-secondary" @click="showSaveSearchModal = false">Cancel</button>
            <button type="submit" form="save-search-form" class="btn btn-primary">Save</button>
        </template>
    </AppDialog>

    <!-- ============================================================
         Import Modal
         ============================================================ -->
    <ImportModal
        :showImportModal="showImportModal"
        :importMode="importMode"
        :importUrls="importUrls"
        :importLibraryId="importLibraryId"
        :importSubfolder="importSubfolder"
        :importRunning="importRunning"
        :importDone="importDone"
        :importPreview="importPreview"
        :importProgress="importProgress"
        :uploadFiles="uploadFiles"
        :uploadResults="uploadResults"
        :uploadTags="uploadTags"
        :uploadTagSuggestions="uploadTagSuggestions"
        :uploadCollectionId="uploadCollectionId"
        :uploadName="uploadName"
        :uploadSourceUrl="uploadSourceUrl"
        :uploadDescription="uploadDescription"
        :uploadZipMeta="uploadZipMeta"
        :libraries="libraries"
        :collections="collections"
        :inlineNewCollection="inlineNewCollection"
        :COLLECTION_COLORS="COLLECTION_COLORS"
        @close="closeImportModal"
        @update:importMode="importMode = $event"
        @setImportUrls="setImportUrls"
        @clearFiles="clearUploadFiles"
        @update:importLibraryId="importLibraryId = $event"
        @update:importSubfolder="importSubfolder = $event"
        @update:uploadTags="uploadTags = $event"
        @update:uploadCollectionId="uploadCollectionId = $event"
        @update:uploadName="uploadName = $event"
        @update:uploadSourceUrl="uploadSourceUrl = $event"
        @update:uploadDescription="uploadDescription = $event"
        @previewImportUrl="previewImportUrl"
        @startImport="startImport"
        @onFilesSelected="onFilesSelected"
        @startUpload="startUpload"
        @addUploadTagSuggestion="addUploadTagSuggestion"
        @startInlineNewCollection="startInlineNewCollection"
        @confirmInlineNewCollection="confirmInlineNewCollection"
        @cancelInlineNewCollection="cancelInlineNewCollection"
        @updateInlineNewCollectionName="inlineNewCollection.name = $event"
        @updateInlineNewCollectionColor="inlineNewCollection.color = $event"
    />

    <!-- ============================================================
         Bulk Tag Modal
         ============================================================ -->
    <AppDialog :show="showBulkTagModal" :title="`Tag ${selectedModels.size} model${selectedModels.size === 1 ? '' : 's'}`"
               size="sm" @close="showBulkTagModal = false">
        <form id="bulk-tag-form" @submit.prevent="bulkTagInput.trim() && bulkAddTags()">
            <label class="form-label" for="bulk-tag-input">Tags, separated by commas</label>
            <input id="bulk-tag-input" type="text" class="form-input" v-model="bulkTagInput"
                   placeholder="figurine, fantasy, painted">
        </form>
        <template #footer>
            <button class="btn btn-secondary" @click="showBulkTagModal = false">Cancel</button>
            <button type="submit" form="bulk-tag-form" class="btn btn-primary" :disabled="!bulkTagInput.trim()">Add tags</button>
        </template>
    </AppDialog>

    <!-- ============================================================
         Confirm Dialog
         ============================================================ -->
    <ConfirmDialog
        :visible="confirmVisible"
        :title="confirmTitle"
        :message="confirmMessage"
        :action="confirmAction"
        :danger="confirmDanger"
        @confirm="onConfirm"
        @cancel="onCancel"
    />

    <!-- ============================================================
         Toast Notifications
         ============================================================ -->
    <TransitionGroup name="toast" tag="div" class="toast-container" role="status" aria-live="polite">
        <div v-for="toast in toasts" :key="toast.id"
             class="toast" :class="'toast-' + toast.type" :role="toast.type === 'error' ? 'alert' : null">
            <span class="toast-icon" v-html="toastIcon(toast.type)"></span>
            <span class="toast-msg">{{ toast.message }}</span>
            <button class="toast-close" @click="dismissToast(toast.id)" aria-label="Dismiss" title="Dismiss" v-html="ICONS.close"></button>
        </div>
    </TransitionGroup>
</div>
</template>

<style>
@import './styles/base.css';
@import './styles/layout.css';
@import './styles/components.css';
@import './styles/cards.css';
@import './styles/detail-panel.css';
@import './styles/features.css';
@import './styles/dialog.css';
@import './styles/shell.css';
@import './styles/responsive.css';
</style>
