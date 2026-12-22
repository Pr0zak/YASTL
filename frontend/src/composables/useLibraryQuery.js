/**
 * useLibraryQuery - the library list and the query behind it: the loaded
 * models, filters, sort, paging and infinite scroll, the search box, the
 * filter setters, the breadcrumb trail, and the switch to relevance sort
 * while a search is active.
 *
 * Moved out of App.vue unchanged; App passes in what it owns (the search
 * box, collections, libraries, categories, AI and favourites settings, the
 * open panels, toasts). URL sync stays in App as the glue between the
 * library and the detail panel.
 *
 * @param {object} deps
 * @param {import('vue').Ref<string>} deps.searchQuery   search box text (read and written)
 * @param {import('vue').Ref<string>} deps.searchMode    'keyword' | 'semantic'
 * @param {object} deps.ai                               reactive AI settings (ai.enabled)
 * @param {import('vue').Ref<boolean>} deps.favoritesFirst
 * @param {import('vue').Ref<Array>} deps.collections
 * @param {import('vue').Ref<Array>} deps.libraries
 * @param {import('vue').Ref<Array>} deps.allCategories  category tree
 * @param {Function} deps.showToast
 * @param {Function} deps.closeSidebarIfMobile
 * @param {() => boolean} deps.isDetailOpen              detail panel showing
 * @param {() => boolean} deps.isSettingsOpen            settings page showing
 * @param {Function} deps.closeDetail
 */
import { ref, reactive, computed, watch, nextTick } from 'vue';
import { debounce } from '../search.js';
import { apiGetModels, apiSearchModels } from '../api.js';

export function useLibraryQuery({
    searchQuery, searchMode, ai, favoritesFirst,
    collections, libraries, allCategories,
    showToast, closeSidebarIfMobile,
    isDetailOpen, isSettingsOpen, closeDetail,
}) {
    const models = ref([]);

    const loading = ref(false);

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

    /** What an unfiltered view returns, for "All models" and the "of N" beside a
     *  filtered count. Not the raw model count: the grid groups zip archives into
     *  one card, so summing the format histogram reported 2,444 where the grid
     *  showed 1,241 for the same view. Captured from the last unfiltered fetch so
     *  the two numbers are the same number. */
    const libraryTotal = ref(0);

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
        if (isDetailOpen() || isSettingsOpen()) return;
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
            trail.push({ type: 'favorites', label: 'Favourites' });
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

    /* ==============================================================
       Duplicate filter toggle
       ============================================================== */

    function toggleDuplicatesFilter() {
        closeSidebarIfMobile();
        filters.duplicatesOnly = !filters.duplicatesOnly;
        pagination.offset = 0;
        fetchModels();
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
        closeSidebarIfMobile();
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
        // The search text stays, so its results go back to relevance.
        filters.sortBy = searchQuery.value.trim() ? 'relevance' : 'updated_at';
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

    async function loadMore() {
        if (loading.value || !hasMore.value) return;
        loadMoreFailed.value = false;
        pagination.offset += pagination.limit;
        if (searchQuery.value.trim()) {
            await searchModels(true);
        } else {
            await fetchModels(true);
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

    function toggleFavoritesFilter() {
        closeSidebarIfMobile();
        filters.favoritesOnly = !filters.favoritesOnly;
        pagination.offset = 0;
        fetchModels();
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

    // Click a tag chip anywhere → add it to the active tag filter (and, from
    // the detail panel, drop back to the grid to show the results).
    function filterByTag(tagName) {
        if (!filters.tags.includes(tagName)) {
            filters.tags.push(tagName);
            pagination.offset = 0;
            fetchModels();
        }
        if (isDetailOpen()) closeDetail();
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

    return {
        models,
        loading,
        filters,
        PAGE_SIZE_OPTIONS,
        pagination,
        libraryTotal,
        hasMore,
        loadMoreSentinel,
        loadMoreFailed,
        shownCount,
        hasActiveFilters,
        selectedLibrary,
        breadcrumbTrail,
        fetchModels,
        searchModels,
        debouncedSearch,
        onSearchInput,
        clearSearch,
        refreshCurrentView,
        loadMore,
        toggleDuplicatesFilter,
        setFormatFilter,
        setLibraryFilter,
        clearFilters,
        clearAllFilters,
        setTagMatch,
        setZipFilter,
        clearZipFilter,
        clearFacet,
        removeBreadcrumb,
        setCollectionFilter,
        toggleFavoritesFilter,
        setSortBy,
        toggleSortOrder,
        toggleTagFilter,
        filterByTag,
        findCategoryById,
        collectCategoryNames,
        toggleCategoryFilter,
        removeTagFilter,
        removeCategoryFilter,
    };
}
