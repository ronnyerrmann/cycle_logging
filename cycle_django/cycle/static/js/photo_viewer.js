/*
 * Photo viewer: shows a photo together with the previous/next photos and a small map.
 * - The set of photos is frozen when the viewer is opened: only the photos inside the main map's current view.
 * - The order (what previous/next means) is selected by the user, see PhotoViewer.SORTS.
 * - The previous/next CACHE_RANGE photos are preloaded.
 * Only uses Leaflet, which is already loaded for the main map.
 */
(function () {
  'use strict';

  const CACHE_RANGE = 3;       // number of photos before/after the current one that are preloaded
  const FILMSTRIP_RANGE = 3;   // number of thumbnails before/after the current one in the film strip
  const KM_PER_DEG = 111.195;  // km per degree latitude
  const STORAGE_KEY = 'photoViewerSettings';

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (key === 'text') node.textContent = value;
      else if (key === 'class') node.className = value;
      else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value);
    }
    for (const child of children || []) node.append(child);
    return node;
  }

  function mod(n, m) { return ((n % m) + m) % m; }

  function timeOr(photo, fallback) { return photo.t === null || photo.t === undefined ? fallback : photo.t; }

  function formatKm(km) { return km < 1 ? `${Math.round(km * 1000)} m` : `${km.toFixed(km < 10 ? 2 : 1)} km`; }

  function loadSettings() {
    try { return JSON.parse(localStorage.getItem(STORAGE_KEY)) || {}; } catch (e) { return {}; }
  }

  function saveSettings(settings) {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(settings)); } catch (e) { /* private mode */ }
  }

  class PhotoViewer {
    /**
     * @param options.photos     [{f: filename, d: description, lat, lon, t: unix time or null, w, h: thumbnail size}]
     * @param options.map        the main Leaflet map, its view defines which photos are used
     * @param options.imageUrl   base URL of the full size images (filename is appended)
     * @param options.thumbUrl   URL of a thumbnail with "__FILENAME__" as placeholder
     * @param options.track      GPS tracks: [[[lat, lon], ...], ...]
     * @param options.tileUrl    tile URL for the small map
     */
    constructor(options) {
      this.photos = options.photos;
      this.byName = new Map(this.photos.map(p => [p.f, p]));
      this.mainMap = options.map;
      this.imageUrlBase = options.imageUrl;
      this.thumbUrlTemplate = options.thumbUrl;
      this.track = options.track || [];
      this.tileUrl = options.tileUrl;
      this.tileAttribution = options.tileAttribution || '';

      const settings = loadSettings();
      this.sortKey = PhotoViewer.SORTS[settings.sort] ? settings.sort : 'time';
      this.reverse = !!settings.reverse;

      this.set = [];          // frozen set of photos
      this.order = [];        // this.set in the selected order
      this.index = 0;         // index of the current photo in this.order
      this.anchor = null;     // {lat, lon, photo (or null if map centre)}
      this.cache = new Map(); // filename -> Image of the preloaded photos
      this.pushedHistory = false;

      this.buildDialog();
      window.addEventListener('popstate', () => { if (this.isOpen()) this.close(true); });
    }

    imageUrl(photo) { return this.imageUrlBase + encodeURIComponent(photo.f); }
    thumbUrl(photo) { return this.thumbUrlTemplate.replace('__FILENAME__', encodeURIComponent(photo.f)); }
    get current() { return this.order[this.index]; }
    isOpen() { return this.dialog.open; }

    /* ---------- markers on the main map ---------- */

    addMarkers(layer) {
      for (const photo of this.photos) {
        const icon = L.icon({
          iconUrl: this.thumbUrl(photo),
          iconSize: [photo.w, photo.h],
          iconAnchor: [0.5 * photo.w, 0.5 * photo.h],
        });
        const tooltip = el('span', { text: photo.d ? `${photo.f} - ${photo.d}` : photo.f });
        L.marker([photo.lat, photo.lon], { icon: icon })
          .bindTooltip(tooltip, { direction: 'top', offset: [0, -10] })
          .on('click', () => this.open(photo.f))
          .addTo(layer);
      }
    }

    /** Opens the viewer from links with data-photo="filename", e.g. the thumbnails in the table. Ctrl/middle click
     * still opens the image in a new tab */
    bindLinks(root) {
      root.querySelectorAll('[data-photo]').forEach(link => {
        link.addEventListener('click', event => {
          if (event.ctrlKey || event.metaKey || event.shiftKey || event.button !== 0) return;
          event.preventDefault();
          this.open(link.dataset.photo);
        });
      });
    }

    /** Opens the viewer if the URL contains #photo=filename */
    openFromHash() {
      const params = new URLSearchParams(location.hash.slice(1));
      const name = params.get('photo');
      if (name && this.byName.has(name)) {
        if (PhotoViewer.SORTS[params.get('sort')]) this.sortKey = params.get('sort');
        this.open(name, { fromHash: true });
      }
    }

    /* ---------- open / close ---------- */

    open(filename, opts) {
      const start = this.byName.get(filename);
      if (!start) return;
      // Freeze the set: the photos inside the current view of the main map (plus the clicked photo, in case it was
      // clicked in the table and is outside the view)
      const bounds = this.mainMap.getBounds();
      this.set = this.photos.filter(p => p === start || bounds.contains([p.lat, p.lon]));
      // The centre for the centre based orders: the centre of the main map when the viewer is opened
      const centre = this.mainMap.getCenter();
      this.projectionLat = centre.lat;
      for (const photo of this.set) Object.assign(photo, this.project(photo.lat, photo.lon));
      this.trackProjected = null;   // projected on demand, depends on projectionLat
      this.openCentre = { lat: centre.lat, lon: centre.lng, photo: null, ...this.project(centre.lat, centre.lng) };
      this.anchor = this.openCentre;

      this.sortSelect.value = this.sortKey;
      this.reverseInput.checked = this.reverse;
      this.applySort(start);

      if (!this.isOpen()) {
        this.dialog.showModal();
        if (opts && opts.fromHash) {
          history.replaceState({ photoViewer: true }, '', this.hash());
          this.pushedHistory = false;
        } else {
          history.pushState({ photoViewer: true }, '', this.hash());
          this.pushedHistory = true;
        }
      }
      this.setupMiniMap();
      this.show();
      this.dialog.focus();
    }

    /** @param fromHistory true if the back button was used */
    close(fromHistory) {
      if (!this.isOpen()) return;
      this.dialog.close();
      for (const img of this.cache.values()) img.removeAttribute('src');
      this.cache.clear();
      if (!fromHistory) {
        if (this.pushedHistory) history.back();
        else history.replaceState(null, '', location.pathname + location.search);
      }
      this.pushedHistory = false;
    }

    hash() {
      return '#' + new URLSearchParams({ photo: this.current.f, sort: this.sortKey }).toString();
    }

    /* ---------- geometry ---------- */

    /** Local equirectangular projection in km, good enough for sorting inside a map view */
    project(lat, lon) {
      return { x: lon * KM_PER_DEG * Math.cos(this.projectionLat * Math.PI / 180), y: lat * KM_PER_DEG };
    }

    distanceToAnchor(photo) { return Math.hypot(photo.x - this.anchor.x, photo.y - this.anchor.y); }

    /** Clockwise angle from north around the anchor, 0 .. 2 pi */
    bearingFromAnchor(photo) {
      return mod(Math.atan2(photo.x - this.anchor.x, photo.y - this.anchor.y), 2 * Math.PI);
    }

    /** Position along the GPS tracks (in km from the start of the first track) and distance from the track */
    trackPosition(photo) {
      if (!this.trackProjected) {
        // flatten all tracks into one list of segments with the cumulative distance at their start
        const xs = [], ys = [], cum = [], newTrack = [];
        let total = 0;
        for (const track of this.track) {
          track.forEach(([lat, lon], i) => {
            const p = this.project(lat, lon);
            if (i > 0) total += Math.hypot(p.x - xs[xs.length - 1], p.y - ys[ys.length - 1]);
            xs.push(p.x); ys.push(p.y); cum.push(total); newTrack.push(i === 0);
          });
        }
        this.trackProjected = { xs, ys, cum, newTrack };
      }
      const { xs, ys, cum, newTrack } = this.trackProjected;
      let best = { along: Infinity, off: Infinity };
      for (let i = 0; i < xs.length; i++) {
        let along, off;
        if (i + 1 < xs.length && !newTrack[i + 1]) {
          // distance to the segment i -> i+1
          const dx = xs[i + 1] - xs[i], dy = ys[i + 1] - ys[i];
          const len2 = dx * dx + dy * dy;
          const u = len2 > 0 ? Math.max(0, Math.min(1, ((photo.x - xs[i]) * dx + (photo.y - ys[i]) * dy) / len2)) : 0;
          off = Math.hypot(photo.x - xs[i] - u * dx, photo.y - ys[i] - u * dy);
          along = cum[i] + u * Math.sqrt(len2);
        } else {
          off = Math.hypot(photo.x - xs[i], photo.y - ys[i]);
          along = cum[i];
        }
        if (off < best.off) best = { along, off };
      }
      return best;
    }

    /* ---------- sorting ---------- */

    /** Sorts this.set into this.order and makes keepPhoto the current photo */
    applySort(keepPhoto) {
      const sort = PhotoViewer.SORTS[this.sortKey];
      this.order = sort.order.call(this, this.set.slice());
      if (this.reverse) this.order.reverse();
      this.index = Math.max(0, this.order.indexOf(keepPhoto || this.current));
      this.anchorRow.hidden = !sort.usesAnchor;
      saveSettings({ sort: this.sortKey, reverse: this.reverse });
    }

    setAnchorToCurrent() {
      const photo = this.current;
      this.anchor = { lat: photo.lat, lon: photo.lon, photo: photo, x: photo.x, y: photo.y };
      this.applySort(photo);
      this.show();
    }

    setAnchorToMapCentre() {
      this.anchor = this.openCentre;
      this.applySort(this.current);
      this.show();
    }

    /* ---------- navigation ---------- */

    go(step) {
      if (!this.order.length) return;
      this.index = mod(this.index + step, this.order.length);
      this.show();
    }

    goTo(photo) {
      const i = this.order.indexOf(photo);
      if (i >= 0) { this.index = i; this.show(); }
    }

    /** Photo at offset relative to the current one (wraps around), null if it would be the current photo again */
    neighbour(offset) {
      const n = this.order.length;
      if (Math.abs(offset) >= n) return null;
      return this.order[mod(this.index + offset, n)];
    }

    /* ---------- display ---------- */

    show() {
      const photo = this.current;
      if (!photo) return;
      const prev = this.neighbour(-1), next = this.neighbour(1);

      this.mainImg.classList.add('pv-loading');
      this.mainImg.onload = () => this.mainImg.classList.remove('pv-loading');
      this.mainImg.src = this.imageUrl(photo);
      this.mainImg.alt = photo.d || photo.f;
      this.setPeek(this.prevImg, prev);
      this.setPeek(this.nextImg, next);

      this.titleEl.textContent = photo.d || photo.f;
      this.counterEl.textContent = `${this.index + 1} / ${this.order.length}`;
      this.infoEl.replaceChildren(...this.infoLines(photo).map(text => el('div', { text })));
      this.originalLink.href = this.imageUrl(photo);
      this.anchorBtn.disabled = this.anchor.photo === photo;
      this.anchorLabel.textContent = this.anchor.photo ? `Centre: ${this.anchor.photo.d || this.anchor.photo.f}` : `Centre: main map centre (${this.anchor.lat.toFixed(4)}, ${this.anchor.lon.toFixed(4)})`;

      this.renderFilmstrip();
      this.updateMiniMap();
      this.preload();
      if (this.isOpen()) history.replaceState(history.state, '', this.hash());
    }

    setPeek(img, photo) {
      img.parentElement.hidden = !photo;
      if (photo) {
        img.src = this.imageUrl(photo);
        img.alt = photo.d || photo.f;
      }
    }

    infoLines(photo) {
      const lines = [];
      if (photo.d) lines.push(photo.f);
      // UTC like the GPS times (taken_at is stored in UTC), not converted to the browser's time zone
      lines.push(photo.t ? new Date(photo.t * 1000).toLocaleString(undefined, { timeZone: 'UTC' }) + ' UTC' : 'time unknown');
      const sort = PhotoViewer.SORTS[this.sortKey];
      if (sort.usesAnchor && this.anchor.photo !== photo) {
        const bearing = Math.round(this.bearingFromAnchor(photo) * 180 / Math.PI);
        lines.push(`${formatKm(this.distanceToAnchor(photo))} from centre, ${bearing}°`);
      }
      if (this.sortKey === 'track') {
        const pos = this.trackPosition(photo);
        if (isFinite(pos.along)) lines.push(`${formatKm(pos.along)} along the track, ${formatKm(pos.off)} off track`);
      }
      return lines;
    }

    renderFilmstrip() {
      const items = [];
      const n = this.order.length;
      const range = Math.min(FILMSTRIP_RANGE, Math.floor((n - 1) / 2));
      for (let offset = -range; offset <= range; offset++) {
        const photo = this.neighbour(offset) || this.current;
        items.push(el('button', {
          type: 'button',
          class: 'pv-thumb' + (offset === 0 ? ' pv-thumb-current' : ''),
          title: photo.d || photo.f,
          onclick: () => this.goTo(photo),
        }, [el('img', { src: this.thumbUrl(photo), alt: '', loading: 'lazy' })]));
      }
      this.filmstrip.replaceChildren(...items);
    }

    /** Preloads the previous/next CACHE_RANGE photos (closest first) and drops the ones outside this range */
    preload() {
      const wanted = [];
      for (let distance = 1; distance <= CACHE_RANGE; distance++) {
        for (const offset of [distance, -distance]) {
          const photo = this.neighbour(offset);
          if (photo && !wanted.includes(photo)) wanted.push(photo);
        }
      }
      const wantedNames = new Set(wanted.map(p => p.f));
      wantedNames.add(this.current.f);
      for (const [name, img] of this.cache) {
        if (!wantedNames.has(name)) { img.removeAttribute('src'); this.cache.delete(name); }
      }
      for (const photo of wanted) {
        if (this.cache.has(photo.f)) continue;
        const img = new Image();
        img.decoding = 'async';
        img.fetchPriority = 'low';
        img.src = this.imageUrl(photo);
        img.decode().catch(() => { /* not a problem, it's only the cache */ });
        this.cache.set(photo.f, img);
      }
    }

    /* ---------- small map ---------- */

    setupMiniMap() {
      if (!this.miniMap) {
        this.miniMap = L.map(this.miniMapEl, { zoomControl: true, attributionControl: true });
        L.tileLayer(this.tileUrl, { attribution: this.tileAttribution, maxZoom: 19 }).addTo(this.miniMap);
        if (this.track.length) {
          L.polyline(this.track, { color: '#3b6fd8', weight: 2, opacity: 0.6, interactive: false }).addTo(this.miniMap);
        }
        this.orderLine = L.polyline([], { color: '#e0a020', weight: 2, dashArray: '4 6', interactive: false })
          .addTo(this.miniMap);
        this.photoMarkersLayer = L.layerGroup().addTo(this.miniMap);
        this.anchorMarker = L.circleMarker([0, 0], {
          radius: 9, color: '#c03', weight: 2, fill: false, interactive: false,
        });
      }
      // The dialog was just opened, Leaflet needs to know the size of the container
      this.miniMap.invalidateSize();
      this.photoMarkersLayer.clearLayers();
      this.miniMarkers = new Map();
      for (const photo of this.set) {
        const marker = L.circleMarker([photo.lat, photo.lon], {
          radius: 5, color: '#fff', weight: 1, fillColor: '#3b6fd8', fillOpacity: 0.9,
        });
        marker.bindTooltip(el('span', { text: photo.d || photo.f }), { direction: 'top' });
        marker.on('click', () => this.goTo(photo));
        marker.addTo(this.photoMarkersLayer);
        this.miniMarkers.set(photo, marker);
      }
      // zoom to the photos of the set, the small map would be zoomed out too much with the bounds of the main map
      const bounds = L.latLngBounds(this.set.map(p => [p.lat, p.lon]));
      this.miniMap.fitBounds(bounds.pad(0.15), { maxZoom: 15 });
    }

    updateMiniMap() {
      if (!this.miniMap) return;
      const current = this.current, prev = this.neighbour(-1), next = this.neighbour(1);
      for (const [photo, marker] of this.miniMarkers) {
        let style = { radius: 5, fillColor: '#3b6fd8' };
        if (photo === current) style = { radius: 9, fillColor: '#d0302a' };
        else if (photo === prev || photo === next) style = { radius: 7, fillColor: '#e0a020' };
        marker.setStyle(style);
        if (photo === current) marker.bringToFront();
      }
      // Show the order as a line, so it's visible what previous/next mean
      const line = this.order.map(p => [p.lat, p.lon]);
      if (this.order.length > 2) line.push(line[0]);    // the order wraps around
      this.orderLine.setLatLngs(line);
      if (PhotoViewer.SORTS[this.sortKey].usesAnchor) {
        this.anchorMarker.setLatLng([this.anchor.lat, this.anchor.lon]).addTo(this.miniMap);
      } else {
        this.anchorMarker.remove();
      }
      const latLng = L.latLng(current.lat, current.lon);
      if (!this.miniMap.getBounds().pad(-0.1).contains(latLng)) this.miniMap.panTo(latLng);
    }

    /* ---------- DOM ---------- */

    buildDialog() {
      const sortOptions = Object.entries(PhotoViewer.SORTS).map(
        ([key, sort]) => el('option', { value: key, text: sort.label }));
      this.sortSelect = el('select', {
        class: 'pv-select', 'aria-label': 'Order of the photos',
        onchange: () => { this.sortKey = this.sortSelect.value; this.applySort(this.current); this.show(); },
      }, sortOptions);
      this.reverseInput = el('input', {
        type: 'checkbox',
        onchange: () => { this.reverse = this.reverseInput.checked; this.applySort(this.current); this.show(); },
      });
      this.anchorBtn = el('button', { type: 'button', class: 'pv-btn', text: 'Set this photo as centre',
        onclick: () => this.setAnchorToCurrent() });
      this.anchorLabel = el('div', { class: 'pv-small' });
      this.anchorRow = el('div', { class: 'pv-row pv-anchor' }, [
        this.anchorBtn,
        el('button', { type: 'button', class: 'pv-btn', text: 'Use main map centre',
          onclick: () => this.setAnchorToMapCentre() }),
        this.anchorLabel,
      ]);

      this.prevImg = el('img', { alt: '' });
      this.nextImg = el('img', { alt: '' });
      this.mainImg = el('img', { alt: '' });
      this.titleEl = el('div', { class: 'pv-title' });
      this.counterEl = el('div', { class: 'pv-counter' });
      this.infoEl = el('div', { class: 'pv-info' });
      this.originalLink = el('a', { class: 'pv-btn', target: '_blank', rel: 'noopener', text: 'Original' });
      this.filmstrip = el('div', { class: 'pv-filmstrip' });
      this.miniMapEl = el('div', { class: 'pv-minimap' });

      this.stage = el('div', { class: 'pv-stage' }, [
        el('div', { class: 'pv-slot pv-peek', title: 'Previous (←)', onclick: () => this.go(-1) }, [this.prevImg]),
        el('div', { class: 'pv-slot pv-current' }, [
          this.mainImg,
          el('button', { type: 'button', class: 'pv-nav pv-nav-prev', 'aria-label': 'Previous photo',
            text: '‹', onclick: () => this.go(-1) }),
          el('button', { type: 'button', class: 'pv-nav pv-nav-next', 'aria-label': 'Next photo',
            text: '›', onclick: () => this.go(1) }),
        ]),
        el('div', { class: 'pv-slot pv-peek', title: 'Next (→)', onclick: () => this.go(1) }, [this.nextImg]),
      ]);

      this.dialog = el('dialog', { class: 'pv-dialog', 'aria-label': 'Photo viewer', tabindex: '-1' }, [
        el('div', { class: 'pv-grid' }, [
          el('div', { class: 'pv-main' }, [
            el('div', { class: 'pv-header' }, [
              this.titleEl, this.counterEl,
              el('button', { type: 'button', class: 'pv-btn pv-close', 'aria-label': 'Close', text: '✕',
                onclick: () => this.close() }),
            ]),
            this.stage,
            this.filmstrip,
          ]),
          el('div', { class: 'pv-side' }, [
            el('div', { class: 'pv-row' }, [
              el('label', { class: 'pv-label' }, ['Order: ', this.sortSelect]),
              el('label', { class: 'pv-label' }, [this.reverseInput, ' reverse']),
            ]),
            this.anchorRow,
            this.miniMapEl,
            this.infoEl,
            el('div', { class: 'pv-row' }, [this.originalLink]),
          ]),
        ]),
      ]);
      document.body.append(this.dialog);

      // Esc: close via close(), so the history entry is removed as well
      this.dialog.addEventListener('cancel', event => { event.preventDefault(); this.close(); });
      this.dialog.addEventListener('keydown', event => {
        if (event.target.tagName === 'SELECT' || event.target.tagName === 'INPUT') return;
        const keys = { ArrowLeft: -1, ArrowRight: 1, PageUp: -1, PageDown: 1 };
        if (event.key in keys) { event.preventDefault(); this.go(keys[event.key]); }
        else if (event.key === 'Home') { event.preventDefault(); this.index = 0; this.show(); }
        else if (event.key === 'End') { event.preventDefault(); this.index = this.order.length - 1; this.show(); }
      });

      // Swipe on touch screens
      let startX = null, startY = null;
      this.stage.addEventListener('pointerdown', event => {
        if (event.pointerType === 'mouse') return;
        startX = event.clientX; startY = event.clientY;
      });
      this.stage.addEventListener('pointerup', event => {
        if (startX === null) return;
        const dx = event.clientX - startX, dy = event.clientY - startY;
        startX = null;
        if (Math.abs(dx) > 50 && Math.abs(dx) > 1.5 * Math.abs(dy)) this.go(dx < 0 ? 1 : -1);
      });
      this.stage.addEventListener('pointercancel', () => { startX = null; });
    }
  }

  /** The available orders. order() gets a copy of the frozen set and returns it sorted, "this" is the viewer */
  PhotoViewer.SORTS = {
    time: {
      label: 'Time taken',
      order(photos) {
        // photos without time at the end
        return photos.sort((a, b) => timeOr(a, Infinity) - timeOr(b, Infinity) || a.f.localeCompare(b.f));
      },
    },
    track: {
      label: 'Along the GPS track',
      order(photos) {
        if (!this.track.length) return PhotoViewer.SORTS.time.order.call(this, photos);
        const along = new Map(photos.map(p => [p, this.trackPosition(p).along]));
        return photos.sort((a, b) => along.get(a) - along.get(b) || timeOr(a, 0) - timeOr(b, 0));
      },
    },
    distance: {
      label: 'Distance from centre',
      usesAnchor: true,
      order(photos) {
        return photos.sort((a, b) => this.distanceToAnchor(a) - this.distanceToAnchor(b));
      },
    },
    clockwise: {
      label: 'Around centre, clockwise',
      usesAnchor: true,
      order(photos) {
        return photos.sort((a, b) => this.bearingFromAnchor(a) - this.bearingFromAnchor(b)
          || this.distanceToAnchor(a) - this.distanceToAnchor(b));
      },
    },
    counterclockwise: {
      label: 'Around centre, counterclockwise',
      usesAnchor: true,
      order(photos) {
        const angle = p => mod(2 * Math.PI - this.bearingFromAnchor(p), 2 * Math.PI);
        return photos.sort((a, b) => angle(a) - angle(b) || this.distanceToAnchor(a) - this.distanceToAnchor(b));
      },
    },
    spiral: {
      label: 'Spiral out from centre',
      usesAnchor: true,
      order(photos) {
        // rings around the anchor, clockwise inside each ring
        const maxDist = Math.max(...photos.map(p => this.distanceToAnchor(p)), 1e-6);
        const rings = Math.max(2, Math.round(Math.sqrt(photos.length) / 1.5));
        const ring = p => Math.min(rings - 1, Math.floor(this.distanceToAnchor(p) / maxDist * rings));
        return photos.sort((a, b) => ring(a) - ring(b) || this.bearingFromAnchor(a) - this.bearingFromAnchor(b));
      },
    },
    nearest: {
      label: 'Nearest neighbour walk',
      usesAnchor: true,
      order(photos) {
        // start with the photo closest to the anchor, then always go to the closest photo not yet visited
        const result = [];
        const remaining = new Set(photos);
        let pos = this.anchor;
        while (remaining.size) {
          let best = null, bestDist = Infinity;
          for (const p of remaining) {
            const d = Math.hypot(p.x - pos.x, p.y - pos.y);
            if (d < bestDist) { best = p; bestDist = d; }
          }
          result.push(best);
          remaining.delete(best);
          pos = best;
        }
        return result;
      },
    },
    westEast: {
      label: 'West to east',
      order(photos) { return photos.sort((a, b) => a.lon - b.lon); },
    },
    southNorth: {
      label: 'South to north',
      order(photos) { return photos.sort((a, b) => a.lat - b.lat); },
    },
    name: {
      label: 'File name',
      order(photos) { return photos.sort((a, b) => a.f.localeCompare(b.f, undefined, { numeric: true })); },
    },
    description: {
      label: 'Description',
      order(photos) {
        return photos.sort((a, b) => (a.d || '').localeCompare(b.d || '') || a.f.localeCompare(b.f));
      },
    },
    shuffle: {
      label: 'Random',
      order(photos) {
        for (let i = photos.length - 1; i > 0; i--) {
          const j = Math.floor(Math.random() * (i + 1));
          [photos[i], photos[j]] = [photos[j], photos[i]];
        }
        return photos;
      },
    },
  };

  window.PhotoViewer = PhotoViewer;
})();
