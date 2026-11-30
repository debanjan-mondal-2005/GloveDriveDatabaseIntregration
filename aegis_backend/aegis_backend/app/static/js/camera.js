/**
 * camera.js — Live camera feed integration for NEON DRIVE.
 *
 * Uses backend endpoints only (never exposes ESP32-CAM IP or secrets to frontend):
 *   GET /api/camera/stream -> persistent multipart MJPEG/PNG stream fed by RAW1 pipeline
 *   GET /latest.jpg        -> single-fetch Blob fallback (110 ms) if multipart stream fails
 *   GET /api/camera/status -> camera health / frame age / cam_ok / fps
 */

const Camera = (() => {
    const BLOB_FALLBACK_MS = 110;
    const RES_MODES = [
        { key: 'hqvga', label: 'Res: HQVGA 240p' },
        { key: 'qqvga', label: 'Res: Fast 160p' },
        { key: 'qvga',  label: 'Res: QVGA 320p' },
    ];
    const POSE_EDGES = [
        [0, 1], [0, 2], [1, 3], [2, 4],
        [5, 6], [5, 7], [7, 9], [6, 8], [8, 10],
        [5, 11], [6, 12], [11, 12],
        [11, 13], [13, 15], [12, 14], [14, 16],
    ];

    let _mode = 'none'; // 'mjpeg' | 'blob' | 'none'
    let _blobTimer = null;
    let _blobInFlight = false;
    let _blobUrl = null;
    let _failCount = 0;
    let _lastFrameTime = 0;
    let _currentState = 'offline'; // 'live' | 'reconnecting' | 'offline'
    let _lastFps = null;
    let _camDiag = null;
    let _resKey = 'hqvga';
    let _resHoldUntil = 0;

    let _feedEl, _overlayEl, _offlineEl, _offlineMsgEl, _offlineSubEl;
    let _statusBadgeEl, _liveDotEl, _reconnOverlayEl;
    let _infoTextEl, _fpsTextEl, _personBadgeEl, _reconnBtnEl, _fsBtnEl, _resBtnEl;

    function init() {
        _feedEl = document.getElementById('cam-feed');
        _overlayEl = document.getElementById('cam-overlay-canvas');
        _offlineEl = document.getElementById('cam-offline-state');
        _offlineMsgEl = document.getElementById('cam-offline-msg');
        _offlineSubEl = document.getElementById('cam-offline-sub');
        _statusBadgeEl = document.getElementById('cam-status-badge');
        _liveDotEl = document.getElementById('cam-live-dot');
        _reconnOverlayEl = document.getElementById('cam-reconnecting-overlay');
        _infoTextEl = document.getElementById('cam-info-text');
        _fpsTextEl = document.getElementById('cam-fps-text');
        _personBadgeEl = document.getElementById('cam-person-badge');
        _reconnBtnEl = document.getElementById('cam-reconnect-btn');
        _fsBtnEl = document.getElementById('cam-fullscreen-btn');
        _resBtnEl = document.getElementById('cam-res-btn');

        if (_reconnBtnEl) _reconnBtnEl.addEventListener('click', reconnect);
        if (_fsBtnEl) _fsBtnEl.addEventListener('click', _toggleFullscreen);
        if (_resBtnEl) _resBtnEl.addEventListener('click', _toggleResolution);

        _syncResButton(_resKey);
        setOffline('STREAM UNAVAILABLE', 'Waiting for backend and ESP32-CAM connection');
    }

    function updateFromSnapshot(snap) {
        if (!snap) return;
        const nodes = snap.nodes || [];
        const camNode = nodes.find(n => n.id === 'cam');
        const camStatus = camNode ? camNode.status : 'OFFLINE';
        const camData = camNode && camNode.data ? camNode.data : {};

        _lastFps = camData.fps != null ? Number(camData.fps).toFixed(1) : null;
        _camDiag = camData;

        if (camData.res && Date.now() > _resHoldUntil) {
            _syncResButton(String(camData.res).toLowerCase());
        }
        if (snap.cam_t) {
            _lastFrameTime = Math.max(_lastFrameTime, Number(snap.cam_t) * 1000);
        }

        if (_fpsTextEl) {
            _fpsTextEl.textContent = _lastFps !== null && camStatus === 'ONLINE'
                ? `FPS: ${_lastFps}`
                : 'FPS: --';
        }

        if (camStatus === 'ONLINE' && camData.cam_ok === false) {
            _stopStreams();
            setOffline(
                'CAMERA SENSOR INIT FAILED',
                `ESP32-CAM connected but sensor error (${camData.cam_err || 'unknown'})`
            );
            return;
        }

        const hasFrame = Boolean(snap.cam);
        _renderVision(hasFrame ? snap.vision : null, hasFrame);

        if (hasFrame && (camStatus === 'ONLINE' || !camNode)) {
            if (_mode === 'none') {
                _startMjpegStream();
            } else if (_currentState === 'live') {
                _updateTimestampLabel();
            }
        } else if (hasFrame) {
            if (_mode === 'none') _startMjpegStream();
        } else {
            _stopStreams();
            const sub = camStatus === 'ONLINE'
                ? 'ESP32-CAM online — waiting for first video frame'
                : 'Waiting for ESP32-CAM video stream via backend';
            setOffline('STREAM UNAVAILABLE', sub);
        }
    }

    function setOffline(title = 'STREAM UNAVAILABLE', subtitle = 'Backend or ESP32-CAM disconnected') {
        _stopStreams();
        _currentState = 'offline';

        if (_feedEl) {
            _feedEl.onload = null;
            _feedEl.onerror = null;
            _feedEl.classList.remove('visible');
            _feedEl.removeAttribute('src');
        }
        if (_offlineEl) _offlineEl.style.display = 'flex';
        if (_offlineMsgEl) _offlineMsgEl.textContent = title;
        if (_offlineSubEl) _offlineSubEl.textContent = subtitle;
        if (_reconnOverlayEl) _reconnOverlayEl.classList.add('hidden');
        if (_statusBadgeEl) {
            _statusBadgeEl.className = 'status-badge badge-danger';
            _statusBadgeEl.textContent = 'STREAM UNAVAILABLE';
        }
        if (_liveDotEl) _liveDotEl.className = 'indicator-dot text-danger';
        if (_infoTextEl) _infoTextEl.textContent = `Camera: ${title}`;
        if (_fpsTextEl) _fpsTextEl.textContent = 'FPS: --';
        _renderVision(null, false);
    }

    function _setLive() {
        _currentState = 'live';
        if (_feedEl) _feedEl.classList.add('visible');
        if (_offlineEl) _offlineEl.style.display = 'none';
        if (_reconnOverlayEl) _reconnOverlayEl.classList.add('hidden');
        if (_statusBadgeEl) {
            _statusBadgeEl.className = 'status-badge badge-success';
            _statusBadgeEl.textContent = 'LIVE';
        }
        if (_liveDotEl) _liveDotEl.className = 'indicator-dot text-teal';
        _updateTimestampLabel();
    }

    function _setReconnecting() {
        _currentState = 'reconnecting';
        if (_reconnOverlayEl) _reconnOverlayEl.classList.remove('hidden');
        if (_statusBadgeEl) {
            _statusBadgeEl.className = 'status-badge badge-warning';
            _statusBadgeEl.textContent = 'RECONNECTING';
        }
        if (_liveDotEl) _liveDotEl.className = 'indicator-dot text-amber';
        if (_infoTextEl) _infoTextEl.textContent = 'Camera: Attempting to reconnect stream...';
    }

    function _revokeBlobUrl() {
        if (_blobUrl) {
            URL.revokeObjectURL(_blobUrl);
            _blobUrl = null;
        }
    }

    function _stopStreams() {
        _mode = 'none';
        if (_blobTimer) {
            clearInterval(_blobTimer);
            _blobTimer = null;
        }
        _blobInFlight = false;
        _revokeBlobUrl();
    }

    function _startMjpegStream() {
        if (!_feedEl) return;
        _stopStreams();
        _mode = 'mjpeg';
        _failCount = 0;

        const baseUrl = API.getBaseUrl();
        const tok = API.getToken ? API.getToken() : null;
        const streamUrl = `${baseUrl}/api/camera/stream?t=${Date.now()}${tok ? '&token=' + encodeURIComponent(tok) : ''}`;

        _feedEl.onload = () => {
            if (_mode !== 'mjpeg') return;
            _failCount = 0;
            _lastFrameTime = Date.now();
            _setLive();
        };

        _feedEl.onerror = () => {
            if (_mode !== 'mjpeg') return;
            _failCount += 1;
            _setReconnecting();
            _startBlobFallback();
        };

        _feedEl.src = streamUrl;
    }

    function _startBlobFallback() {
        if (_mode === 'blob') return;
        _mode = 'blob';
        if (_feedEl) {
            _feedEl.onload = null;
            _feedEl.onerror = null;
        }
        _blobTimer = setInterval(_fetchBlobFrame, BLOB_FALLBACK_MS);
        _fetchBlobFrame();
    }

    async function _fetchBlobFrame() {
        if (!_feedEl || _mode !== 'blob' || _blobInFlight) return;
        _blobInFlight = true;
        try {
            const baseUrl = API.getBaseUrl();
            const tok = API.getToken ? API.getToken() : null;
            const frameUrl = `${baseUrl}/latest.jpg?t=${Date.now()}${tok ? '&token=' + encodeURIComponent(tok) : ''}`;
            const res = await fetch(frameUrl, {
                credentials: 'same-origin',
                headers: API.authHeaders ? API.authHeaders() : {},
            });
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const blob = await res.blob();
            if (_mode !== 'blob') return;
            const nextUrl = URL.createObjectURL(blob);
            _feedEl.src = nextUrl;
            _revokeBlobUrl();
            _blobUrl = nextUrl;
            _failCount = 0;
            _lastFrameTime = Date.now();
            _setLive();
        } catch (_) {
            _failCount += 1;
            if (_failCount >= 3 && _failCount < 8) {
                _setReconnecting();
            } else if (_failCount >= 8) {
                setOffline('STREAM UNAVAILABLE', 'Unable to fetch frames from backend');
            }
        } finally {
            _blobInFlight = false;
        }
    }

    function _syncResButton(resKey) {
        const idx = RES_MODES.findIndex(m => m.key === resKey);
        const mode = idx >= 0 ? RES_MODES[idx] : RES_MODES[0];
        _resKey = mode.key;
        if (_resBtnEl) {
            _resBtnEl.textContent = mode.label;
        }
    }

    async function _toggleResolution() {
        const curIdx = RES_MODES.findIndex(m => m.key === _resKey);
        const nextMode = RES_MODES[(curIdx + 1) % RES_MODES.length];
        _resHoldUntil = Date.now() + 2500;
        _syncResButton(nextMode.key);
        try {
            await API.sendCommand({ cmd: 'cam_res', res: nextMode.key });
        } catch (_) {
            // Keep UI responsive; next telemetry heartbeat reconciles actual res
        }
    }

    function _updateTimestampLabel() {
        if (!_infoTextEl || !_lastFrameTime) return;
        const ts = new Date(_lastFrameTime).toLocaleTimeString();
        const resTag = _resKey ? _resKey.toUpperCase() : 'RAW1';
        _infoTextEl.textContent = `Camera: LIVE (${resTag}) • Last frame ${ts}`;
    }

    async function reconnect() {
        _failCount = 0;
        _setReconnecting();
        try {
            const camStatus = await API.getCameraStatus();
            if (camStatus && (camStatus.frame_available || camStatus.cam_node_status === 'ONLINE')) {
                _startMjpegStream();
            } else {
                setOffline(
                    'STREAM UNAVAILABLE',
                    camStatus && camStatus.cam_node_status === 'ONLINE'
                        ? 'ESP32-CAM connected — no frame captured yet'
                        : 'ESP32-CAM is offline'
                );
            }
        } catch (_) {
            setOffline('STREAM UNAVAILABLE', 'Backend unreachable');
        }
    }

    function _clearOverlay() {
        if (!_overlayEl) return;
        const ctx = _overlayEl.getContext('2d');
        if (ctx) ctx.clearRect(0, 0, _overlayEl.width, _overlayEl.height);
    }

    function _renderVision(vision, hasFrame) {
        if (_personBadgeEl) {
            if (!hasFrame || !vision) {
                _personBadgeEl.className = 'status-badge badge-info';
                _personBadgeEl.textContent = 'AI: STANDBY';
            } else if (!vision.model_loaded) {
                _personBadgeEl.className = 'status-badge badge-danger';
                _personBadgeEl.textContent = 'AI: NO MODEL';
            } else if (vision.person_detected) {
                const pct = Math.round(Number(vision.confidence || 0) * 100);
                const cnt = Number(vision.person_count || 1);
                const syncedTag = Number(vision.db_synced_count || 0) > 0 ? ' • DB SYNCED' : ' • SYNCING';
                _personBadgeEl.className = 'status-badge badge-warning';
                _personBadgeEl.textContent = cnt > 1
                    ? `${cnt} PEOPLE (${pct}%)${syncedTag}`
                    : `PERSON DETECTED (${pct}%)${syncedTag}`;
            } else {
                _personBadgeEl.className = 'status-badge badge-cyan';
                _personBadgeEl.textContent = 'AI: NO PERSON';
            }
        }

        if (!_overlayEl || !_feedEl || !hasFrame || !vision || !vision.person_detected) {
            _clearOverlay();
            return;
        }

        const cw = _overlayEl.clientWidth;
        const ch = _overlayEl.clientHeight;
        if (cw <= 0 || ch <= 0) {
            _clearOverlay();
            return;
        }
        if (_overlayEl.width !== cw || _overlayEl.height !== ch) {
            _overlayEl.width = cw;
            _overlayEl.height = ch;
        }
        const ctx = _overlayEl.getContext('2d');
        if (!ctx) return;
        ctx.clearRect(0, 0, cw, ch);

        const nw = _feedEl.naturalWidth || cw;
        const nh = _feedEl.naturalHeight || ch;
        const scale = Math.min(cw / nw, ch / nh);
        const rw = nw * scale;
        const rh = nh * scale;
        const ox = (cw - rw) * 0.5;
        const oy = (ch - rh) * 0.5;

        const dets = Array.isArray(vision.detections) ? vision.detections : [];
        for (const det of dets) {
            const x1 = ox + Number(det.x1 || 0) * rw;
            const y1 = oy + Number(det.y1 || 0) * rh;
            const x2 = ox + Number(det.x2 || 0) * rw;
            const y2 = oy + Number(det.y2 || 0) * rh;
            const bw = Math.max(2, x2 - x1);
            const bh = Math.max(2, y2 - y1);
            const pct = Math.round(Number(det.confidence || 0) * 100);

            ctx.lineWidth = 2;
            ctx.strokeStyle = '#ff9f1c';
            ctx.strokeRect(x1, y1, bw, bh);

            const label = `PERSON ${pct}%`;
            ctx.font = '600 11px "JetBrains Mono", monospace';
            const tw = ctx.measureText(label).width;
            const ly = y1 >= 18 ? y1 - 18 : y1;
            ctx.fillStyle = 'rgba(255, 159, 28, 0.92)';
            ctx.fillRect(x1, ly, tw + 10, 18);
            ctx.fillStyle = '#060911';
            ctx.fillText(label, x1 + 5, ly + 13);

            const kpts = Array.isArray(det.keypoints) ? det.keypoints : [];
            if (kpts.length >= 17) {
                ctx.lineWidth = 1.5;
                ctx.strokeStyle = 'rgba(0, 240, 255, 0.85)';
                for (const [a, b] of POSE_EDGES) {
                    const ka = kpts[a];
                    const kb = kpts[b];
                    if (!ka || !kb || ka[2] < 0.35 || kb[2] < 0.35) continue;
                    ctx.beginPath();
                    ctx.moveTo(ox + ka[0] * rw, oy + ka[1] * rh);
                    ctx.lineTo(ox + kb[0] * rw, oy + kb[1] * rh);
                    ctx.stroke();
                }
                ctx.fillStyle = '#00f0ff';
                for (const kp of kpts) {
                    if (!kp || kp[2] < 0.35) continue;
                    ctx.beginPath();
                    ctx.arc(ox + kp[0] * rw, oy + kp[1] * rh, 2.5, 0, Math.PI * 2);
                    ctx.fill();
                }
            }
        }
    }

    function _toggleFullscreen() {
        const vp = document.getElementById('camera-viewport');
        if (!vp) return;
        if (!document.fullscreenElement) {
            if (vp.requestFullscreen) vp.requestFullscreen().catch(() => {});
        } else if (document.exitFullscreen) {
            document.exitFullscreen().catch(() => {});
        }
    }

    return { init, updateFromSnapshot, setOffline, reconnect };
})();
