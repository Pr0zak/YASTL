/**
 * useViewerController - the detail panel's 3D viewer as App.vue drives it:
 * the lazily imported viewer composable, the toolbar state (render mode,
 * projection, section, measure, bed), the load strategy for a model, and
 * reloads of the open model (full resolution, 3MF plates).
 *
 * Moved out of App.vue unchanged; App passes in what it owns (the open
 * model, the theme, bed settings, toasts).
 *
 * @param {object} deps
 * @param {() => object|null} deps.getModel  the model open in the panel
 * @param {() => string} deps.getTheme       current colour theme
 * @param {object} deps.bedConfig            reactive bed settings
 * @param {Function} deps.showToast
 */
import { ref, watch } from 'vue';

export function useViewerController({ getModel, getTheme, bedConfig, showToast }) {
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
            const mod = await import('./useViewer.js');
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

    async function loadViewerForModel(model, isCurrent) {
        // Skip 3D loading for error models — they may be oversized or corrupted
        // and would lock up the browser or OOM the worker during GLB conversion.
        const isErrorModel = model.status === 'error';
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
        if (!isCurrent()) return;
        initViewer('viewer-container', getTheme());

        const cur = model;
        const fmt = (cur.file_format || '').toLowerCase();
        const faceCount = cur.face_count || 0;
        const fileSize = cur.file_size || 0;
        const fileUrl = `/api/models/${cur.id}/file`;
        const glbUrl = `/api/models/${cur.id}/file/glb`;
        const onProgress = (f) => { if (isCurrent()) viewerProgress.value = f; };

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
        if (!isCurrent()) return;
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
        const model = getModel();
        if (!model) return;
        const fmt = (model.file_format || '').toLowerCase();
        const nativeFormats = ['stl', 'obj', 'gltf', 'glb', 'ply', '3mf'];
        if (!nativeFormats.includes(fmt)) return;
        // A load superseded by another model returns normally, so check the
        // panel still shows this model before touching the viewer's state.
        const isCurrent = () => getModel()?.id === model.id;
        viewerLoading.value = true;
        viewerProgress.value = 0;
        try {
            await loadModel(`/api/models/${model.id}/file`, fmt, {
                flat: true,
                onProgress: (f) => { if (isCurrent()) viewerProgress.value = f; },
            });
            if (!isCurrent()) return;
            viewerDecimated.value = false;
            resyncViewerTools();
        } catch (err) {
            console.error('Full-resolution load failed:', err);
            if (isCurrent()) showToast('Could not load full resolution', 'error');
        } finally {
            if (isCurrent()) {
                viewerLoading.value = false;
                viewerProgress.value = null;
            }
        }
    }

    const activePlate = ref(null);
    async function selectViewerPlate(index) {
        const current = getModel();
        if (!current || activePlate.value === index) return;
        activePlate.value = index;
        viewerLoading.value = true;
        viewerProgress.value = 0;
        const id = current.id;
        // As in loadFullResolution: the model may have changed by the time
        // the load settles.
        const isCurrent = () => getModel()?.id === id;
        const url = index === null
            ? `/api/models/${id}/file/glb`
            : `/api/models/${id}/plates/${index}/glb`;
        try {
            await loadModel(url, 'glb', { onProgress: (f) => { if (isCurrent()) viewerProgress.value = f; } });
            if (!isCurrent()) return;
            viewerDecimated.value = true;
            resyncViewerTools();
        } catch (err) {
            if (isCurrent()) showToast('Failed to load plate', 'error');
            console.error('plate load error', err);
        } finally {
            if (isCurrent()) {
                viewerLoading.value = false;
                viewerProgress.value = null;
            }
        }
    }

    /** Close the viewer: drop overlays and the WebGL scene. */
    function closeViewer() {
        bedVisible.value = false;
        disposeViewer();
        viewerLoading.value = false;
    }

    return {
        viewerLoading, viewerFailed, viewerProgress, viewerDecimated,
        viewerClipping, viewerClipPos, viewerRenderMode, viewerOrtho,
        viewerMeasuring, viewerMeasuredMm, bedVisible, bedFits, activePlate,
        ensureViewer, initViewer, loadModel, resetCamera, setView, setViewerTheme,
        setBedOverlay, clearBedOverlay, disposeViewer, closeViewer,
        toggleClipping, onClipPosition, setViewPreset, setViewerRenderMode,
        toggleViewerOrtho, toggleMeasuring, toggleBed,
        loadViewerForModel, resyncViewerTools, loadFullResolution, selectViewerPlate,
        getViewer: () => viewer,
    };
}
