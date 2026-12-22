// =========================================================================
// MeshForge Maps - Leaflet Frontend
// =========================================================================

const API_BASE = window.location.origin;

// Fetch with retry (exponential backoff) for API resilience
async function fetchWithRetry(url, retries, baseDelay) {
    retries = retries || 2;
    baseDelay = baseDelay || 1000;
    for (let attempt = 0; attempt <= retries; attempt++) {
        try {
            const resp = await fetch(url);
            if (resp.ok) return resp;
            if (resp.status >= 500 && attempt < retries) {
                await new Promise(r => setTimeout(r, baseDelay * Math.pow(2, attempt)));
                continue;
            }
            return resp; // Return non-retryable errors as-is
        } catch (e) {
            if (attempt >= retries) throw e;
            await new Promise(r => setTimeout(r, baseDelay * Math.pow(2, attempt)));
        }
    }
}

// What the server substitutes for a secret it will not disclose. It is a MASK,
// never a value -- never write it into an input the user can then Save.
// NOTE: Keep in sync with REDACTION_MASK in src/utils/config.py
// (pinned by tests/test_map_server.py::TestRedactionMask::test_js_constant_matches)
const REDACTION_MASK = '***';

// Network colors (matches meshforge core palette)
// NOTE: Keep in sync with NETWORK_COLORS in src/utils/config.py
const NETWORK_COLORS = {
    meshtastic: '#66bb6a',
    reticulum: '#ab47bc',
    aredn:     '#ff7043',
    meshcore:  '#26c6da',
    hamclock:  '#42a5f5',
};

// Tile provider definitions (loaded from server, with fallback)
let TILE_PROVIDERS = {
    // Key kept as carto_dark for saved-config compat; Carto revoked anonymous
    // basemap access 2026-08 (tiles watermarked "API KEY REQUIRED").
    carto_dark: {
        name: 'Dark (Esri Dark Gray)',
        url: 'https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}',
        attribution: '&copy; Esri &mdash; Esri, HERE, Garmin, &copy; OpenStreetMap contributors',
        max_zoom: '16',
    },
    osm_standard: {
        name: 'OpenStreetMap',
        url: 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
        attribution: '&copy; OpenStreetMap contributors',
        max_zoom: '19',
    },
    osm_topo: {
        name: 'OpenTopoMap',
        url: 'https://tile.opentopomap.org/{z}/{x}/{y}.png',
        attribution: '&copy; OpenTopoMap (CC-BY-SA)',
        max_zoom: '17',
    },
    esri_satellite: {
        name: 'Esri Satellite',
        url: 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
        attribution: '&copy; Esri, Maxar, Earthstar',
        max_zoom: '19',
    },
    esri_topo: {
        name: 'Esri Topographic',
        url: 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}',
        attribution: '&copy; Esri, HERE, Garmin',
        max_zoom: '19',
    },
    stadia_terrain: {
        name: 'Stadia Terrain',
        url: 'https://tiles.stadiamaps.com/tiles/stamen_terrain/{z}/{x}/{y}.png',
        attribution: '&copy; Stadia Maps &copy; Stamen Design',
        max_zoom: '18',
    },
};

// =========================================================================
// State
// =========================================================================

let map;
let currentTileLayer;
let clusterGroup;
let directGroup;        // non-clustered layer group
let terminatorLayer;
let topologyLayer;      // Leaflet GeoJSON layer for topology links
let showTopology = false;
let useClustering = true;
let isLoading = false;
let lastLoadTime = 0;
let featureIndex = new Map();  // node_id -> index in allFeatures for O(1) lookups
let lastOverlayData = null;  // cached overlay from last successful fetch
let lastBboxFiltered = false;  // true when server applied a bbox filter on last geojson response
let lastStatus = null;  // latest /api/status payload for count tooltips
let consecutiveErrors = 0;
let ws = null;               // WebSocket connection (real-time updates)
let wsReconnectTimer = null; // Timer for WebSocket reconnect attempts
let wsReconnectDelay = 2000; // Current reconnect delay (exponential backoff)
let lastWsMessage = 0;       // Timestamp of last WebSocket message (staleness detection)
let regionPresets = {          // Defaults, overwritten by server config if available
    hawaii:     { map_center_lat: 20.5, map_center_lon: -157.0, map_default_zoom: 7, bbox: [18.5, -161.0, 22.5, -154.0] },
    west_coast: { map_center_lat: 37.5, map_center_lon: -122.0, map_default_zoom: 6, bbox: [32.0, -125.0, 49.0, -114.0] },
    us:         { map_center_lat: 39.0, map_center_lon: -98.0,  map_default_zoom: 4, bbox: [[24.5,-125,49.5,-66],[51,-180,72,-130],[18.5,-161,22.5,-154],[17.5,-68,18.6,-64]] },
    americas:   { map_center_lat: 15.0, map_center_lon: -80.0,   map_default_zoom: 3, bbox: [-56.0, -180.0, 72.0, -34.0] },
    world:      { map_center_lat: 20.0, map_center_lon: 0.0,    map_default_zoom: 3, bbox: null },
};
let trajectoryLayers = {};   // Active trajectory polylines keyed by node_id
const MAX_TRAJECTORIES = 20; // Cap to prevent unbounded memory growth
let historyPanelOpen = false;
let healthOverlayActive = false;  // Whether health color-coding is enabled
let nodeHealthScores = {};        // Cached {node_id: {score, status}} from API
const markerRegistry = new Map(); // nodeId -> marker for O(1) WebSocket lookup
let alertPanelOpen = false;       // Whether alert panel is visible
const alertItems = [];            // In-memory alert buffer (newest first)
const MAX_ALERT_ITEMS = 100;      // Cap alert panel entries
let weatherAlertLayer = null;     // Leaflet GeoJSON layer for NOAA weather alerts
let showWeatherAlerts = false;    // Whether weather alert overlay is visible
let weatherAlertCount = 0;        // Number of active weather alerts
let heatmapLayer = null;          // Leaflet.heat layer for coverage heatmap
let showHeatmap = false;          // Whether coverage heatmap overlay is visible

// Per-network layer groups (for toggle visibility)
const networkLayers = {
    meshtastic: [],
    reticulum: [],
    aredn: [],
    meshcore: [],
};
const networkVisible = {
    meshtastic: true,
    reticulum: true,
    aredn: true,
    meshcore: true,
};

// --- Overlay preference persistence (localStorage) ---
var _OVERLAY_STORAGE_KEY = 'meshforge_overlay_prefs';
var _CONFIG_CACHE_KEY = 'meshforge_config_cache';

function _cacheConfig(cfg) {
    try {
        // MERGE, never replace. GET /api/config returns only display keys to an
        // unauthenticated caller, and loadConfig() is unauthenticated -- so a
        // replace would blank the admin fields the Settings form pre-fills from,
        // and a form pre-filled with blanks can be SAVED over a good config if
        // the authenticated refresh then fails. Merging keeps the last full view.
        var prev = _getCachedConfig() || {};
        var safe = Object.assign({}, prev, cfg);
        delete safe.mqtt_password;
        delete safe.api_key;
        delete safe.rch_api_key;
        // Entries carry per-broker username/password; the server masks them now,
        // but this cache outlives any one server version on the viewer's disk.
        delete safe.mqtt_brokers;
        localStorage.setItem(_CONFIG_CACHE_KEY, JSON.stringify(safe));
    } catch (e) {}
}

function _getCachedConfig() {
    try {
        var raw = localStorage.getItem(_CONFIG_CACHE_KEY);
        return raw ? JSON.parse(raw) : null;
    } catch (e) { return null; }
}

function _getActiveBbox() {
    // Return the current Leaflet viewport bounds so counts reflect what the
    // user is actually looking at. Falls back to the region_preset bbox when
    // the map isn't ready yet (e.g. initial load before map creation).
    try {
        if (map && typeof map.getBounds === 'function') {
            var b = map.getBounds();
            return b.getSouth() + ',' + b.getWest() + ',' + b.getNorth() + ',' + b.getEast();
        }
        var preset = localStorage.getItem('meshforge_region_preset');
        if (preset && regionPresets[preset] && regionPresets[preset].bbox) {
            var pbox = regionPresets[preset].bbox;
            if (Array.isArray(pbox[0])) {
                return pbox.map(function(b) { return b.join(','); }).join(';');
            }
            return pbox.join(',');
        }
    } catch (e) {}
    return null;
}

var _viewportReloadTimer = null;
function _scheduleViewportReload() {
    if (_viewportReloadTimer) clearTimeout(_viewportReloadTimer);
    _viewportReloadTimer = setTimeout(function() {
        _viewportReloadTimer = null;
        loadNodeData();
    }, 350);
}

function saveOverlayPrefs() {
    var prefs = {
        layerMeshtastic: networkVisible.meshtastic,
        layerReticulum: networkVisible.reticulum,
        layerAredn: networkVisible.aredn,
        layerMeshcore: networkVisible.meshcore,
        overlayClustering: useClustering,
        overlayTerminator: !!document.getElementById('overlayTerminator').checked,
        overlayTopology: showTopology,
        overlayHealth: healthOverlayActive,
        overlayWeatherAlerts: showWeatherAlerts,
        overlayHeatmap: showHeatmap,
    };
    try { localStorage.setItem(_OVERLAY_STORAGE_KEY, JSON.stringify(prefs)); } catch (e) {}
}

function restoreOverlayPrefs() {
    try {
        var raw = localStorage.getItem(_OVERLAY_STORAGE_KEY);
        if (!raw) return;
        var prefs = JSON.parse(raw);
        // Network layers
        if (prefs.layerMeshtastic !== undefined) { networkVisible.meshtastic = prefs.layerMeshtastic; document.getElementById('layerMeshtastic').checked = prefs.layerMeshtastic; }
        if (prefs.layerReticulum !== undefined) { networkVisible.reticulum = prefs.layerReticulum; document.getElementById('layerReticulum').checked = prefs.layerReticulum; }
        if (prefs.layerAredn !== undefined) { networkVisible.aredn = prefs.layerAredn; document.getElementById('layerAredn').checked = prefs.layerAredn; }
        if (prefs.layerMeshcore !== undefined) { networkVisible.meshcore = prefs.layerMeshcore; document.getElementById('layerMeshcore').checked = prefs.layerMeshcore; }
        // Overlays
        if (prefs.overlayClustering !== undefined) { useClustering = prefs.overlayClustering; document.getElementById('overlayClustering').checked = prefs.overlayClustering; }
        if (prefs.overlayTerminator !== undefined) { document.getElementById('overlayTerminator').checked = prefs.overlayTerminator; }
        if (prefs.overlayTopology !== undefined) { showTopology = prefs.overlayTopology; document.getElementById('overlayTopology').checked = prefs.overlayTopology; }
        if (prefs.overlayHealth !== undefined) { healthOverlayActive = prefs.overlayHealth; document.getElementById('overlayHealth').checked = prefs.overlayHealth; }
        if (prefs.overlayWeatherAlerts !== undefined) { showWeatherAlerts = prefs.overlayWeatherAlerts; document.getElementById('overlayWeatherAlerts').checked = prefs.overlayWeatherAlerts; }
        if (prefs.overlayHeatmap !== undefined) { showHeatmap = prefs.overlayHeatmap; document.getElementById('overlayHeatmap').checked = prefs.overlayHeatmap; }
    } catch (e) {}
}
let allFeatures = [];

// =========================================================================
// Initialization
// =========================================================================

// DIAGNOSTIC: tile event counters reset on each zoomend
var _tileStats = { start: 0, load: 0, error: 0, unload: 0 };

function createTileLayer(url, options) {
    var layer = L.tileLayer(url, Object.assign({ errorTileUrl: '' }, options));

    layer.on('tileloadstart', function(e) {
        if (!e.tile._originalSrc) e.tile._originalSrc = e.tile.src;
        _tileStats.start++;
    });

    layer.on('tileload', function(e) {
        _tileStats.load++;
    });

    layer.on('tileunload', function(e) {
        _tileStats.unload++;
    });

    layer.on('tileerror', function(e) {
        _tileStats.error++;
        var tile = e.tile;
        var retryCount = tile._retryCount || 0;
        console.warn('[tile] error', { url: tile._originalSrc || tile.src, retry: retryCount });
        if (retryCount < 3) {
            tile._retryCount = retryCount + 1;
            var delay = 1000 * Math.pow(2, retryCount); // 1s, 2s, 4s
            setTimeout(function() {
                var src = tile._originalSrc || tile.src;
                tile.src = '';
                tile.src = src;
            }, delay);
        }
    });

    return layer;
}

function initMap() {
    // Apply saved region preset immediately (no async wait)
    var initialCenter = [20, -100];
    var initialZoom = 4;
    try {
        var savedRegion = localStorage.getItem('meshforge_region_preset');
        if (savedRegion && regionPresets[savedRegion]) {
            var rp = regionPresets[savedRegion];
            initialCenter = [rp.map_center_lat, rp.map_center_lon];
            initialZoom = rp.map_default_zoom;
        }
    } catch (e) {}

    map = L.map('map', {
        center: initialCenter,
        zoom: initialZoom,
        zoomControl: true,
        attributionControl: true,
        zoomAnimation: false,
        fadeAnimation: false,
    });
    window.mfMap = map;  // DIAGNOSTIC: expose for console inspection

    // DIAGNOSTIC: capture the Leaflet getCenter-null bug with full layer info
    window.addEventListener('error', function(evt) {
        if (evt.error && /getCenter/.test(evt.error.message || '')) {
            try {
                var layers = Object.values(map._layers).map(function(l) {
                    return {
                        type: l.constructor && l.constructor.name || 'unknown',
                        hasMap: !!l._map,
                        url: l._url || '',
                        options: l.options ? Object.keys(l.options).join(',') : '',
                    };
                });
                console.error('[DIAG] getCenter null caught. Layers on map:', layers);
                console.error('[DIAG] map._events keys:', Object.keys(map._events || {}));
            } catch (e) {
                console.error('[DIAG] error during diag capture:', e);
            }
        }
    });

    // Default tile layer
    currentTileLayer = createTileLayer(TILE_PROVIDERS.carto_dark.url, {
        attribution: TILE_PROVIDERS.carto_dark.attribution,
        maxZoom: parseInt(TILE_PROVIDERS.carto_dark.max_zoom),
    }).addTo(map);

    // DIAGNOSTIC: log zoom state and tile counts on every zoomend
    map.on('zoomstart', function() {
        _tileStats = { start: 0, load: 0, error: 0, unload: 0 };
        console.log('[tile] zoomstart at zoom', map.getZoom());
    });
    map.on('zoomend', function() {
        var container = currentTileLayer && currentTileLayer.getContainer();
        var imgs = container ? container.querySelectorAll('img') : [];
        var loaded = 0, broken = 0;
        imgs.forEach(function(img) {
            if (img.complete && img.naturalWidth > 1) loaded++;
            else if (img.complete && img.naturalWidth <= 1) broken++;
        });
        console.log('[tile] zoomend', {
            zoom: map.getZoom(),
            tileZoom: currentTileLayer && currentTileLayer._tileZoom,
            layerAttached: map.hasLayer(currentTileLayer),
            events: Object.assign({}, _tileStats),
            domImgs: imgs.length,
            loaded: loaded,
            broken: broken,
        });
    });

    // Refresh the node feed after the user settles on a new viewport so
    // counts reflect what's actually on screen (moveend fires after zoomend).
    map.on('moveend', _scheduleViewportReload);

    // Cluster group
    clusterGroup = L.markerClusterGroup({
        maxClusterRadius: 50,
        spiderfyOnMaxZoom: true,
        showCoverageOnHover: false,
        zoomToBoundsOnClick: true,
        iconCreateFunction: function(cluster) {
            const count = cluster.getChildCount();
            let size = 'small';
            if (count > 50) size = 'large';
            else if (count > 10) size = 'medium';
            return L.divIcon({
                html: '<div>' + count + '</div>',
                className: 'marker-cluster marker-cluster-' + size,
                iconSize: L.point(40, 40),
            });
        },
    }).addTo(map);

    directGroup = L.layerGroup();

    // Restore saved overlay preferences before loading data
    restoreOverlayPrefs();

    // Populate tile selector
    populateTileSelector();

    // Load configuration from server, then start loading data
    // (loadConfig will call startDataLoading() after region check)
    loadConfig();

    // Activate saved overlays after initial load (non-data overlays only)
    if (document.getElementById('overlayTerminator').checked) toggleTerminator();

    // Shift map down for header
    map.getContainer().style.marginTop = '48px';
    map.getContainer().style.height = 'calc(100vh - 48px)';
    map.invalidateSize();
}

function startDataLoading() {
    loadNodeData();
    if (showTopology) loadTopologyData();
    if (showWeatherAlerts) loadWeatherAlerts();
    if (showHeatmap) loadCoverageHeatmap();
    if (healthOverlayActive) loadNodeHealthData();
    loadInitialAlerts();
}

function showRegionPicker() {
    document.getElementById('regionPickerOverlay').classList.add('visible');
    document.getElementById('regionPickerModal').classList.add('visible');
}

async function applyRegionPreset() {
    var select = document.getElementById('regionPickerSelect');
    var preset = select.value;

    // Apply preset values to map immediately (before POST, so view always updates)
    var p = regionPresets[preset];
    if (p) {
        map.setView([p.map_center_lat, p.map_center_lon], p.map_default_zoom);
    }

    // Persist to localStorage as fallback (works even if server POST fails due to auth)
    try { localStorage.setItem('meshforge_region_preset', preset); } catch (e) {}

    // Try to save to server config (may fail if API key is required)
    try {
        await fetch(API_BASE + '/api/config', {
            method: 'POST',
            headers: _getAdminHeaders(),
            body: JSON.stringify({ region_preset: preset })
        });
    } catch (e) {
        console.debug('Failed to save region preset to server:', e);
    }

    // Close picker and start loading data
    document.getElementById('regionPickerOverlay').classList.remove('visible');
    document.getElementById('regionPickerModal').classList.remove('visible');
    startDataLoading();
}

async function loadConfig() {
    try {
        const resp = await fetch(API_BASE + '/api/tile-providers');
        if (resp.ok) {
            const providers = await resp.json();
            if (Object.keys(providers).length > 0) {
                TILE_PROVIDERS = providers;
                populateTileSelector();
            }
        }
    } catch (e) {
        console.debug('Using built-in tile providers');
    }

    try {
        const resp = await fetch(API_BASE + '/api/config');
        if (resp.ok) {
            const config = await resp.json();
            _cacheConfig(config);
            // Cache region presets from server
            if (config.region_presets) {
                regionPresets = config.region_presets;
            }

            // Check region preset BEFORE setting map view — first-run picker
            // should control the initial view, not the default config center
            var savedPreset = config.region_preset;
            if (!savedPreset) {
                try { savedPreset = localStorage.getItem('meshforge_region_preset'); } catch (e) {}
            }

            if (config.default_tile_provider && TILE_PROVIDERS[config.default_tile_provider]) {
                document.getElementById('tileSelect').value = config.default_tile_provider;
                changeTileLayer();
            }
            // Connect WebSocket for real-time updates
            if (config.ws_port) {
                connectWebSocket(config.ws_port);
            }
            fetchVersion();
            checkAdminStatus();

            if (!savedPreset) {
                showRegionPicker();
                return;  // Data loading deferred until preset is selected
            }

            // Preset exists — apply map center from server config or localStorage
            if (!config.region_preset && savedPreset && regionPresets[savedPreset]) {
                var rp = regionPresets[savedPreset];
                map.setView([rp.map_center_lat, rp.map_center_lon], rp.map_default_zoom);
            } else if (config.map_center_lat && config.map_center_lon) {
                map.setView(
                    [config.map_center_lat, config.map_center_lon],
                    config.map_default_zoom || 4
                );
            }
        }
    } catch (e) {
        console.debug('Config fetch failed, trying cache');
        var cached = _getCachedConfig();
        if (cached) {
            if (cached.region_presets) regionPresets = cached.region_presets;
            if (cached.ws_port) connectWebSocket(cached.ws_port);
        }
        checkAdminStatus();
    }

    // Region already configured — start loading data immediately
    startDataLoading();
}

async function fetchVersion() {
    try {
        const resp = await fetch(API_BASE + '/api/status');
        if (resp.ok) {
            const status = await resp.json();
            lastStatus = status;
            renderLocalRadioNote(status);
            renderMqttNote(status);
            if (status.version) {
                var sub = document.getElementById('headerSubtitle');
                if (sub) sub.textContent = 'v' + status.version;
            }
            // Show MQTT live node count in header (upstream: monitoring)
            var badge = document.getElementById('mqttBadge');
            if (badge) badge.style.display = 'none';
            if (status.mqtt_live === 'connected' && status.mqtt_node_count > 0) {
                var count = document.getElementById('statMqtt');
                if (badge) badge.style.display = '';
                if (count) count.textContent = status.mqtt_node_count;
            }
            updateHeaderSysInfo(status.hardware);
        } else {
            renderLocalRadioNote(null);
            renderMqttNote(null);
        }
    } catch (e) {
        renderLocalRadioNote(null);  // the last answer may no longer be true
        renderMqttNote(null);
    }
}

function updateHeaderSysInfo(hw) {
    var el = document.getElementById('headerSysInfo');
    if (!el || !hw) return;
    var model = (hw.device_model || 'unknown').replace(/^Raspberry Pi /, 'Pi ');
    var parts = [
        model,
        (hw.total_memory_mb || 0) + 'MB',
        'RSS ' + (hw.rss_mb != null ? hw.rss_mb : '?') + 'MB',
    ];
    if (Array.isArray(hw.load_avg) && hw.load_avg.length > 0) {
        parts.push('load ' + Number(hw.load_avg[0]).toFixed(2));
    }
    var profile = hw.deployment_profile || '';
    var profileColor =
        profile === 'lite'   ? '#ffa726' :
        profile === 'medium' ? '#29b6f6' :
        profile === 'full'   ? '#66bb6a' :
                               '#78909c';
    el.textContent = parts.join(' · ') + ' · profile: ';
    var chip = document.createElement('span');
    chip.textContent = profile || 'unknown';
    chip.style.color = profileColor;
    chip.style.fontWeight = '600';
    el.appendChild(chip);

    // Scope chip — makes it obvious the MeshCore/AREDN totals reflect a region
    var scopeKey = hw.region_preset || 'world';
    var scopeLabel = hw.region_label || 'World';
    var scopeColor = scopeKey === 'world' ? '#78909c' : '#ffa726';
    el.appendChild(document.createTextNode(' · scope: '));
    var scopeChip = document.createElement('span');
    scopeChip.textContent = scopeLabel;
    scopeChip.style.color = scopeColor;
    scopeChip.style.fontWeight = '600';
    el.appendChild(scopeChip);

    el.title = 'Device: ' + model + '\nTotal RAM: ' + hw.total_memory_mb + ' MB\n'
        + 'Process RSS: ' + hw.rss_mb + ' MB\nCPU cores: ' + hw.cpu_count + '\n'
        + 'Load avg (1/5/15 min): ' + (hw.load_avg || []).map(function(v){return Number(v).toFixed(2);}).join(' / ')
        + '\nDeployment profile: ' + profile
        + '\nRegion scope: ' + scopeLabel + (scopeKey !== 'world' ? ' (MeshCore/AREDN totals clipped to this region)' : '');
}
setInterval(fetchVersion, 30000);

// Say whether this box's own radio is behind the Meshtastic layer: the public
// sources fill the map either way, so an unread radio is otherwise invisible.
function renderLocalRadioNote(status) {
    var el = document.getElementById('localRadioNote');
    if (!el) return;
    var health = (status && status.source_health && status.source_health.meshtastic) || {};
    var local = status ? health.local_source : {state: 'unknown', reason: 'no_status'};
    if (!local) { el.style.display = 'none'; return; }
    var words = {
        deferred_to_gateway: 'the gateway on this box uses the radio',
        source_disabled: 'turned off in settings',
        not_configured: 'not set up',
        no_answer: 'no MeshForge map answers on this box',
        not_read_yet: 'not read yet',
        no_status: 'unknown, this server does not answer',
        map_stale: 'the MeshForge map on this box is stuck',
        map_blind: 'the MeshForge map on this box sees nothing',
        not_stated: 'the MeshForge map does not say',
        bad_reply: 'the MeshForge map gave a bad answer',
        bad_url: 'local_map_url is not a web address',
        unreachable: 'the radio service does not answer',
        collect_timeout: 'the radio service is too slow'
    };
    var why = Object.prototype.hasOwnProperty.call(words, local.reason)
        ? words[local.reason] : local.reason;
    var text, color = '#90a4ae';
    if (local.state === 'ok') {
        text = 'Local radio: ' + local.nodes + (local.nodes === 1 ? ' node' : ' nodes') + ' with a position';
    } else if (local.state === 'inactive') {
        text = 'Local radio: not used (' + why + ')';
    } else if (local.state === 'unknown') {
        text = 'Local radio: ' + why;
    } else {
        text = 'Local radio: NOT READ (' + why + ')';
        if (local.nodes) text += ', ' + local.nodes + ' last-known nodes';
        color = '#ffa726';
    }
    el.textContent = text;
    el.style.color = color;
    el.style.display = '';
}

// One line per MQTT server: connected or not, encrypted or not, and why not.
function renderMqttNote(status) {
    var el = document.getElementById('mqttNote');
    if (!el) return;
    el.textContent = '';
    var words = {
        no_answer: 'no answer', refused: 'login refused',
        bad_certificate: 'its certificate is not valid',
        tls_failed: 'encryption failed', tls_setup_failed: 'encryption not available on this box',
        connection_lost: 'connection lost',
        client_error: 'check the topic in settings'
    };
    ((status && status.mqtt_brokers) || []).forEach(function (b) {
        var line = document.createElement('div');
        var good = b.connected && b.tls;
        var why = Object.prototype.hasOwnProperty.call(words, b.last_error)
            ? words[b.last_error] : (b.last_error || 'connecting');
        line.textContent = 'MQTT ' + b.broker + ': ' + (b.connected
            ? (b.tls ? 'connected, encrypted' : 'connected, NOT encrypted')
            : 'NOT CONNECTED (' + why + ')');
        line.style.color = good ? '#90a4ae' : '#ffa726';
        el.appendChild(line);
    });
}

// Render a source count in the sidebar and header. When the server applied a
// bbox filter and the viewport count differs from the total, show "N (of M)".
// When N is 0, set a title attribute explaining why (disabled / unreachable /
// no data / outside viewport) using the latest /api/status payload.
function renderSourceCount(sourceKey, viewCount, sidebarId, headerId) {
    var sidebar = document.getElementById(sidebarId);
    var header = document.getElementById(headerId);
    var total = (lastStatus && lastStatus.source_counts && lastStatus.source_counts[sourceKey]);
    if (typeof total !== 'number') total = null;

    // Region-scoped sources (meshcore/aredn) get an "in <region>" suffix so
    // the total isn't misread as a global count. Meshtastic/RNS totals reflect
    // the collector population directly and don't need the suffix.
    var hw = (lastStatus && lastStatus.hardware) || {};
    var scopeKey = hw.region_preset || null;
    var scopeLabel = hw.region_label || '';
    var scopeSuffix = (scopeKey && scopeKey !== 'world' && (sourceKey === 'meshcore' || sourceKey === 'aredn'))
        ? ' in ' + scopeLabel : '';

    var display = String(viewCount);
    // Always show "(of M)" when the backend reports a meaningful total, so the
    // format is consistent across sources. The scope chip in the header carries
    // the region name — no need to repeat it inside every count.
    if (total != null && total > 0) {
        display = viewCount + ' (of ' + total + ')';
    }

    var title = '';
    if (viewCount === 0) {
        var enabledSources = (lastStatus && lastStatus.sources) || [];
        var health = (lastStatus && lastStatus.source_health && lastStatus.source_health[sourceKey]) || null;
        if (lastStatus && enabledSources.indexOf(sourceKey) === -1) {
            title = 'Disabled in lite deployment profile';
        } else if (total === 0) {
            if (health && health.last_error) {
                var age = health.last_error_age_seconds;
                title = 'Unreachable: ' + health.last_error + (age != null ? ' (' + Math.round(age) + 's ago)' : '');
            } else {
                title = 'No nodes reported';
            }
        } else if (total > 0) {
            title = total + ' total' + scopeSuffix + ' — zoom out or pan to see';
        }
    }

    if (sidebar) {
        sidebar.textContent = display;
        if (title) sidebar.title = title; else sidebar.removeAttribute('title');
    }
    if (header) {
        header.textContent = display;
        if (title) header.title = title; else header.removeAttribute('title');
    }
}

function populateTileSelector() {
    const select = document.getElementById('tileSelect');
    select.innerHTML = '';
    for (const [key, provider] of Object.entries(TILE_PROVIDERS)) {
        const opt = document.createElement('option');
        opt.value = key;
        opt.textContent = provider.name;
        select.appendChild(opt);
    }
}

// =========================================================================
// Connection Status & Notifications
// =========================================================================

function setConnectionStatus(status, label) {
    const el = document.getElementById('connStatus');
    const labelEl = document.getElementById('connLabel');
    el.className = 'status-indicator status-' + status;
    labelEl.textContent = label || status;
}

function showToast(message, isError) {
    const toast = document.getElementById('toast');
    toast.textContent = message;
    toast.className = 'toast' + (isError ? ' toast-error' : '') + ' visible';
    clearTimeout(toast._timer);
    toast._timer = setTimeout(function() {
        toast.className = 'toast';
    }, 3000);
}

function updateLastUpdated() {
    var el = document.getElementById('lastUpdatedTime');
    if (el) {
        el.textContent = new Date().toLocaleTimeString();
    }
}

// =========================================================================
// Data Loading
// =========================================================================

async function loadNodeData() {
    if (isLoading) return;  // prevent concurrent fetches
    isLoading = true;
    setConnectionStatus('loading', 'Loading');
    const btn = document.getElementById('refreshBtn');
    if (btn) btn.disabled = true;

    try {
        var geoUrl = API_BASE + '/api/nodes/geojson';
        var bbox = _getActiveBbox();
        if (bbox) geoUrl += '?bbox=' + bbox;
        const resp = await fetchWithRetry(geoUrl, 2, 1000);
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const data = await resp.json();
        processGeoJSON(data);
        setConnectionStatus('connected', 'Connected');
        updateLastUpdated();
        consecutiveErrors = 0;
        // Load HamClock propagation data (non-blocking)
        loadHamClockData();
    } catch (e) {
        consecutiveErrors++;
        console.error('Failed to load node data:', e);
        setConnectionStatus('error', 'Error');
        if (consecutiveErrors === 1) {
            showToast('Failed to load node data: ' + e.message, true);
        } else if (consecutiveErrors === 3) {
            showToast('Server unreachable after 3 attempts', true);
        }
    } finally {
        isLoading = false;
        lastLoadTime = Date.now();
        if (btn) btn.disabled = false;
    }
}

var _clusterRefreshTimer = null;
function debouncedClusterRefresh() {
    if (_clusterRefreshTimer) clearTimeout(_clusterRefreshTimer);
    _clusterRefreshTimer = setTimeout(function() {
        if (useClustering && clusterGroup) clusterGroup.refreshClusters();
        _clusterRefreshTimer = null;
    }, 300);
}

function renderMarkers() {
    // Diff-based rendering: reuse existing markers, only add/remove/update what changed

    // Preserve open popup across re-render
    let openPopupNodeId = null;
    for (const [nodeId, marker] of markerRegistry) {
        if (marker.isPopupOpen()) {
            openPopupNodeId = nodeId;
            break;
        }
    }

    const counts = { meshtastic: 0, reticulum: 0, aredn: 0, meshcore: 0 };
    networkLayers.meshtastic = [];
    networkLayers.reticulum = [];
    networkLayers.aredn = [];
    networkLayers.meshcore = [];

    const seenIds = new Set();

    for (const feature of allFeatures) {
        const props = feature.properties || {};
        const coords = feature.geometry?.coordinates;
        if (!coords || coords.length < 2) continue;

        const lat = coords[1];
        const lon = coords[0];
        if (!Number.isFinite(lat) || !Number.isFinite(lon)) continue;
        if (Math.abs(lat) > 90 || Math.abs(lon) > 180) continue;

        const nodeId = props.id;
        const network = props.network || 'unknown';
        const isStale = props.is_online === false;

        let color;
        if (healthOverlayActive) {
            color = getHealthColor(nodeId) || '#78909c';
        } else {
            color = NETWORK_COLORS[network] || '#78909c';
        }

        if (nodeId) seenIds.add(nodeId);

        const style = {
            radius: isStale ? 5 : 7,
            fillColor: color,
            color: isStale ? '#546e7a' : color,
            weight: isStale ? 1 : 2,
            opacity: isStale ? 0.4 : 1.0,
            fillOpacity: isStale ? 0.2 : 0.7,
        };

        const existing = nodeId ? markerRegistry.get(nodeId) : null;

        // Pre-format date string to avoid toLocaleString() in popup
        if (props.last_seen && !props._lastSeenStr) {
            try {
                const ts = typeof props.last_seen === 'number'
                    ? new Date(props.last_seen * 1000) : new Date(props.last_seen);
                if (!isNaN(ts.getTime())) props._lastSeenStr = ts.toLocaleString();
            } catch(e) { /* ignore */ }
        }

        if (existing) {
            // Update in place — no allocation. Move ONLY on a real change:
            // setLatLng fires 'move', and markercluster answers every move by
            // pulling the marker out of the cluster tree and re-inserting it,
            // so an unconditional call re-clustered every node each refresh
            // ("it rolls" — operator 2026-09-25).
            const cur = existing.getLatLng();
            if (cur.lat !== lat || cur.lng !== lon) {
                existing.setLatLng([lat, lon]);
            }
            existing.setStyle(style);
            existing._mmProps = props;
            existing._mmColor = color;

            if (counts.hasOwnProperty(network)) {
                counts[network]++;
                networkLayers[network].push(existing);
            }
            const shouldShow = networkVisible[network] !== false;
            const group = useClustering ? clusterGroup : directGroup;
            if (shouldShow && !group.hasLayer(existing)) {
                group.addLayer(existing);
            } else if (!shouldShow && group.hasLayer(existing)) {
                group.removeLayer(existing);
            }
        } else {
            // New marker
            const marker = L.circleMarker([lat, lon], style);
            marker._mmProps = props;
            marker._mmColor = color;
            marker.bindPopup(() => buildPopup(marker._mmProps, marker._mmColor), { maxWidth: 320, minWidth: 220 });

            if (nodeId) markerRegistry.set(nodeId, marker);

            if (counts.hasOwnProperty(network)) {
                counts[network]++;
                networkLayers[network].push(marker);
            }
            if (networkVisible[network] !== false) {
                if (useClustering) {
                    clusterGroup.addLayer(marker);
                } else {
                    directGroup.addLayer(marker);
                }
            }
        }
    }

    // Remove markers for nodes no longer in allFeatures
    for (const [nodeId, marker] of markerRegistry) {
        if (!seenIds.has(nodeId)) {
            clusterGroup.removeLayer(marker);
            directGroup.removeLayer(marker);
            markerRegistry.delete(nodeId);
        }
    }

    // Refresh cluster spatial index after marker position updates (debounced to avoid blocking tiles)
    if (useClustering) {
        debouncedClusterRefresh();
    }

    renderSourceCount('meshtastic', counts.meshtastic, 'countMeshtastic', 'statMeshtastic');
    renderSourceCount('reticulum', counts.reticulum, 'countReticulum', 'statReticulum');
    renderSourceCount('aredn', counts.aredn, 'countAredn', 'statAredn');
    renderSourceCount('meshcore', counts.meshcore, 'countMeshcore', 'statMeshcore');

    if (openPopupNodeId) {
        const restored = markerRegistry.get(openPopupNodeId);
        if (restored) restored.openPopup();
    }
}

function processGeoJSON(data) {
    allFeatures = data.features || [];
    lastBboxFiltered = !!(data.properties && data.properties.bbox_filtered);
    // Rebuild feature index for O(1) lookups in WebSocket updates
    featureIndex.clear();
    for (let i = 0; i < allFeatures.length; i++) {
        const id = allFeatures[i].properties?.id;
        if (id) featureIndex.set(id, i);
    }
    renderMarkers();

    // Process overlay data (space weather, terminator)
    const overlayData = data.properties?.overlay_data || {};
    if (overlayData && Object.keys(overlayData).length > 0) {
        lastOverlayData = overlayData;
    }
    updateSpaceWeather(overlayData.space_weather);
    if (document.getElementById('overlayTerminator').checked) {
        updateTerminator(overlayData.solar_terminator);
    }
}

// 101 is the firmware's "powered" flag, and a board with no USB sense also sends
// it for a full cell. The same words as the MeshForge map.
function batteryText(b) {
    if (typeof b !== 'number' || !Number.isFinite(b)) return '--';
    return b > 100 ? 'Powered or full' : Math.max(0, b) + '%';
}

function buildPopup(props, color) {
    const rows = [];

    // Helper: only add row if value is defined and non-empty
    function addRow(label, value, suffix) {
        if (value != null && value !== '') {
            const display = suffix ? esc(String(value)) + suffix : esc(String(value));
            rows.push(`<div class="popup-row"><span class="popup-key">${esc(label)}</span><span class="popup-val">${display}</span></div>`);
        }
    }

    addRow('Type', props.node_type, '');
    addRow('Hardware', props.hardware, '');
    addRow('Role', props.role, '');

    // Relay indicator
    if (props.is_relay) {
        rows.push(`<div class="popup-row"><span class="popup-key">Relay</span><span class="popup-val" style="color:#ffa726">Yes</span></div>`);
    }
    if (props.via_mqtt) {
        rows.push(`<div class="popup-row"><span class="popup-key">Via</span><span class="popup-val" style="color:#42a5f5">MQTT</span></div>`);
    }

    if (props.battery != null) addRow('Battery', batteryText(props.battery), '');
    if (props.voltage != null) addRow('Voltage', Number(props.voltage).toFixed(2), 'V');
    if (props.snr != null) addRow('SNR', props.snr, ' dB');
    if (props.rssi != null) addRow('RSSI', props.rssi, ' dBm');
    if (props.altitude != null) addRow('Altitude', props.altitude, 'm');
    if (props.hops_away != null) addRow('Hops', props.hops_away, '');

    // Channel utilization warning (upstream improvement)
    if (props.channel_util != null) {
        const cu = Number(props.channel_util);
        const cuColor = cu > 50 ? '#ef5350' : cu > 25 ? '#ffa726' : '#66bb6a';
        rows.push(`<div class="popup-row"><span class="popup-key">Ch Util</span><span class="popup-val" style="color:${cuColor}">${cu.toFixed(1)}%</span></div>`);
    }
    if (props.air_util_tx != null) {
        addRow('Air TX', Number(props.air_util_tx).toFixed(1), '%');
    }

    // Environmental sensors
    if (props.temperature != null) addRow('Temp', Number(props.temperature).toFixed(1), '\u00b0C');
    if (props.humidity != null) addRow('Humidity', Number(props.humidity).toFixed(0), '%');
    if (props.pressure != null) addRow('Pressure', Number(props.pressure).toFixed(1), ' hPa');
    addRow('Firmware', props.firmware, '');

    // AREDN link type indicator with color coding
    if (props.link_type) {
        const ltColor = props.link_type === 'RF' ? '#ff7043' :
                        props.link_type === 'DTD' ? '#66bb6a' :
                        props.link_type === 'TUN' ? '#42a5f5' :
                        props.link_type === 'XLINK' ? '#ab47bc' : '#78909c';
        rows.push(`<div class="popup-row"><span class="popup-key">Link</span><span class="popup-val" style="color:${ltColor}">${esc(props.link_type)}</span></div>`);
    }
    addRow('Info', props.description, '');

    const onlineStr = props.is_online === true ? 'Online' :
                      props.is_online === false ? 'Offline' : 'Unknown';
    const onlineColor = props.is_online === true ? '#66bb6a' :
                        props.is_online === false ? '#ef5350' : '#78909c';

    // Last-seen timestamp (pre-formatted in renderMarkers to avoid toLocaleString per popup)
    let lastSeenStr = '';
    if (props._lastSeenStr) {
        lastSeenStr = `<div class="popup-row" style="font-size:10px;color:#546e7a"><span class="popup-key">Seen</span><span class="popup-val">${esc(props._lastSeenStr)}</span></div>`;
    } else if (props.last_seen) {
        try {
            const ts = typeof props.last_seen === 'number' ? new Date(props.last_seen * 1000) : new Date(props.last_seen);
            if (!isNaN(ts.getTime())) {
                lastSeenStr = `<div class="popup-row" style="font-size:10px;color:#546e7a"><span class="popup-key">Seen</span><span class="popup-val">${ts.toLocaleString()}</span></div>`;
            }
        } catch (e) { /* ignore parse errors */ }
    }

    // Health score badge (if available)
    let healthBadge = '';
    const hs = nodeHealthScores[props.id];
    if (hs) {
        healthBadge = `<div class="popup-row"><span class="popup-key">Health</span><span class="popup-val"><span class="health-badge health-${hs.status}">${hs.score} ${hs.status}</span></span></div>`;
    }

    return `
        <div class="popup-title" style="color:${color}">${esc(props.name || props.id || 'Unknown')}</div>
        <div class="popup-network" style="color:${color}">${esc(props.network || '')} <span style="color:${onlineColor}">${onlineStr}</span></div>
        ${healthBadge}
        ${rows.join('')}
        ${lastSeenStr}
        <div class="popup-row" style="margin-top:4px;font-size:10px;color:#546e7a">
            <span>ID: ${esc(props.id || '')}</span>
        </div>
    `;
}

function esc(str) {
    if (!str) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function safeColor(color) {
    if (typeof color === 'string' && /^#[0-9a-fA-F]{3,8}$/.test(color)) return color;
    return '#b0bec5';
}

// =========================================================================
// UI Controls
// =========================================================================

function reloadTiles() {
    console.log('[tile] manual reload requested');
    if (currentTileLayer) currentTileLayer.redraw();
    if (map) map.invalidateSize();
}

function changeTileLayer() {
    const key = document.getElementById('tileSelect').value;
    const provider = TILE_PROVIDERS[key];
    if (!provider) return;

    // Skip if this provider is already active. Prevents double-creation
    // during init (initMap creates default → loadConfig re-calls with same
    // provider → old layer's map events leak, crashing zoom with
    // "getCenter of null" in GridLayer._resetView).
    if (currentTileLayer && currentTileLayer._url === provider.url) return;

    if (currentTileLayer) {
        map.removeLayer(currentTileLayer);
    }
    currentTileLayer = createTileLayer(provider.url, {
        attribution: provider.attribution,
        maxZoom: parseInt(provider.max_zoom) || 19,
    }).addTo(map);
}

function toggleLayer(network) {
    const checkbox = document.getElementById('layer' + network.charAt(0).toUpperCase() + network.slice(1));
    networkVisible[network] = checkbox.checked;
    rebuildMarkers();
    saveOverlayPrefs();
}

function toggleClustering() {
    useClustering = document.getElementById('overlayClustering').checked;
    rebuildMarkers();
    saveOverlayPrefs();
}

function rebuildMarkers() {
    clusterGroup.clearLayers();
    directGroup.clearLayers();

    if (useClustering) {
        if (map.hasLayer(directGroup)) map.removeLayer(directGroup);
        if (!map.hasLayer(clusterGroup)) map.addLayer(clusterGroup);
    } else {
        if (map.hasLayer(clusterGroup)) map.removeLayer(clusterGroup);
        if (!map.hasLayer(directGroup)) map.addLayer(directGroup);
    }

    for (const network of Object.keys(networkLayers)) {
        if (!networkVisible[network]) continue;
        for (const marker of networkLayers[network]) {
            if (useClustering) {
                clusterGroup.addLayer(marker);
            } else {
                directGroup.addLayer(marker);
            }
        }
    }
}

async function toggleTerminator() {
    const show = document.getElementById('overlayTerminator').checked;
    if (show) {
        // Use cached overlay or fetch from lightweight overlay endpoint
        if (lastOverlayData && lastOverlayData.solar_terminator) {
            updateTerminator(lastOverlayData.solar_terminator);
        } else {
            try {
                const resp = await fetch(API_BASE + '/api/overlay');
                if (resp.ok) {
                    const overlay = await resp.json();
                    lastOverlayData = overlay;
                    updateTerminator(overlay.solar_terminator);
                }
            } catch (e) {
                console.debug('Overlay fetch failed:', e);
            }
        }
    } else if (terminatorLayer) {
        map.removeLayer(terminatorLayer);
        terminatorLayer = null;
    }
    saveOverlayPrefs();
}

function togglePanel() {
    const panel = document.getElementById('controlPanel');
    panel.classList.toggle('visible');
}

async function refreshData() {
    showToast('Refreshing all sources...');
    await loadNodeData();
    if (showTopology) await loadTopologyData();
    if (showWeatherAlerts) await loadWeatherAlerts();
    if (showHeatmap) await loadCoverageHeatmap();
    if (consecutiveErrors === 0) {
        showToast('Data refreshed');
    }
}

// =========================================================================
// Admin Auth + Settings Modal
// =========================================================================

var _adminKey = null;  // Stored in memory for this session
var _adminRequired = false;

function _getAdminHeaders() {
    var headers = {'Content-Type': 'application/json'};
    var key = _adminKey || sessionStorage.getItem('meshforge_admin_key');
    if (key) headers['X-MeshForge-Key'] = key;
    return headers;
}

async function checkAdminStatus() {
    try {
        var resp = await fetch(API_BASE + '/api/auth/check');
        if (!resp.ok) return;
        var auth = await resp.json();
        _adminRequired = auth.admin_required;
        var btn = document.getElementById('settingsBtn');
        if (!btn) return;
        if (!auth.admin_required) {
            // No API key configured — settings open to all
            btn.style.display = '';
        } else {
            // API key configured — check if we have a stored key
            var storedKey = sessionStorage.getItem('meshforge_admin_key');
            if (storedKey) {
                // Verify stored key still works
                var verifyResp = await fetch(API_BASE + '/api/auth/check', {
                    headers: {'X-MeshForge-Key': storedKey}
                });
                if (verifyResp.ok) {
                    var v = await verifyResp.json();
                    if (v.authenticated) {
                        _adminKey = storedKey;
                        btn.style.display = '';
                        btn.textContent = '\u2699 Settings (Admin)';
                        return;
                    }
                }
                sessionStorage.removeItem('meshforge_admin_key');
            }
            // Show lock icon to prompt login
            btn.style.display = '';
            btn.textContent = '\uD83D\uDD12 Admin Login';
            btn.onclick = function() { openLogin(); };
        }
    } catch (e) {
        // If auth check fails, show settings button anyway (offline/error)
        var btn = document.getElementById('settingsBtn');
        if (btn) btn.style.display = '';
    }
}

function openLogin() {
    document.getElementById('loginApiKey').value = '';
    document.getElementById('loginStatus').innerHTML = '';
    document.getElementById('loginOverlay').classList.add('visible');
    document.getElementById('loginModal').classList.add('visible');
    document.getElementById('loginApiKey').focus();
}

function closeLogin() {
    document.getElementById('loginModal').classList.remove('visible');
    document.getElementById('loginOverlay').classList.remove('visible');
}

async function submitLogin(event) {
    event.preventDefault();
    var key = document.getElementById('loginApiKey').value.trim();
    if (!key) return;

    var statusEl = document.getElementById('loginStatus');
    statusEl.innerHTML = 'Checking...';

    try {
        var resp = await fetch(API_BASE + '/api/auth/check', {
            headers: {'X-MeshForge-Key': key}
        });
        var auth = await resp.json();
        if (auth.authenticated) {
            _adminKey = key;
            sessionStorage.setItem('meshforge_admin_key', key);
            closeLogin();
            showToast('Admin access granted');
            // Update button to show settings
            var btn = document.getElementById('settingsBtn');
            btn.textContent = '\u2699 Settings (Admin)';
            btn.onclick = function() { openSettings(); };
        } else {
            statusEl.innerHTML = '<span class="status-err">Invalid API key</span>';
        }
    } catch (e) {
        statusEl.innerHTML = '<span class="status-err">Connection error</span>';
    }
}

function _populateSettingsForm(cfg) {
    var regionEl = document.getElementById('cfgRegionPreset');
    if (regionEl) {
        regionEl.value = cfg.region_preset || 'custom';
    }
    document.getElementById('cfgMqttBroker').value = cfg.mqtt_broker || '';
    document.getElementById('cfgMqttPort').value = cfg.mqtt_port || 1883;
    // Username is redacted server-side exactly like the password, so it arrives
    // as REDACTION_MASK. Rendering that into the input made Save post three
    // asterisks over the real credential -- live from 2026-07-05, when
    // mqtt_username joined the redacted set, until 2026-09-19. The password had
    // this treatment from the start; the username was simply missed.
    var unameEl = document.getElementById('cfgMqttUsername');
    var unameMasked = (cfg.mqtt_username === REDACTION_MASK);
    unameEl.value = unameMasked ? '' : (cfg.mqtt_username || '');
    unameEl.placeholder = unameMasked
        ? 'Leave blank to keep current' : 'No username set';
    document.getElementById('cfgMqttPassword').value = '';
    document.getElementById('cfgMqttPassword').placeholder =
        (cfg.mqtt_password === REDACTION_MASK)
            ? 'Leave blank to keep current' : 'No password set';
    var topicVal = cfg.mqtt_topic || '';
    var presetEl = document.getElementById('cfgMqttTopicPreset');
    var topicInput = document.getElementById('cfgMqttTopic');
    var matched = false;
    for (var i = 0; i < presetEl.options.length; i++) {
        if (presetEl.options[i].value === topicVal) {
            presetEl.value = topicVal;
            topicInput.style.display = 'none';
            matched = true;
            break;
        }
    }
    if (!matched) {
        presetEl.value = 'custom';
        topicInput.value = topicVal;
        topicInput.style.display = '';
    }
    document.getElementById('cfgMqttTls').checked = !!cfg.mqtt_use_tls;
    var profileEl = document.getElementById('cfgDeployProfile');
    if (profileEl) profileEl.value = cfg.deployment_profile || 'full';
    document.getElementById('cfgEnableMeshtastic').checked = cfg.enable_meshtastic !== false;
    document.getElementById('cfgEnableReticulum').checked = cfg.enable_reticulum !== false;
    document.getElementById('cfgEnableAredn').checked = cfg.enable_aredn !== false;
    document.getElementById('cfgEnableMeshcore').checked = cfg.enable_meshcore !== false;
    document.getElementById('cfgEnableHamclock').checked = cfg.enable_hamclock !== false;
    document.getElementById('cfgEnableNoaa').checked = cfg.enable_noaa_alerts !== false;
}

async function openSettings() {
    var modal = document.getElementById('settingsModal');
    var overlay = document.getElementById('settingsOverlay');
    var statusEl = document.getElementById('mqttStatus');
    statusEl.innerHTML = 'Loading current settings...';

    // Show modal immediately so the user sees feedback (fetch may be slow on Pi)
    overlay.classList.add('visible');
    modal.classList.add('visible');

    // Pre-fill from cache so form is usable immediately
    var cachedCfg = _getCachedConfig();
    if (cachedCfg) {
        _populateSettingsForm(cachedCfg);
        statusEl.innerHTML = 'Refreshing from server...';
    }

    try {
        var cfgController = new AbortController();
        var cfgTimeout = setTimeout(function() { cfgController.abort(); }, 10000);
        // Send the admin key: /api/config returns the display projection to an
        // unauthenticated caller, and this form edits the deployment's own
        // settings (broker, ports, profile), which live behind that key.
        var resp = await fetch(API_BASE + '/api/config', {
            headers: _getAdminHeaders(),
            signal: cfgController.signal
        });
        clearTimeout(cfgTimeout);
        if (!resp.ok) throw new Error('Failed to load config');
        var cfg = await resp.json();
        _cacheConfig(cfg);
        // Populate from the MERGED cache, not the raw response: if the stored
        // key has gone stale the server answers with the display projection,
        // and filling the form from that alone would show blank MQTT fields as
        // if they were unset. (The save would 401 so nothing is lost -- but a
        // blank field that is not actually blank is still a lie to the operator.)
        _populateSettingsForm(_getCachedConfig() || cfg);

        // Show MQTT connection status
        try {
            var mqResp = await fetch(API_BASE + '/api/mqtt/stats');
            if (mqResp.ok) {
                var mq = await mqResp.json();
                if (mq.connected) {
                    statusEl.innerHTML = '<span class="status-ok">&#10003; Connected to ' +
                        esc(mq.broker || cfg.mqtt_broker) + '</span>';
                } else {
                    statusEl.innerHTML = '<span class="status-err">&#10007; Disconnected</span>';
                }
            } else {
                statusEl.innerHTML = '';
            }
        } catch (e) {
            statusEl.innerHTML = '';
        }
    } catch (e) {
        statusEl.innerHTML = '<span class="status-err">Failed to load settings</span>';
    }
}

function closeSettings() {
    document.getElementById('settingsModal').classList.remove('visible');
    document.getElementById('settingsOverlay').classList.remove('visible');
}

function onTopicPresetChange() {
    var preset = document.getElementById('cfgMqttTopicPreset');
    var input = document.getElementById('cfgMqttTopic');
    if (preset.value === 'custom') {
        input.style.display = '';
        input.focus();
    } else {
        input.style.display = 'none';
    }
}

function onRegionPresetChange() {
    var regionVal = document.getElementById('cfgRegionPreset').value;
    if (regionVal === 'custom' || !regionPresets[regionVal]) return;
    var p = regionPresets[regionVal];
    // Auto-fill MQTT topic to match preset
    var topicPresetEl = document.getElementById('cfgMqttTopicPreset');
    var topicInput = document.getElementById('cfgMqttTopic');
    var matched = false;
    for (var i = 0; i < topicPresetEl.options.length; i++) {
        if (topicPresetEl.options[i].value === p.mqtt_topic) {
            topicPresetEl.value = p.mqtt_topic;
            topicInput.style.display = 'none';
            matched = true;
            break;
        }
    }
    if (!matched) {
        topicPresetEl.value = 'custom';
        topicInput.value = p.mqtt_topic;
        topicInput.style.display = '';
    }
}

async function saveSettings(event) {
    event.preventDefault();

    var regionVal = document.getElementById('cfgRegionPreset').value;
    var data = {
        region_preset: regionVal === 'custom' ? null : regionVal,
        mqtt_broker: document.getElementById('cfgMqttBroker').value.trim(),
        mqtt_port: parseInt(document.getElementById('cfgMqttPort').value, 10),
        mqtt_topic: (document.getElementById('cfgMqttTopicPreset').value === 'custom'
            ? document.getElementById('cfgMqttTopic').value.trim()
            : document.getElementById('cfgMqttTopicPreset').value),
        mqtt_use_tls: document.getElementById('cfgMqttTls').checked,
        deployment_profile: document.getElementById('cfgDeployProfile').value,
        enable_meshtastic: document.getElementById('cfgEnableMeshtastic').checked,
        enable_reticulum: document.getElementById('cfgEnableReticulum').checked,
        enable_aredn: document.getElementById('cfgEnableAredn').checked,
        enable_meshcore: document.getElementById('cfgEnableMeshcore').checked,
        enable_hamclock: document.getElementById('cfgEnableHamclock').checked,
        enable_noaa_alerts: document.getElementById('cfgEnableNoaa').checked
    };

    // Only send credentials the user actually typed. Omitting a key leaves the
    // stored value untouched; sending the mask back is refused by the server
    // (validate_update), so a blank field must mean "unchanged", not "clear".
    var pw = document.getElementById('cfgMqttPassword').value;
    if (pw) {
        data.mqtt_password = pw;
    }
    var un = document.getElementById('cfgMqttUsername').value.trim();
    if (un && un !== REDACTION_MASK) {
        data.mqtt_username = un;
    }

    // Save region preset to localStorage immediately (fast, no server wait)
    if (data.region_preset) {
        try { localStorage.setItem('meshforge_region_preset', data.region_preset); } catch (e) {}
    }

    // Close immediately and save in background (Pi server can be slow)
    closeSettings();
    showToast('Saving settings...');

    // Fire-and-forget save with timeout
    try {
        var controller = new AbortController();
        var timeout = setTimeout(function() { controller.abort(); }, 15000);
        var resp = await fetch(API_BASE + '/api/config', {
            method: 'POST',
            headers: _getAdminHeaders(),
            body: JSON.stringify(data),
            signal: controller.signal
        });
        clearTimeout(timeout);
        var result = await resp.json();
        if (resp.ok) {
            if (result.config) _cacheConfig(result.config);
            showToast('Settings saved');
        } else {
            var msg = result.details ? result.details.join(', ') : (result.error || 'Unknown error');
            showToast('Save failed: ' + msg, true);
        }
    } catch (e) {
        if (e.name === 'AbortError') {
            showToast('Save timed out — server busy. Settings saved locally.', true);
        } else {
            showToast('Save failed: ' + e.message, true);
        }
    }
    // Refresh data with new region bbox
    loadNodeData();
}

// =========================================================================
// Space Weather Display
// =========================================================================

function updateSpaceWeather(weather) {
    if (!weather) return;

    const sfiEl = document.getElementById('wxSFI');
    const kpEl = document.getElementById('wxKp');
    const windEl = document.getElementById('wxWind');
    const bandEl = document.getElementById('wxBand');
    const bandBar = document.getElementById('bandBar');

    if (weather.solar_flux) sfiEl.textContent = weather.solar_flux;
    if (weather.kp_index != null) kpEl.textContent = Number(weather.kp_index).toFixed(1);
    if (weather.solar_wind_speed) windEl.textContent = weather.solar_wind_speed;

    const cond = weather.band_conditions || 'unknown';
    bandEl.textContent = cond.charAt(0).toUpperCase() + cond.slice(1);

    bandBar.className = 'band-conditions band-' + cond;
    bandBar.textContent = 'Band Conditions: ' + cond.charAt(0).toUpperCase() + cond.slice(1);
}

// =========================================================================
// HamClock Propagation Panel
// =========================================================================

async function loadHamClockData() {
    try {
        var resp = await fetch(API_BASE + '/api/hamclock');
        if (!resp.ok) {
            document.getElementById('hamclockSection').style.display = 'none';
            return;
        }
        var data = await resp.json();
        updateHamClockPanel(data);
    } catch (e) {
        console.debug('HamClock data unavailable:', e);
        document.getElementById('hamclockSection').style.display = 'none';
    }
}

function updateHamClockPanel(data) {
    var section = document.getElementById('hamclockSection');
    if (!data) { section.style.display = 'none'; return; }
    section.style.display = '';

    // Source indicator
    var srcEl = document.getElementById('hamclockSource');
    if (data.available) {
        var srcName = (data.source && data.source.indexOf('OpenHamClock') >= 0) ? 'OpenHamClock' : 'HamClock';
        srcEl.textContent = 'Source: ' + srcName + ' API (' + esc(data.host) + ':' + data.port + ')';
        srcEl.className = 'hamclock-source hamclock-source-active';
    } else {
        srcEl.textContent = 'Source: NOAA SWPC (OpenHamClock unavailable)';
        srcEl.className = 'hamclock-source hamclock-source-fallback';
    }

    // DE/DX Station info
    var stationEl = document.getElementById('stationInfo');
    if (data.de_station || data.dx_station) {
        stationEl.style.display = '';
        if (data.de_station) {
            document.getElementById('deCall').textContent = data.de_station.call || '--';
            document.getElementById('deGrid').textContent = data.de_station.grid || '--';
        }
        if (data.dx_station) {
            document.getElementById('dxCall').textContent = data.dx_station.call || '--';
            document.getElementById('dxGrid').textContent = data.dx_station.grid || '--';
        }
    } else {
        stationEl.style.display = 'none';
    }

    // VOACAP bands
    var voacapEl = document.getElementById('voacapBands');
    if (data.voacap && data.voacap.bands && Object.keys(data.voacap.bands).length > 0) {
        var html = '';
        var bandOrder = ['80m', '40m', '30m', '20m', '17m', '15m', '12m', '10m'];
        var bands = data.voacap.bands;
        for (var i = 0; i < bandOrder.length; i++) {
            var band = bandOrder[i];
            if (!bands[band]) continue;
            var info = bands[band];
            var rel = info.reliability || 0;
            var status = info.status || 'closed';
            var snrStr = (info.snr != null) ? info.snr + 'dB' : '';
            html += '<div class="voacap-band-row">' +
                '<span class="voacap-band-label">' + esc(band) + '</span>' +
                '<div class="voacap-bar-bg"><div class="voacap-bar-fill voacap-fill-' + status + '" style="width:' + rel + '%"></div></div>' +
                '<span class="voacap-bar-text">' + rel + '%</span>' +
                '<span class="voacap-snr-text">' + snrStr + '</span>' +
                '</div>';
        }
        if (data.voacap.best_band) {
            html += '<div style="font-size:10px;color:#42a5f5;text-align:center;margin-top:4px">Best: ' + esc(data.voacap.best_band) + ' (' + (data.voacap.best_reliability || 0) + '%)</div>';
        }
        voacapEl.innerHTML = html;
    } else if (data.band_conditions && data.band_conditions.bands) {
        var html = '';
        var bc = data.band_conditions.bands;
        for (var key in bc) {
            html += '<div class="voacap-band-row">' +
                '<span class="voacap-band-label">' + esc(key) + '</span>' +
                '<span style="font-size:11px;color:#90a4ae">' + esc(bc[key]) + '</span>' +
                '</div>';
        }
        voacapEl.innerHTML = html;
    } else {
        voacapEl.innerHTML = '';
    }

    // DX Spots
    var dxContainer = document.getElementById('dxspotContainer');
    var dxList = document.getElementById('dxspotList');
    if (data.dxspots && data.dxspots.length > 0) {
        dxContainer.style.display = '';
        var html = '';
        var spots = data.dxspots.slice(0, 10); // Show latest 10
        for (var i = 0; i < spots.length; i++) {
            var s = spots[i];
            html += '<div class="dxspot-row">' +
                '<span class="dxspot-call">' + esc(s.dx_call) + '</span>' +
                '<span class="dxspot-freq">' + esc(s.freq_khz) + '</span>' +
                '<span class="dxspot-de">' + esc(s.de_call || '') + '</span>' +
                '<span class="dxspot-time">' + esc(s.utc || '') + '</span>' +
                '</div>';
        }
        dxList.innerHTML = html;
    } else {
        dxContainer.style.display = 'none';
    }
}

// =========================================================================
// Solar Terminator
// =========================================================================

function updateTerminator(termData) {
    if (!termData) return;
    if (terminatorLayer) {
        map.removeLayer(terminatorLayer);
    }

    // Calculate terminator polygon from subsolar point using proper
    // spherical geometry that accounts for solar declination year-round.
    const subLat = termData.subsolar_lat;  // solar declination
    const subLon = termData.subsolar_lon;
    const points = [];

    const decRad = subLat * Math.PI / 180;

    // For each longitude, compute the latitude where the solar zenith
    // angle equals 90 degrees (i.e., the sun is exactly on the horizon).
    // Formula: cos(zen) = sin(lat)*sin(dec) + cos(lat)*cos(dec)*cos(HA)
    // At zen=90: 0 = sin(lat)*sin(dec) + cos(lat)*cos(dec)*cos(HA)
    // Solving for lat: lat = atan(-cos(HA) * cos(dec) / sin(dec))
    //   simplified:    lat = atan(-cos(HA) / tan(dec))
    // This is the standard terminator formula valid for all seasons.
    for (let lng = -180; lng <= 180; lng += 2) {
        const ha = (lng - subLon) * Math.PI / 180;  // hour angle

        // Guard against near-equinox singularity (dec ~0)
        let terminatorLat;
        if (Math.abs(decRad) < 0.001) {
            // At equinox the terminator is a great circle through the poles
            terminatorLat = -Math.cos(ha) > 0 ? 90 : -90;
            // Smooth to avoid discontinuity
            terminatorLat = Math.atan2(-Math.cos(ha), 0.001) * 180 / Math.PI;
        } else {
            terminatorLat = Math.atan(-Math.cos(ha) / Math.tan(decRad)) * 180 / Math.PI;
        }

        // Clamp to valid lat range (handles polar day/night edge cases)
        terminatorLat = Math.max(-89.99, Math.min(89.99, terminatorLat));
        points.push([terminatorLat, lng]);
    }

    // Determine which pole is dark (opposite of subsolar latitude)
    const darkPole = subLat > 0 ? -90 : 90;
    const nightPoly = [];

    // Top/bottom edge
    nightPoly.push([darkPole, -180]);
    for (const p of points) {
        nightPoly.push(p);
    }
    nightPoly.push([darkPole, 180]);
    nightPoly.push([darkPole, -180]);

    terminatorLayer = L.polygon(nightPoly, {
        color: 'rgba(255, 193, 7, 0.4)',
        fillColor: 'rgba(0, 0, 0, 0.3)',
        fillOpacity: 0.3,
        weight: 1.5,
        interactive: false,
    }).addTo(map);
}

// =========================================================================
// Node Health Overlay
// =========================================================================

const HEALTH_COLORS = {
    excellent: '#66bb6a',
    good:      '#81c784',
    fair:      '#ffa726',
    poor:      '#ef5350',
    critical:  '#e53935',
    unknown:   '#78909c',
};

async function toggleHealthOverlay() {
    healthOverlayActive = document.getElementById('overlayHealth').checked;
    if (healthOverlayActive) {
        await loadNodeHealthData();
    }
    // Re-render markers with health coloring
    rebuildMarkersFromFeatures();
    saveOverlayPrefs();
}

async function loadNodeHealthData() {
    try {
        var resp = await fetch(API_BASE + '/api/node-health');
        if (!resp.ok) return;
        var data = await resp.json();
        nodeHealthScores = {};
        if (data.nodes) {
            for (var i = 0; i < data.nodes.length; i++) {
                var n = data.nodes[i];
                nodeHealthScores[n.node_id] = { score: n.score, status: n.status };
            }
        }
    } catch (e) {
        console.debug('Node health data unavailable:', e);
    }
}

function getHealthColor(nodeId) {
    var hs = nodeHealthScores[nodeId];
    if (!hs) return null;
    return HEALTH_COLORS[hs.status] || HEALTH_COLORS.unknown;
}

function rebuildMarkersFromFeatures() {
    renderMarkers();
}

// =========================================================================
// Topology / Link Visualization (GeoJSON from server)
// =========================================================================

function toggleTopology() {
    showTopology = document.getElementById('overlayTopology').checked;
    if (showTopology) {
        loadTopologyData();
    } else if (topologyLayer) {
        map.removeLayer(topologyLayer);
        topologyLayer = null;
        document.getElementById('countLinks').textContent = '0';
    }
    saveOverlayPrefs();
}

async function loadTopologyData() {
    try {
        const resp = await fetch(API_BASE + '/api/topology/geojson');
        if (!resp.ok) return;
        const geojson = await resp.json();
        renderTopologyGeoJSON(geojson);
    } catch (e) {
        console.debug('Topology data unavailable:', e);
    }
}

function renderTopologyGeoJSON(geojson) {
    if (topologyLayer) {
        map.removeLayer(topologyLayer);
    }

    topologyLayer = L.geoJSON(geojson, {
        style: function(feature) {
            var props = feature.properties || {};
            var color = props.color || '#6b7280';
            var quality = props.quality || 'Unknown';
            var snr = props.snr;
            var weight = 1.5;
            var opacity = 0.5;

            if (quality === 'Excellent')     { weight = 2.5; opacity = 0.8; }
            else if (quality === 'Good')     { weight = 2.2; opacity = 0.75; }
            else if (quality === 'Marginal') { weight = 2.0; opacity = 0.7; }
            else if (quality === 'Poor')     { weight = 1.8; opacity = 0.65; }
            else if (quality === 'Bad')      { weight = 1.5; opacity = 0.6; }

            return {
                color: color,
                weight: weight,
                opacity: opacity,
                dashArray: (snr != null && snr > 0) ? null : '4 6',
                interactive: true,
            };
        },
        onEachFeature: function(feature, layer) {
            var props = feature.properties || {};
            var color = props.color || '#6b7280';
            var snr = props.snr;
            var snrText = (snr != null) ? Number(snr).toFixed(1) + ' dB' : 'unknown';
            var quality = props.quality || 'Unknown';
            var network = props.network || '';
            var linkType = props.link_type || '';

            var popup = '<div class="popup-title" style="color:' + color + '">Mesh Link</div>' +
                '<div class="popup-row"><span class="popup-key">From</span><span class="popup-val">' + esc(props.source || '') + '</span></div>' +
                '<div class="popup-row"><span class="popup-key">To</span><span class="popup-val">' + esc(props.target || '') + '</span></div>' +
                '<div class="popup-row"><span class="popup-key">SNR</span><span class="popup-val">' + snrText + '</span></div>' +
                '<div class="popup-row"><span class="popup-key">Quality</span><span class="popup-val" style="color:' + color + '">' + esc(quality) + '</span></div>';
            if (network) {
                popup += '<div class="popup-row"><span class="popup-key">Network</span><span class="popup-val">' + esc(network) + '</span></div>';
            }
            if (linkType) {
                popup += '<div class="popup-row"><span class="popup-key">Type</span><span class="popup-val">' + esc(linkType) + '</span></div>';
            }
            layer.bindPopup(popup);
        },
    }).addTo(map);

    var linkCount = (geojson.features || []).length;
    document.getElementById('countLinks').textContent = linkCount;
}

// =========================================================================
// Node History & Trajectory Visualization
// =========================================================================

function toggleTrajectoryPanel() {
    historyPanelOpen = !historyPanelOpen;
    var panel = document.getElementById('historyPanel');
    var checkbox = document.getElementById('overlayTrajectory');
    if (historyPanelOpen) {
        panel.style.display = '';
        checkbox.checked = true;
        loadTrackedNodes();
    } else {
        panel.style.display = 'none';
        checkbox.checked = false;
        clearAllTrajectories();
    }
}

async function loadTrackedNodes() {
    var listEl = document.getElementById('historyNodeList');
    try {
        var resp = await fetch(API_BASE + '/api/history/nodes');
        if (!resp.ok) {
            listEl.innerHTML = '<div style="color:#ef5350;font-size:11px;text-align:center;padding:12px">Node history unavailable</div>';
            return;
        }
        var data = await resp.json();
        var nodes = data.nodes || [];
        if (nodes.length === 0) {
            listEl.innerHTML = '<div style="color:#546e7a;font-size:11px;text-align:center;padding:12px">No tracked nodes yet</div>';
            return;
        }
        var html = '';
        for (var i = 0; i < nodes.length; i++) {
            var n = nodes[i];
            var nodeId = n.node_id || n.id || '';
            var count = n.observation_count || n.count || 0;
            var isActive = trajectoryLayers[nodeId] ? ' active' : '';
            html += '<div class="history-node-row" data-node-id="' + esc(nodeId) + '" onclick="toggleTrajectory(this.dataset.nodeId)">' +
                '<span class="history-node-id">' + esc(nodeId) + '</span>' +
                '<span class="history-node-count">' + count + ' pts</span>' +
                '<button class="trajectory-btn' + isActive + '" data-node="' + esc(nodeId) + '">' +
                (isActive ? 'Hide' : 'Show') + '</button>' +
                '</div>';
        }
        listEl.innerHTML = html;
    } catch (e) {
        listEl.innerHTML = '<div style="color:#ef5350;font-size:11px;text-align:center;padding:12px">Failed to load history</div>';
    }
}

async function toggleTrajectory(nodeId) {
    if (trajectoryLayers[nodeId]) {
        // Remove existing trajectory
        map.removeLayer(trajectoryLayers[nodeId]);
        delete trajectoryLayers[nodeId];
        loadTrackedNodes(); // refresh button states
        return;
    }

    try {
        var resp = await fetch(API_BASE + '/api/nodes/' + encodeURIComponent(nodeId) + '/trajectory');
        if (!resp.ok) {
            showToast('No trajectory data for ' + nodeId, true);
            return;
        }
        var geojson = await resp.json();

        if (!geojson.geometry || !geojson.geometry.coordinates || geojson.geometry.coordinates.length < 2) {
            showToast('Not enough points for trajectory', true);
            return;
        }

        // Render trajectory as a Leaflet polyline with gradient
        var coords = geojson.geometry.coordinates;
        var latlngs = coords.map(function(c) { return [c[1], c[0]]; });

        var trajectoryLine = L.polyline(latlngs, {
            color: '#ffc107',
            weight: 3,
            opacity: 0.8,
            dashArray: '6 4',
            interactive: true,
        });

        // Add start/end markers
        var startMarker = L.circleMarker(latlngs[0], {
            radius: 5, fillColor: '#66bb6a', color: '#fff', weight: 1, fillOpacity: 0.9,
        });
        startMarker.bindPopup('<b>' + esc(nodeId) + '</b><br>Start of trajectory');

        var endMarker = L.circleMarker(latlngs[latlngs.length - 1], {
            radius: 5, fillColor: '#ef5350', color: '#fff', weight: 1, fillOpacity: 0.9,
        });
        endMarker.bindPopup('<b>' + esc(nodeId) + '</b><br>Latest position');

        var props = geojson.properties || {};
        trajectoryLine.bindPopup(
            '<div class="popup-title" style="color:#ffc107">Trajectory: ' + esc(nodeId) + '</div>' +
            '<div class="popup-row"><span class="popup-key">Points</span><span class="popup-val">' + coords.length + '</span></div>' +
            '<div class="popup-row"><span class="popup-key">Network</span><span class="popup-val">' + esc(props.network || '') + '</span></div>'
        );

        // Evict oldest trajectory if at capacity
        var activeIds = Object.keys(trajectoryLayers);
        if (activeIds.length >= MAX_TRAJECTORIES) {
            var evictId = activeIds[0];
            map.removeLayer(trajectoryLayers[evictId]);
            delete trajectoryLayers[evictId];
        }

        var group = L.layerGroup([trajectoryLine, startMarker, endMarker]).addTo(map);
        trajectoryLayers[nodeId] = group;

        // Fit map to trajectory bounds
        map.fitBounds(trajectoryLine.getBounds().pad(0.2));
        loadTrackedNodes(); // refresh button states
    } catch (e) {
        showToast('Failed to load trajectory: ' + e.message, true);
    }
}

function clearAllTrajectories() {
    for (var nodeId in trajectoryLayers) {
        if (trajectoryLayers.hasOwnProperty(nodeId)) {
            map.removeLayer(trajectoryLayers[nodeId]);
        }
    }
    trajectoryLayers = {};
}

// =========================================================================
// Service Worker Registration (Offline Tile Caching)
// =========================================================================

function registerServiceWorker() {
    if ('serviceWorker' in navigator) {
        navigator.serviceWorker.register('/sw-tiles.js', { scope: '/' })
            .then(function(reg) {
                console.debug('SW registered:', reg.scope);
            })
            .catch(function(err) {
                console.debug('SW registration skipped:', err.message);
            });
    }
}

// =========================================================================
// WebSocket Real-Time Client
// =========================================================================

function connectWebSocket(port) {
    if (ws && (ws.readyState === WebSocket.CONNECTING || ws.readyState === WebSocket.OPEN)) {
        return; // Already connected or connecting
    }

    var wsUrl = 'ws://' + window.location.hostname + ':' + port;
    try {
        ws = new WebSocket(wsUrl);
    } catch (e) {
        console.debug('WebSocket not available:', e);
        return;
    }

    ws.onopen = function() {
        console.log('WebSocket connected to', wsUrl);
        wsReconnectDelay = 2000; // Reset backoff on success
        setConnectionStatus('connected', 'Live');
    };

    ws.onmessage = function(event) {
        lastWsMessage = Date.now();
        try {
            var msg = JSON.parse(event.data);
            handleRealtimeMessage(msg);
        } catch (e) {
            console.debug('WebSocket message parse error:', e);
        }
    };

    ws.onclose = function() {
        console.debug('WebSocket closed, reconnecting in', wsReconnectDelay, 'ms');
        ws = null;
        scheduleReconnect(port);
    };

    ws.onerror = function() {
        // onclose will fire after onerror, so reconnect happens there
    };
}

function scheduleReconnect(port) {
    if (wsReconnectTimer) clearTimeout(wsReconnectTimer);
    wsReconnectTimer = setTimeout(function() {
        connectWebSocket(port);
    }, wsReconnectDelay);
    // Exponential backoff: 2s, 4s, 8s, 16s, max 30s
    wsReconnectDelay = Math.min(wsReconnectDelay * 2, 30000);
}

function handleRealtimeMessage(msg) {
    if (msg.type === 'node.position' && msg.lat && msg.lon && msg.node_id) {
        updateOrAddNode(msg);
    }
    // Alert events from the alert engine via EventBus
    if (msg.type === 'alert.fired' && msg.data) {
        handleAlertEvent(msg.data);
    }
    // Other event types (node.info, node.telemetry, node.topology)
    // trigger a lightweight refresh of the affected node's popup if open
    if (msg.type === 'node.info' || msg.type === 'node.telemetry') {
        // These don't move markers, but signal data is fresh
        // Full refresh happens on the next polling cycle
    }
}

function updateOrAddNode(msg) {
    var nodeId = msg.node_id;
    var latlng = L.latLng(msg.lat, msg.lon);

    // O(1) lookup via marker registry
    var existing = markerRegistry.get(nodeId);
    if (existing) {
        existing.setLatLng(latlng);
        // Update corresponding feature in allFeatures so next render preserves position
        var idx = featureIndex.get(nodeId);
        if (idx !== undefined && allFeatures[idx]) {
            allFeatures[idx].geometry.coordinates = [msg.lon, msg.lat];
        }
    } else {
        // New node -- add a temporary marker. Full data comes on next poll.
        var network = msg.source || 'meshtastic';
        var color = NETWORK_COLORS[network] || NETWORK_COLORS.meshtastic;
        var marker = L.circleMarker(latlng, {
            radius: 6,
            fillColor: color,
            color: '#fff',
            weight: 1,
            opacity: 0.9,
            fillOpacity: 0.8,
        });
        marker.bindPopup('<b>' + esc(nodeId) + '</b><br><i>Real-time update</i>');
        markerRegistry.set(nodeId, marker);
        if (useClustering && clusterGroup) {
            clusterGroup.addLayer(marker);
        } else if (directGroup) {
            directGroup.addLayer(marker);
        }
    }
}

// =========================================================================
// Alert Panel
// =========================================================================

function toggleAlertPanel() {
    alertPanelOpen = !alertPanelOpen;
    var panel = document.getElementById('alertPanel');
    var checkbox = document.getElementById('overlayAlerts');
    if (alertPanelOpen) {
        panel.classList.add('visible');
    } else {
        panel.classList.remove('visible');
    }
    if (checkbox) checkbox.checked = alertPanelOpen;
}

function handleAlertEvent(alertData) {
    // Prepend to in-memory buffer (newest first)
    alertItems.unshift(alertData);
    if (alertItems.length > MAX_ALERT_ITEMS) {
        alertItems.length = MAX_ALERT_ITEMS;
    }
    renderAlertPanel();
    updateAlertBadge();

    // Show toast for critical alerts
    if (alertData.severity === 'critical') {
        showToast('ALERT: ' + (alertData.message || alertData.alert_type), true);
    }
}

function renderAlertPanel() {
    var body = document.getElementById('alertPanelBody');
    if (!alertItems.length) {
        body.innerHTML = '<div class="alert-empty">No alerts</div>';
        return;
    }
    var html = '';
    for (var i = 0; i < alertItems.length; i++) {
        var a = alertItems[i];
        var sevClass = 'alert-sev-' + (a.severity || 'info');
        var timeStr = '';
        if (a.timestamp) {
            try {
                timeStr = new Date(a.timestamp * 1000).toLocaleTimeString();
            } catch (e) { /* ignore */ }
        }
        html += '<div class="alert-item">' +
            '<span class="alert-severity-dot ' + sevClass + '"></span>' +
            '<div class="alert-item-body">' +
                '<div class="alert-item-msg">' + esc(a.message || a.alert_type || 'Alert') + '</div>' +
                '<div class="alert-item-meta">' +
                    esc(a.node_id || '') +
                    (timeStr ? ' &middot; ' + esc(timeStr) : '') +
                    ' &middot; ' + esc(a.severity || '') +
                '</div>' +
            '</div>' +
        '</div>';
    }
    body.innerHTML = html;
}

function updateAlertBadge() {
    var count = alertItems.length;
    var badge = document.getElementById('headerAlertBadge');
    var badgeCount = document.getElementById('headerAlertCount');
    var panelCount = document.getElementById('alertBadgeCount');
    var overlayCount = document.getElementById('countAlerts');
    badgeCount.textContent = count;
    panelCount.textContent = count;
    if (overlayCount) overlayCount.textContent = count;
    if (count > 0) {
        badge.classList.add('has-alerts');
    } else {
        badge.classList.remove('has-alerts');
    }
}

async function loadInitialAlerts() {
    try {
        var resp = await fetch(API_BASE + '/api/alerts/active');
        if (!resp.ok) return;
        var data = await resp.json();
        var alerts = data.alerts || [];
        // Load in chronological order (oldest first) so newest end up at top
        for (var i = alerts.length - 1; i >= 0; i--) {
            alertItems.push(alerts[i]);
        }
        if (alertItems.length > MAX_ALERT_ITEMS) {
            alertItems.length = MAX_ALERT_ITEMS;
        }
        renderAlertPanel();
        updateAlertBadge();
    } catch (e) {
        console.debug('Failed to load initial alerts:', e);
    }
}

// =========================================================================
// Analytics Panel
// =========================================================================

let analyticsPanelOpen = false;
let analyticsActiveTab = 'growth';
let analyticsCache = {};  // Cache fetched data per tab

function toggleAnalyticsPanel() {
    analyticsPanelOpen = !analyticsPanelOpen;
    var panel = document.getElementById('analyticsPanel');
    var checkbox = document.getElementById('overlayAnalytics');
    // Hide history panel when analytics opens (same position)
    if (analyticsPanelOpen && historyPanelOpen) {
        toggleTrajectoryPanel();
    }
    if (analyticsPanelOpen) {
        panel.classList.add('visible');
        loadAnalyticsTab(analyticsActiveTab);
    } else {
        panel.classList.remove('visible');
    }
    if (checkbox) checkbox.checked = analyticsPanelOpen;
}

function switchAnalyticsTab(tab) {
    analyticsActiveTab = tab;
    var tabs = document.querySelectorAll('.analytics-tab');
    for (var i = 0; i < tabs.length; i++) {
        tabs[i].classList.toggle('active', tabs[i].dataset.tab === tab);
    }
    loadAnalyticsTab(tab);
}

async function loadAnalyticsTab(tab) {
    var body = document.getElementById('analyticsBody');
    body.innerHTML = '<div style="color:#546e7a;font-size:11px;text-align:center;padding:24px">Loading...</div>';

    try {
        if (tab === 'growth') {
            var resp = await fetch(API_BASE + '/api/analytics/growth');
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            var data = await resp.json();
            analyticsCache.growth = data;
            renderGrowthChart(data, body);
        } else if (tab === 'activity') {
            var resp = await fetch(API_BASE + '/api/analytics/activity');
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            var data = await resp.json();
            analyticsCache.activity = data;
            renderActivityHeatmap(data, body);
        } else if (tab === 'ranking') {
            var resp = await fetch(API_BASE + '/api/analytics/ranking');
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            var data = await resp.json();
            analyticsCache.ranking = data;
            renderRankingTable(data, body);
        } else if (tab === 'alerts') {
            var summaryResp = await fetch(API_BASE + '/api/analytics/alert-trends');
            if (!summaryResp.ok) throw new Error('HTTP ' + summaryResp.status);
            var data = await summaryResp.json();
            analyticsCache.alerts = data;
            renderAlertTrends(data, body);
        }
    } catch (e) {
        body.innerHTML = '<div style="color:#ef5350;font-size:11px;text-align:center;padding:24px">Failed to load analytics: ' + esc(e.message) + '</div>';
    }
}

async function showAnalyticsDiagnostic(container, label) {
    try {
        var resp = await fetch(API_BASE + '/api/status');
        var status = await resp.json();
        var nh = status.node_history || {};
        if (!nh.available) {
            container.innerHTML = '<div style="color:#ef5350;font-size:11px;text-align:center;padding:24px">Node history database unavailable &mdash; check server logs for ownership or permission errors.</div>';
        } else if (nh.observation_count === 0) {
            container.innerHTML = '<div style="color:#ffa726;font-size:11px;text-align:center;padding:24px">Recording started &mdash; analytics data will appear after a few collection cycles.</div>';
        } else {
            container.innerHTML = '<div style="color:#546e7a;font-size:11px;text-align:center;padding:24px">No ' + esc(label) + ' in the selected time range (' + nh.observation_count + ' movements in database).</div>';
        }
    } catch (e) {
        container.innerHTML = '<div style="color:#546e7a;font-size:11px;text-align:center;padding:24px">No ' + esc(label) + ' available</div>';
    }
}

function renderGrowthChart(data, container) {
    var buckets = data.buckets || [];
    if (buckets.length === 0) {
        showAnalyticsDiagnostic(container, 'growth data');
        return;
    }

    // Summary stats
    var maxNodes = 0, totalObs = 0;
    for (var i = 0; i < buckets.length; i++) {
        if (buckets[i].unique_nodes > maxNodes) maxNodes = buckets[i].unique_nodes;
        totalObs += buckets[i].observations;
    }
    var latestNodes = buckets[buckets.length - 1].unique_nodes;

    var html = '<div class="analytics-summary-grid">' +
        '<div class="analytics-stat"><div class="analytics-stat-value">' + latestNodes + '</div><div class="analytics-stat-label">Current Nodes</div></div>' +
        '<div class="analytics-stat"><div class="analytics-stat-value">' + maxNodes + '</div><div class="analytics-stat-label">Peak Nodes</div></div>' +
        '<div class="analytics-stat"><div class="analytics-stat-value">' + totalObs + '</div><div class="analytics-stat-label">Movements</div></div>' +
        '</div>';

    // SVG sparkline
    var chartW = 396, chartH = 90, padT = 8, padB = 16, padL = 30, padR = 8;
    var plotW = chartW - padL - padR, plotH = chartH - padT - padB;
    var maxY = maxNodes || 1;

    var points = [];
    var areaPoints = [];
    for (var i = 0; i < buckets.length; i++) {
        var x = padL + (i / Math.max(1, buckets.length - 1)) * plotW;
        var y = padT + plotH - (buckets[i].unique_nodes / maxY) * plotH;
        points.push(x.toFixed(1) + ',' + y.toFixed(1));
        areaPoints.push(x.toFixed(1) + ',' + y.toFixed(1));
    }
    // Close area path
    areaPoints.push((padL + plotW).toFixed(1) + ',' + (padT + plotH).toFixed(1));
    areaPoints.push(padL.toFixed(1) + ',' + (padT + plotH).toFixed(1));

    html += '<div class="analytics-chart"><svg viewBox="0 0 ' + chartW + ' ' + chartH + '">' +
        '<polygon points="' + areaPoints.join(' ') + '" fill="rgba(79,195,247,0.1)" />' +
        '<polyline points="' + points.join(' ') + '" fill="none" stroke="#4fc3f7" stroke-width="1.5" />';

    // Y-axis labels
    html += '<text x="' + (padL - 4) + '" y="' + (padT + 4) + '" fill="#546e7a" font-size="8" text-anchor="end">' + maxY + '</text>';
    html += '<text x="' + (padL - 4) + '" y="' + (padT + plotH) + '" fill="#546e7a" font-size="8" text-anchor="end">0</text>';

    // X-axis labels (first and last timestamps)
    var firstTs = new Date(buckets[0].timestamp * 1000);
    var lastTs = new Date(buckets[buckets.length - 1].timestamp * 1000);
    html += '<text x="' + padL + '" y="' + (chartH - 2) + '" fill="#546e7a" font-size="8">' + firstTs.toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'}) + '</text>';
    html += '<text x="' + (chartW - padR) + '" y="' + (chartH - 2) + '" fill="#546e7a" font-size="8" text-anchor="end">' + lastTs.toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'}) + '</text>';

    html += '</svg></div>';
    html += '<div style="font-size:10px;color:#546e7a;text-align:center">Network growth over ' + buckets.length + ' time buckets (' + (data.bucket_seconds / 3600).toFixed(0) + 'h each)</div>';

    container.innerHTML = html;
}

function renderActivityHeatmap(data, container) {
    var hours = data.hours || [];
    if (hours.length === 0) {
        showAnalyticsDiagnostic(container, 'activity data');
        return;
    }

    var maxVal = Math.max.apply(null, hours) || 1;
    var totalObs = data.total_observations || 0;
    var peakHour = data.peak_hour;

    var html = '<div class="analytics-summary-grid">' +
        '<div class="analytics-stat"><div class="analytics-stat-value">' + totalObs + '</div><div class="analytics-stat-label">Total Moves</div></div>' +
        '<div class="analytics-stat"><div class="analytics-stat-value">' + (peakHour != null ? peakHour + ':00' : '--') + '</div><div class="analytics-stat-label">Peak Hour</div></div>' +
        '<div class="analytics-stat"><div class="analytics-stat-value">' + Math.round(totalObs / 24) + '</div><div class="analytics-stat-label">Avg / Hour</div></div>' +
        '</div>';

    html += '<div style="font-size:10px;color:#78909c;margin-bottom:6px">Movement by Hour of Day (UTC)</div>';
    html += '<div class="heatmap-grid">';
    for (var h = 0; h < 24; h++) {
        var intensity = hours[h] / maxVal;
        var r = Math.round(79 * intensity);
        var g = Math.round(195 * intensity);
        var b = Math.round(247 * intensity);
        var bgColor = 'rgba(' + r + ',' + g + ',' + b + ',' + (0.15 + intensity * 0.7) + ')';
        html += '<div class="heatmap-cell" style="background:' + bgColor + '" data-tip="' + h + ':00 — ' + hours[h] + ' moves"></div>';
    }
    html += '</div>';

    // Bar chart for hours
    var barChartW = 396, barChartH = 80, barPadL = 24, barPadR = 8, barPadT = 4, barPadB = 14;
    var barPlotW = barChartW - barPadL - barPadR;
    var barPlotH = barChartH - barPadT - barPadB;
    var barW = barPlotW / 24 - 1;

    html += '<div class="analytics-chart" style="height:80px"><svg viewBox="0 0 ' + barChartW + ' ' + barChartH + '">';
    for (var h = 0; h < 24; h++) {
        var barH = (hours[h] / maxVal) * barPlotH;
        var barX = barPadL + h * (barW + 1);
        var barY = barPadT + barPlotH - barH;
        var barColor = h === peakHour ? '#4fc3f7' : 'rgba(79,195,247,0.4)';
        html += '<rect x="' + barX.toFixed(1) + '" y="' + barY.toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + barH.toFixed(1) + '" fill="' + barColor + '" rx="1" />';
    }
    // X labels
    for (var h = 0; h < 24; h += 6) {
        html += '<text x="' + (barPadL + h * (barW + 1) + barW / 2).toFixed(1) + '" y="' + (barChartH - 2) + '" fill="#546e7a" font-size="8" text-anchor="middle">' + h + 'h</text>';
    }
    html += '</svg></div>';

    container.innerHTML = html;
}

function renderRankingTable(data, container) {
    var nodes = data.nodes || [];
    if (nodes.length === 0) {
        showAnalyticsDiagnostic(container, 'ranking data');
        return;
    }

    var html = '<table class="ranking-table"><thead><tr>' +
        '<th>#</th><th>Node</th><th>Network</th><th style="text-align:right">Moves</th><th style="text-align:right">Active</th>' +
        '</tr></thead><tbody>';

    for (var i = 0; i < nodes.length; i++) {
        var n = nodes[i];
        var activeMins = Math.round(n.active_seconds / 60);
        var activeStr = activeMins > 60 ? (activeMins / 60).toFixed(1) + 'h' : activeMins + 'm';
        html += '<tr>' +
            '<td class="ranking-rank">' + (i + 1) + '</td>' +
            '<td class="ranking-node">' + esc(n.node_id) + '</td>' +
            '<td class="ranking-network">' + esc(n.network || '') + '</td>' +
            '<td class="ranking-count">' + n.observation_count + '</td>' +
            '<td class="ranking-count">' + activeStr + '</td>' +
            '</tr>';
    }

    html += '</tbody></table>';
    container.innerHTML = html;
}

function renderAlertTrends(data, container) {
    var buckets = data.buckets || [];
    if (buckets.length === 0) {
        container.innerHTML = '<div style="color:#546e7a;font-size:11px;text-align:center;padding:24px">No alert trend data available</div>';
        return;
    }

    var totalAlerts = data.total_alerts || 0;
    var totalCritical = 0, totalWarning = 0, totalInfo = 0;
    var maxBucketTotal = 0;
    for (var i = 0; i < buckets.length; i++) {
        totalCritical += buckets[i].critical || 0;
        totalWarning += buckets[i].warning || 0;
        totalInfo += buckets[i].info || 0;
        if (buckets[i].total > maxBucketTotal) maxBucketTotal = buckets[i].total;
    }

    var html = '<div class="analytics-summary-grid">' +
        '<div class="analytics-stat"><div class="analytics-stat-value" style="color:#ef5350">' + totalCritical + '</div><div class="analytics-stat-label">Critical</div></div>' +
        '<div class="analytics-stat"><div class="analytics-stat-value" style="color:#ffa726">' + totalWarning + '</div><div class="analytics-stat-label">Warning</div></div>' +
        '<div class="analytics-stat"><div class="analytics-stat-value" style="color:#42a5f5">' + totalInfo + '</div><div class="analytics-stat-label">Info</div></div>' +
        '</div>';

    // Stacked bar chart
    var chartW = 396, chartH = 100, padL = 30, padR = 8, padT = 8, padB = 16;
    var plotW = chartW - padL - padR, plotH = chartH - padT - padB;
    var maxY = maxBucketTotal || 1;
    var barW = Math.max(3, plotW / buckets.length - 1);

    html += '<div class="analytics-chart"><svg viewBox="0 0 ' + chartW + ' ' + chartH + '">';

    for (var i = 0; i < buckets.length; i++) {
        var x = padL + i * (barW + 1);
        var b = buckets[i];

        // Stack: info (bottom), warning (middle), critical (top)
        var infoH = ((b.info || 0) / maxY) * plotH;
        var warnH = ((b.warning || 0) / maxY) * plotH;
        var critH = ((b.critical || 0) / maxY) * plotH;

        var baseY = padT + plotH;
        if (infoH > 0) {
            html += '<rect x="' + x.toFixed(1) + '" y="' + (baseY - infoH).toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + infoH.toFixed(1) + '" fill="#42a5f5" rx="1" />';
        }
        baseY -= infoH;
        if (warnH > 0) {
            html += '<rect x="' + x.toFixed(1) + '" y="' + (baseY - warnH).toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + warnH.toFixed(1) + '" fill="#ffa726" rx="1" />';
        }
        baseY -= warnH;
        if (critH > 0) {
            html += '<rect x="' + x.toFixed(1) + '" y="' + (baseY - critH).toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + critH.toFixed(1) + '" fill="#ef5350" rx="1" />';
        }
    }

    // Y-axis
    html += '<text x="' + (padL - 4) + '" y="' + (padT + 4) + '" fill="#546e7a" font-size="8" text-anchor="end">' + maxY + '</text>';
    html += '<text x="' + (padL - 4) + '" y="' + (padT + plotH) + '" fill="#546e7a" font-size="8" text-anchor="end">0</text>';

    html += '</svg></div>';
    html += '<div style="font-size:10px;color:#546e7a;text-align:center">' + totalAlerts + ' total alerts across ' + buckets.length + ' time buckets</div>';

    container.innerHTML = html;
}

function exportAnalytics(format) {
    var data = analyticsCache[analyticsActiveTab];
    if (!data) {
        showToast('No data to export', true);
        return;
    }

    var content, filename, mimeType;
    if (format === 'json') {
        content = JSON.stringify(data, null, 2);
        filename = 'meshforge_analytics_' + analyticsActiveTab + '.json';
        mimeType = 'application/json';
    } else {
        // CSV export
        content = analyticsDataToCsv(analyticsActiveTab, data);
        filename = 'meshforge_analytics_' + analyticsActiveTab + '.csv';
        mimeType = 'text/csv';
    }

    var blob = new Blob([content], { type: mimeType });
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    showToast('Exported ' + filename);
}

function analyticsDataToCsv(tab, data) {
    var lines = [];
    if (tab === 'growth') {
        lines.push('timestamp,unique_nodes,observations');
        var buckets = data.buckets || [];
        for (var i = 0; i < buckets.length; i++) {
            var b = buckets[i];
            lines.push(b.timestamp + ',' + b.unique_nodes + ',' + b.observations);
        }
    } else if (tab === 'activity') {
        lines.push('hour,observation_count');
        var hours = data.hours || [];
        for (var h = 0; h < hours.length; h++) {
            lines.push(h + ',' + hours[h]);
        }
    } else if (tab === 'ranking') {
        lines.push('rank,node_id,network,observation_count,active_seconds');
        var nodes = data.nodes || [];
        for (var i = 0; i < nodes.length; i++) {
            var n = nodes[i];
            lines.push((i + 1) + ',' + n.node_id + ',' + (n.network || '') + ',' + n.observation_count + ',' + n.active_seconds);
        }
    } else if (tab === 'alerts') {
        lines.push('timestamp,critical,warning,info,total');
        var buckets = data.buckets || [];
        for (var i = 0; i < buckets.length; i++) {
            var b = buckets[i];
            lines.push(b.timestamp + ',' + (b.critical || 0) + ',' + (b.warning || 0) + ',' + (b.info || 0) + ',' + (b.total || 0));
        }
    }
    return lines.join('\n');
}

// =========================================================================
// NOAA Weather Alerts Overlay
// =========================================================================

const SEVERITY_COLORS = {
    Extreme:  '#d32f2f',
    Severe:   '#f44336',
    Moderate: '#ff9800',
    Minor:    '#ffeb3b',
    Unknown:  '#9e9e9e',
};

const SEVERITY_FILL_OPACITY = {
    Extreme:  0.35,
    Severe:   0.25,
    Moderate: 0.20,
    Minor:    0.15,
    Unknown:  0.10,
};

function toggleWeatherAlerts() {
    showWeatherAlerts = document.getElementById('overlayWeatherAlerts').checked;
    if (showWeatherAlerts) {
        loadWeatherAlerts();
    } else if (weatherAlertLayer) {
        map.removeLayer(weatherAlertLayer);
        weatherAlertLayer = null;
        weatherAlertCount = 0;
        updateWeatherAlertCount();
    }
    saveOverlayPrefs();
}

async function loadWeatherAlerts() {
    try {
        var resp = await fetchWithRetry(API_BASE + '/api/weather/alerts', 1, 2000);
        if (!resp.ok) {
            console.debug('Weather alerts unavailable:', resp.status);
            return;
        }
        var data = await resp.json();
        renderWeatherAlerts(data);
    } catch (e) {
        console.debug('Weather alerts fetch failed:', e);
    }
}

function renderWeatherAlerts(data) {
    if (weatherAlertLayer) {
        map.removeLayer(weatherAlertLayer);
        weatherAlertLayer = null;
    }

    var features = data.features || [];
    weatherAlertCount = features.length;
    updateWeatherAlertCount();

    if (features.length === 0) return;

    weatherAlertLayer = L.geoJSON(data, {
        style: function(feature) {
            var props = feature.properties || {};
            var severity = props.severity || 'Unknown';
            var color = safeColor(SEVERITY_COLORS[severity] || SEVERITY_COLORS.Unknown);
            var fillOpacity = SEVERITY_FILL_OPACITY[severity] || 0.15;
            return {
                color: color,
                weight: 2,
                opacity: 0.7,
                fillColor: color,
                fillOpacity: fillOpacity,
                interactive: true,
            };
        },
        onEachFeature: function(feature, layer) {
            var props = feature.properties || {};
            var severity = props.severity || 'Unknown';
            var color = safeColor(SEVERITY_COLORS[severity] || SEVERITY_COLORS.Unknown);

            var popup = '<div class="popup-title" style="color:' + color + '">' + esc(props.event || 'Weather Alert') + '</div>';
            popup += '<div class="popup-network" style="color:' + color + '">' + esc(severity) + ' &mdash; ' + esc(props.urgency || '') + '</div>';

            if (props.headline) {
                popup += '<div class="popup-row" style="font-size:11px;color:#b0bec5;margin:4px 0">' + esc(props.headline) + '</div>';
            }
            if (props.area_desc) {
                popup += '<div class="popup-row"><span class="popup-key">Area</span><span class="popup-val" style="font-size:10px">' + esc(props.area_desc) + '</span></div>';
            }
            if (props.onset) {
                try {
                    var onsetStr = new Date(props.onset).toLocaleString();
                    popup += '<div class="popup-row"><span class="popup-key">Onset</span><span class="popup-val">' + esc(onsetStr) + '</span></div>';
                } catch (e) { /* ignore */ }
            }
            if (props.expires) {
                try {
                    var expiresStr = new Date(props.expires).toLocaleString();
                    popup += '<div class="popup-row"><span class="popup-key">Expires</span><span class="popup-val">' + esc(expiresStr) + '</span></div>';
                } catch (e) { /* ignore */ }
            }
            if (props.sender_name) {
                popup += '<div class="popup-row"><span class="popup-key">Source</span><span class="popup-val" style="font-size:10px">' + esc(props.sender_name) + '</span></div>';
            }
            if (props.certainty) {
                popup += '<div class="popup-row"><span class="popup-key">Certainty</span><span class="popup-val">' + esc(props.certainty) + '</span></div>';
            }

            layer.bindPopup(popup, { maxWidth: 350 });
        },
    }).addTo(map);
}

function updateWeatherAlertCount() {
    var el = document.getElementById('countWeatherAlerts');
    if (el) el.textContent = weatherAlertCount;
}

// =========================================================================
// Coverage Heatmap (node density from history DB)
// =========================================================================

function toggleCoverageHeatmap() {
    showHeatmap = document.getElementById('overlayHeatmap').checked;
    if (showHeatmap) {
        loadCoverageHeatmap();
    } else if (heatmapLayer) {
        map.removeLayer(heatmapLayer);
        heatmapLayer = null;
        document.getElementById('countHeatmapCells').textContent = '0';
    }
    saveOverlayPrefs();
}

async function loadCoverageHeatmap() {
    try {
        var heatUrl = API_BASE + '/api/heatmap';
        var heatBbox = _getActiveBbox();
        if (heatBbox) heatUrl += '?bbox=' + heatBbox;
        var resp = await fetchWithRetry(heatUrl, 1, 2000);
        if (!resp.ok) {
            console.debug('Heatmap data unavailable:', resp.status);
            return;
        }
        var data = await resp.json();
        renderCoverageHeatmap(data);
    } catch (e) {
        console.debug('Heatmap fetch failed:', e);
    }
}

function renderCoverageHeatmap(data) {
    var points = data.points || [];
    document.getElementById('countHeatmapCells').textContent = points.length;

    if (points.length === 0) {
        if (heatmapLayer) {
            map.removeLayer(heatmapLayer);
            heatmapLayer = null;
        }
        return;
    }

    // Update IN PLACE on refresh: removing and re-creating the layer every
    // 60 s blanked and repainted the canvas (operator 2026-09-25).
    if (heatmapLayer && typeof heatmapLayer.setLatLngs === 'function') {
        heatmapLayer.setLatLngs(points);
        return;
    }
    if (heatmapLayer) {
        map.removeLayer(heatmapLayer);
        heatmapLayer = null;
    }

    // Leaflet.heat expects [[lat, lon, intensity], ...]
    heatmapLayer = L.heatLayer(points, {
        radius: 25,
        blur: 15,
        maxZoom: 17,
        max: 1.0,
        minOpacity: 0.15,
        gradient: {
            0.0: '#1a237e',
            0.25: '#0d47a1',
            0.5: '#ff6f00',
            0.75: '#ff3d00',
            1.0: '#d50000',
        },
    }).addTo(map);
}

// =========================================================================
// Health Check (data staleness indicator)
// =========================================================================

async function checkDataHealth() {
    try {
        const resp = await fetch(API_BASE + '/api/health');
        if (!resp.ok) return;
        const health = await resp.json();
        if (health.status === 'critical') {
            setConnectionStatus('error', 'Critical');
            showToast('Health: critical -- sources may be unreachable', true);
        } else if (health.status === 'degraded') {
            setConnectionStatus('error', 'Degraded');
            showToast('Health: degraded -- some sources failing', true);
        }
    } catch (e) {
        // Silently ignore health check failures
    }
}

// =========================================================================
// Auto-refresh
// =========================================================================

// Visibility-aware polling — pause when tab is hidden to save Pi resources
var _refreshInterval = null;
var REFRESH_MS = 60 * 1000;

function startPolling() {
    if (_refreshInterval) return;
    _refreshInterval = setInterval(function() {
        loadNodeData();
        if (showTopology) loadTopologyData();
        if (showWeatherAlerts) loadWeatherAlerts();
        if (showHeatmap) loadCoverageHeatmap();
    }, REFRESH_MS);
}

function stopPolling() {
    if (_refreshInterval) {
        clearInterval(_refreshInterval);
        _refreshInterval = null;
    }
}

startPolling();

// Periodic health check (every 2 minutes)
var _healthInterval = setInterval(checkDataHealth, 2 * 60 * 1000);

// WebSocket staleness detection — force reconnect if no message in 90s on an "open" connection
var _wsStaleInterval = setInterval(function() {
    if (ws && ws.readyState === WebSocket.OPEN && lastWsMessage > 0) {
        if (Date.now() - lastWsMessage > 90000) {
            console.debug('WebSocket stale, forcing reconnect');
            ws.close();
        }
    }
}, 60000);

// Tile health watchdog — detect white screen and force redraw
var _lastTileRedraw = 0;
var TILE_REDRAW_COOLDOWN = 15000; // 15s between redraws to avoid storms on Pi

function checkTileHealth() {
    if (!currentTileLayer || !map) return;
    var container = currentTileLayer.getContainer();
    if (!container) return;
    var imgs = container.querySelectorAll('img');
    var blank = 0;
    imgs.forEach(function(img) {
        // naturalWidth <= 1 catches both failed loads (0) and 1x1 blank tiles
        if (img.complete && img.naturalWidth <= 1) blank++;
    });
    if (imgs.length > 4 && blank / imgs.length > 0.5 && navigator.onLine) {
        var now = Date.now();
        if (now - _lastTileRedraw < TILE_REDRAW_COOLDOWN) return;
        _lastTileRedraw = now;
        console.warn('Tile health: ' + blank + '/' + imgs.length + ' blank, forcing redraw');
        currentTileLayer.redraw();
    }
}

var _tileHealthInterval = setInterval(checkTileHealth, 30 * 1000);

// Pause polling when tab hidden, resume + refresh when visible
document.addEventListener('visibilitychange', function() {
    if (document.hidden) {
        stopPolling();
    } else {
        startPolling();
        if (Date.now() - lastLoadTime > 30000) {
            loadNodeData();
            if (healthOverlayActive) loadNodeHealthData();
            if (showWeatherAlerts) loadWeatherAlerts();
        }
    }
});

// Cleanup on page unload to prevent leaked timers and connections
window.addEventListener('beforeunload', function() {
    stopPolling();
    clearInterval(_healthInterval);
    clearInterval(_wsStaleInterval);
    clearInterval(_tileHealthInterval);
    if (ws) { try { ws.close(); } catch (e) { /* ignore */ } }
});

// =========================================================================
// Init
// =========================================================================

document.addEventListener('DOMContentLoaded', function() {
    initMap();
    registerServiceWorker();
});
