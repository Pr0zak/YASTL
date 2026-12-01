/**
 * useModelDetail - the model open in the detail panel: which model it is,
 * opening and closing it (with the viewSeq token that keeps a late response
 * for a model the user already left off the panel), the inline edit fields,
 * tabs, tags and tag suggestions, related models and tags, docs, variants,
 * print history and 3MF plates, the edit/rename/thumbnail/delete actions,
 * and next/previous navigation through the result list.
 *
 * Moved out of App.vue unchanged; App passes in what it owns (the library
 * list it keeps in step, URL sync, smart-collection enrichment, tag and
 * filament refreshes, the settings page, dialogs) and the parts of the
 * viewer controller the panel drives.
 *
 * @param {object} deps
 * @param {import('vue').Ref<Array>} deps.models   the loaded library list
 * @param {object} deps.pagination                 reactive paging (total)
 * @param {Function} deps.updateModelInList
 * @param {Function} deps.enrichWithSmartCollections
 * @param {() => Array} deps.getDisplayModels      the list arrow keys page through
 * @param {Function} deps.fetchTags
 * @param {Function} deps.refreshFilaments
 * @param {Function} deps.syncUrl
 * @param {() => boolean} deps.isSettingsOpen
 * @param {Function} deps.showToast
 * @param {Function} deps.showConfirm
 * @param {import('vue').Ref} deps.activePlate       viewer controller state
 * @param {import('vue').Ref<boolean>} deps.bedVisible
 * @param {import('vue').Ref<boolean>} deps.viewerLoading
 * @param {import('vue').Ref<boolean>} deps.viewerFailed
 * @param {Function} deps.disposeViewer
 * @param {Function} deps.loadViewerForModel
 */
import { ref, computed, nextTick } from 'vue';
import { debounce } from '../search.js';
import {
    apiGetModel,
    apiGetModelPlates,
    apiUpdateModel,
    apiDeleteModel,
    apiRenameModelFile,
    apiAddTagsToModel,
    apiRemoveTagFromModel,
    apiSuggestTags,
    apiRegenerateThumbnail,
    apiGetRelatedModels,
    apiLogPrint,
    apiUndoPrint,
    apiListPrints,
    apiDeletePrint,
    apiGetRelatedTags,
    apiGetModelDocs,
    apiClearAutoTags,
    apiAiTagModel,
    apiGetVariantCandidates,
    apiLinkVariant,
    apiUnlinkVariant,
} from '../api.js';

export function useModelDetail({
    models, pagination, updateModelInList, enrichWithSmartCollections,
    getDisplayModels, fetchTags, refreshFilaments, syncUrl, isSettingsOpen,
    showToast, showConfirm,
    activePlate, bedVisible, viewerLoading, viewerFailed,
    disposeViewer, loadViewerForModel,
}) {
    const selectedModel = ref(null);

    const showDetail = ref(false);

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
            if (!isOpenModel(modelId)) return;
            relatedTags.value = data.suggestions || [];
        }).catch(() => { if (isOpenModel(modelId)) relatedTags.value = []; });
    }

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

    /* ==============================================================
       Tag Suggestions
       ============================================================== */

    async function fetchTagSuggestions() {
        if (!selectedModel.value) return;
        const id = selectedModel.value.id;
        tagSuggestionsLoading.value = true;
        tagSuggestions.value = [];
        try {
            const data = await apiSuggestTags(id);
            if (!isOpenModel(id)) return;
            tagSuggestions.value = data.suggestions || [];
        } catch (e) {
            console.error('fetchTagSuggestions error:', e);
        } finally {
            tagSuggestionsLoading.value = false;
        }
    }

    async function applyTagSuggestion(tag) {
        const id = selectedModel.value?.id;
        newTagInput.value = tag;
        await addTag();
        if (!isOpenModel(id)) return;
        tagSuggestions.value = tagSuggestions.value.filter(t => t !== tag);
    }

    // Monotonic token: rapid open/close/open leaves async work from the
    // previous model in flight — stale callbacks must not touch the panel.
    let viewSeq = 0;

    /**
     * True while the model with this id is still the one open in the panel.
     * Work started from the panel checks it after every await: by then the
     * user may have arrowed to another model, opened a related one or closed
     * the panel, and a late response must not land on what they see now.
     * Writes keyed by id elsewhere (the grid card, the tag list) still run.
     */
    function isOpenModel(id) {
        return id != null && selectedModel.value?.id === id;
    }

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
        // Print history is no longer shown in the panel, so it is not fetched.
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

        await loadViewerForModel(selectedModel.value, () => seq === viewSeq);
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
            if (isOpenModel(targetId)) variantCandidates.value = [];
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
        const id = selectedModel.value.id;
        try {
            const updated = await apiLinkVariant(id, variantId);
            if (isOpenModel(id)) {
                selectedModel.value = enrichWithSmartCollections(updated);
                variantQuery.value = '';
                variantCandidates.value = [];
                variantPickerOpen.value = false;
            }
            showToast('Variant linked', 'success');
        } catch (e) {
            showToast(e.message || 'Failed to link variant', 'error');
        }
    }

    async function unlinkVariant(variantId) {
        if (!selectedModel.value) return;
        const id = selectedModel.value.id;
        try {
            const updated = await apiUnlinkVariant(id, variantId);
            if (isOpenModel(id)) selectedModel.value = enrichWithSmartCollections(updated);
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
        if (!isSettingsOpen()) {
            document.body.classList.remove('modal-open');
        }
    }

    async function addTag() {
        const tag = newTagInput.value.trim();
        if (!tag || !selectedModel.value) return;
        try {
            const id = selectedModel.value.id;
            const updated = await apiAddTagsToModel(id, [tag]);
            if (isOpenModel(id)) {
                selectedModel.value = updated;
                newTagInput.value = '';
            }
            updateModelInList(updated);
            fetchTags();
            fetchRelatedTags(updated.id);
            showToast(`Tag "${tag}" added`);
        } catch (err) {
            showToast(err.message || 'Failed to add tag', 'error');
        }
    }

    async function clearAutoTags() {
        if (!selectedModel.value) return;
        const id = selectedModel.value.id;
        try {
            const data = await apiClearAutoTags(id);
            if (isOpenModel(id)) selectedModel.value = data.model;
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
        const id = selectedModel.value.id;
        aiTagging.value = true;
        try {
            const data = await apiAiTagModel(id);
            if (isOpenModel(id)) selectedModel.value = data.model;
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
        const id = selectedModel.value.id;
        try {
            await apiRemoveTagFromModel(id, tagName);
            // The tag list below is the open model's; if the user moved on,
            // filtering it would strip a same-named tag from another model.
            if (isOpenModel(id)) {
                selectedModel.value.tags = (selectedModel.value.tags || []).filter(
                    (t) => t !== tagName
                );
                updateModelInList(selectedModel.value);
            }
            fetchTags();
            fetchRelatedTags(id);
        } catch (err) {
            showToast('Failed to remove tag', 'error');
        }
    }

    async function updateModel(modelId, data) {
        if (!modelId) return;
        try {
            const updated = await apiUpdateModel(modelId, data);
            if (isOpenModel(modelId)) {
                selectedModel.value = updated;
                editName.value = updated.name || '';
                editDesc.value = updated.description || '';
                editSourceUrl.value = updated.source_url || '';
                editLicense.value = updated.license || '';
            }
            updateModelInList(updated);
            showToast('Model updated');
        } catch (err) {
            showToast(err.message || 'Failed to update model', 'error');
        }
        // The edit flags are the panel's; another model's edit may be open now.
        if (!isOpenModel(modelId)) return;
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
            if (isOpenModel(model.id)) selectedModel.value = updated;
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
            if (isOpenModel(model.id)) selectedModel.value = updated;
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
            if (showDetail.value && isOpenModel(model.id)) closeDetail();
            showToast(result.file_deleted ? 'Model and file deleted from disk' : 'Model removed from library');
        } catch (err) {
            showToast(err.message || 'Failed to delete model', 'error');
        }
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

    // Open the next/prev model in the current result list from the detail panel.
    function navigateModel(dir) {
        const list = getDisplayModels();
        if (!selectedModel.value || !list.length) return;
        const idx = list.findIndex((m) => m.id === selectedModel.value.id);
        if (idx === -1) return;
        const target = list[idx + dir];
        if (target) viewModel(target);
    }

    const detailNavPosition = computed(() => {
        const list = getDisplayModels();
        if (!selectedModel.value || !list.length) return { index: -1, total: 0 };
        return { index: list.findIndex((m) => m.id === selectedModel.value.id), total: list.length };
    });

    async function applyPrintResult(data, modelId = selectedModel.value?.id) {
        if (modelId == null) return;
        // The panel's copy only while that model is still open; the grid card
        // by id either way.
        if (isOpenModel(modelId)) {
            selectedModel.value.print_count = data.print_count;
            selectedModel.value.last_printed_at = data.last_printed_at;
        }
        const gridModel = models.value.find((m) => m.id === modelId);
        if (gridModel) {
            gridModel.print_count = data.print_count;
            gridModel.last_printed_at = data.last_printed_at;
        }
    }

    const printHistory = ref([]);
    const modelPlates = ref([]);

    async function loadModelPlates(model) {
        modelPlates.value = [];
        const is3mf = (model.file_format || '').toLowerCase() === '3mf';
        if ((model.plate_count || 0) > 1 || is3mf) {
            const data = await apiGetModelPlates(model.id);
            if (!isOpenModel(model.id)) return;
            modelPlates.value = data.plates || [];
        }
    }

    // Per-plate viewer: null = the whole project, else a plate index.
    async function loadPrintHistory(modelId) {
        if (!modelId) { printHistory.value = []; return; }
        const { ok, data } = await apiListPrints(modelId);
        if (!isOpenModel(modelId)) return;
        printHistory.value = ok ? (data.prints || []) : [];
    }

    async function logPrint(details = null) {
        if (!selectedModel.value) return;
        const id = selectedModel.value.id;
        try {
            applyPrintResult(await apiLogPrint(id, details), id);
            await loadPrintHistory(id);
            if (details && details.filament_id) await refreshFilaments();
            showToast('Marked as printed', 'success');
        } catch {
            showToast('Failed to log print', 'error');
        }
    }

    async function undoPrint() {
        if (!selectedModel.value) return;
        const id = selectedModel.value.id;
        try {
            applyPrintResult(await apiUndoPrint(id), id);
            await loadPrintHistory(id);
            await refreshFilaments();
        } catch {
            showToast('Failed to undo print', 'error');
        }
    }

    async function deletePrintEntry(printId) {
        if (!selectedModel.value) return;
        const id = selectedModel.value.id;
        const { ok } = await apiDeletePrint(printId);
        if (!ok) { showToast('Failed to delete print', 'error'); return; }
        try {
            const fresh = await apiGetModel(id);
            if (fresh) {
                applyPrintResult({
                    print_count: fresh.print_count,
                    last_printed_at: fresh.last_printed_at,
                }, id);
            }
        } catch { /* ignore refetch failure */ }
        await loadPrintHistory(id);
        await refreshFilaments();
    }

    return {
        selectedModel,
        showDetail,
        newTagInput,
        tagSuggestions,
        tagSuggestionsLoading,
        relatedModels,
        relatedTags,
        modelDocs,
        variantPickerOpen,
        variantQuery,
        variantCandidates,
        variantSearching,
        fetchRelatedTags,
        editName,
        editDesc,
        editSourceUrl,
        editLicense,
        isEditingName,
        isEditingDesc,
        isEditingSourceUrl,
        isEditingLicense,
        detailTab,
        showFileDetails,
        fetchTagSuggestions,
        applyTagSuggestion,
        viewModel,
        openRelatedModel,
        openVariant,
        debouncedVariantSearch,
        searchVariants,
        linkVariant,
        unlinkVariant,
        closeDetail,
        addTag,
        clearAutoTags,
        aiTagging,
        aiTagModel,
        removeTag,
        updateModel,
        renameModelFile,
        regenerateThumbnail,
        deleteModel,
        saveName,
        saveDesc,
        startEditName,
        startEditDesc,
        saveSourceUrl,
        startEditSourceUrl,
        saveLicense,
        startEditLicense,
        navigateModel,
        detailNavPosition,
        applyPrintResult,
        printHistory,
        modelPlates,
        loadModelPlates,
        loadPrintHistory,
        logPrint,
        undoPrint,
        deletePrintEntry,
    };
}
