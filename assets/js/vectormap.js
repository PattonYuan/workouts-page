/*!
 * vectormap.js — 无外部依赖的标准矢量地图引擎（SVG + Web Mercator）
 *
 * 不加载任何第三方瓦片或境外地图服务，只用本地托管的合规标准行政区 GeoJSON
 * （real_provincegeo.js / real_citygeo.js）作为底板，叠加轨迹、热力与标注。
 * 坐标系 GCJ-02，与轨迹数据一致。
 */
(function (global) {
  'use strict';
  const NS = 'http://www.w3.org/2000/svg';
  const RAD = Math.PI / 180;
  const CHINA_BOX = [73.5, -55.5, 62.0, 40.5]; // 全国默认视图 [x, y, w, h]

  function mercY(lat) {
    const c = Math.max(-85, Math.min(85, lat));
    return Math.log(Math.tan(Math.PI / 4 + c * RAD / 2)) / RAD;
  }
  function project(lat, lng) { return [lng, -mercY(lat)]; }
  function unproject(x, y) {
    return [(2 * Math.atan(Math.exp(-y * RAD)) - Math.PI / 2) / RAD, x];
  }
  function el(tag, attrs) {
    const n = document.createElementNS(NS, tag);
    if (attrs) for (const k in attrs) n.setAttribute(k, attrs[k]);
    return n;
  }
  function ptsOf(bounds) {
    return (bounds || []).map((p) => project(p[0], p[1]));
  }
  function boxOf(points) {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    points.forEach(([x, y]) => {
      if (x < x0) x0 = x; if (y < y0) y0 = y;
      if (x > x1) x1 = x; if (y > y1) y1 = y;
    });
    return [x0, y0, x1 - x0, y1 - y0];
  }

  // 生成 Polygon / MultiPolygon 的 SVG path
  function pathOfGeometry(geom) {
    const polys = geom.type === 'Polygon' ? [geom.coordinates] : (geom.coordinates || []);
    let d = '';
    polys.forEach((poly) => {
      poly.forEach((ring) => {
        if (!ring || ring.length < 3) return;
        ring.forEach(([lng, lat], i) => {
          const [x, y] = project(lat, lng);
          d += (i ? 'L' : 'M') + x.toFixed(4) + ' ' + y.toFixed(4);
        });
        d += 'Z';
      });
    });
    return d;
  }

  function pathOfLatLngs(latlngs) {
    let d = '';
    latlngs.forEach(([lat, lng], i) => {
      const [x, y] = project(lat, lng);
      d += (i ? 'L' : 'M') + x.toFixed(4) + ' ' + y.toFixed(4);
    });
    return d;
  }

  class GeoView {
    constructor(container, opts) {
      opts = opts || {};
      this.el = container;
      this.box = (opts.initialBox || CHINA_BOX).slice();
      this.layers = {};
      this.onDrag = null;
      this._anim = null;
      this._dark = false;

      container.innerHTML = '';
      container.classList.add('geoview');
      this.svg = el('svg', {
        class: 'gv-svg',
        viewBox: this.box.join(' '),
        preserveAspectRatio: 'xMidYMid meet',
      });
      container.appendChild(this.svg);

      ['base', 'heat', 'tracks', 'markers', 'labels'].forEach((name) => {
        const g = el('g', { class: 'gv-layer gv-' + name });
        this.svg.appendChild(g);
        this.layers[name] = g;
      });

      // 浮层 popup
      this.popup = document.createElement('div');
      this.popup.className = 'gv-popup';
      this.popup.style.display = 'none';
      container.appendChild(this.popup);

      // 缩放控件
      const ctrl = document.createElement('div');
      ctrl.className = 'gv-controls';
      ctrl.innerHTML = '<button type="button" class="gv-zoom-in" title="+">+</button>' +
        '<button type="button" class="gv-zoom-out" title="−">−</button>' +
        '<button type="button" class="gv-reset" title="⟲">⟲</button>';
      container.appendChild(ctrl);
      ctrl.querySelector('.gv-zoom-in').addEventListener('click', () => this.zoomBy(0.65));
      ctrl.querySelector('.gv-zoom-out').addEventListener('click', () => this.zoomBy(1.55));
      ctrl.querySelector('.gv-reset').addEventListener('click', () => {
        this.stopAnim();
        this.flyToBox(CHINA_BOX, 450);
      });

      this._bindInteraction();
      this.setTheme(document.body.classList.contains('dark'));
      this._apply();
    }

    _apply() {
      this.svg.setAttribute('viewBox', this.box.join(' '));
      this._repositionPopup();
    }

    // 屏幕上 1px 对应的 SVG 单位（用于恒定像素半径/字号）
    _px() {
      const w = this.el.clientWidth || 800;
      const h = this.el.clientHeight || 500;
      const scale = Math.min(w / this.box[2], h / this.box[3]);
      return scale > 0 ? 1 / scale : 0.05;
    }

    _toScreen(x, y) {
      const pt = this.svg.createSVGPoint();
      pt.x = x; pt.y = y;
      const scr = pt.matrixTransform(this.svg.getScreenCTM());
      const rect = this.el.getBoundingClientRect();
      return [scr.x - rect.left, scr.y - rect.top];
    }

    _repositionPopup() {
      if (this.popup.style.display === 'none' || !this._popupPt) return;
      const [sx, sy] = this._toScreen(this._popupPt[0], this._popupPt[1]);
      const w = this.el.clientWidth, h = this.el.clientHeight;
      this.popup.style.left = Math.max(8, Math.min(w - 230, sx + 10)) + 'px';
      this.popup.style.top = Math.max(8, Math.min(h - 80, sy - 12)) + 'px';
    }

    showPopup(html, lat, lng) {
      this.popup.innerHTML = html;
      this.popup.style.display = 'block';
      this._popupPt = project(lat, lng);
      this._repositionPopup();
    }

    hidePopup() {
      this.popup.style.display = 'none';
      this._popupPt = null;
    }

    clear(name) {
      const g = this.layers[name];
      if (g) g.innerHTML = '';
      if (name === 'markers' || name === 'tracks') this.hidePopup();
    }

    addPath(layer, d, opts) {
      opts = opts || {};
      const p = el('path', {
        d,
        fill: opts.fill || 'none',
        stroke: opts.stroke || 'none',
        'stroke-width': opts.width != null ? opts.width : 1,
        'stroke-opacity': opts.opacity != null ? opts.opacity : 1,
        'fill-opacity': opts.fillOpacity != null ? opts.fillOpacity : 1,
        'stroke-linecap': 'round',
        'stroke-linejoin': 'round',
        // 轨迹 stroke-width 以屏幕像素计：否则聚焦单个城市时 viewBox 变小，
        // 2~3.5 个「度」的线宽会放大成上千像素，把整张地图糊成色块。
        'vector-effect': 'non-scaling-stroke',
        class: opts.cls || '',
      });
      if (opts.data) p.dataset.gv = opts.data;
      if (opts.onClick) p.addEventListener('click', (e) => { e.stopPropagation(); opts.onClick(p, e); });
      if (opts.onOver) p.addEventListener('mouseover', () => opts.onOver(p));
      if (opts.onOut) p.addEventListener('mouseout', () => opts.onOut(p));
      (this.layers[layer] || this.layers.tracks).appendChild(p);
      return p;
    }

    addGeoJSON(layer, fc, styleFn, onEachFn) {
      const group = this.layers[layer] || this.layers.heat;
      (fc.features || []).forEach((f) => {
        const st = styleFn ? styleFn(f) : {};
        const p = el('path', {
          d: pathOfGeometry(f.geometry),
          fill: st.fill || 'none',
          stroke: st.stroke || 'none',
          'stroke-width': st.width != null ? st.width : 1,
          'stroke-opacity': st.opacity != null ? st.opacity : 1,
          'fill-opacity': st.fillOpacity != null ? st.fillOpacity : 1,
          class: st.cls || '',
          'vector-effect': 'non-scaling-stroke',
        });
        if (onEachFn) onEachFn(f, p);
        group.appendChild(p);
      });
    }

    addCircle(layer, lat, lng, radiusPx, opts) {
      opts = opts || {};
      const [x, y] = project(lat, lng);
      const c = el('circle', {
        cx: x.toFixed(4), cy: y.toFixed(4),
        r: (radiusPx * this._px()).toFixed(4),
        fill: opts.fill || '#2f80ed',
        'fill-opacity': opts.fillOpacity != null ? opts.fillOpacity : 0.5,
        stroke: opts.stroke || opts.fill || '#2f80ed',
        'stroke-width': opts.width != null ? opts.width : 1.2,
        'stroke-opacity': opts.opacity != null ? opts.opacity : 0.85,
        class: opts.cls || '',
      });
      if (opts.onClick) c.addEventListener('click', (e) => { e.stopPropagation(); opts.onClick(c, e); });
      (this.layers[layer] || this.layers.markers).appendChild(c);
      return c;
    }

    addLabel(layer, lat, lng, text, opts) {
      opts = opts || {};
      const [x, y] = project(lat, lng);
      const fs = (opts.size || 11) * this._px();
      const t = el('text', {
        x: x.toFixed(4), y: y.toFixed(4),
        'font-size': fs.toFixed(4),
        'stroke-width': (fs * 0.22).toFixed(4),
        'text-anchor': 'middle',
        'dominant-baseline': 'middle',
        class: 'gv-label ' + (opts.cls || ''),
      });
      t.textContent = text;
      (this.layers[layer] || this.layers.labels).appendChild(t);
      return t;
    }

    getBounds() {
      const [x, y, w, h] = this.box;
      return [[...unproject(x, y)], [...unproject(x + w, y + h)]];
    }

    fitBox(box, pad, minSpan) {
      const p = pad || 0.12;
      // minSpan 控制最小视野：全图用 0.6/0.4 防单点过放，巡游聚焦城市传更小值
      const w = Math.max(box[2] * (1 + p), minSpan != null ? minSpan : 0.6);
      const h = Math.max(box[3] * (1 + p), minSpan != null ? minSpan : 0.4);
      const cx = box[0] + box[2] / 2, cy = box[1] + box[3] / 2;
      // 保持容器宽高比，避免路径被拉伸
      const ratio = (this.el.clientWidth || 800) / (this.el.clientHeight || 500);
      let bw = w, bh = h;
      if (bw / bh > ratio) bh = bw / ratio; else bw = bh * ratio;
      return [cx - bw / 2, cy - bh / 2, bw, bh];
    }

    // 等比限制最大视野，避免把宽高比压成正方形导致地图变形
    _capSpan(target, maxSpan) {
      if (!maxSpan || target[2] <= maxSpan) return target;
      const k = maxSpan / target[2];
      return [
        target[0] + target[2] * (1 - k) / 2,
        target[1] + target[3] * (1 - k) / 2,
        target[2] * k,
        target[3] * k,
      ];
    }

    fitBounds(latlngs, opts) {
      opts = opts || {};
      const pts = ptsOf(latlngs);
      if (!pts.length) return;
      const target = this._capSpan(
        this.fitBox(boxOf(pts), opts.padding != null ? opts.padding : 0.12, opts.minSpan),
        opts.maxSpan
      );
      if (opts.animate) this.flyToBox(target, opts.duration || 700);
      else { this.stopAnim(); this.box = target; this._apply(); }
    }

    zoomBy(factor, cx, cy) {
      this.stopAnim();
      const [x, y, w, h] = this.box;
      const fx = cx != null ? cx : x + w / 2;
      const fy = cy != null ? cy : y + h / 2;
      let nw = Math.max(0.25, Math.min(80, w * factor));
      let nh = nw * (h / w);
      this.box = [fx - (fx - x) * (nw / w), fy - (fy - y) * (nh / h), nw, nh];
      this._apply();
    }

    stopAnim() {
      if (this._anim) { cancelAnimationFrame(this._anim); this._anim = null; }
    }

    flyToBox(target, duration) {
      this.stopAnim();
      const from = this.box.slice();
      const t0 = performance.now();
      const dur = duration || 900;
      const step = (now) => {
        const p = Math.min(1, (now - t0) / dur);
        const e = 1 - Math.pow(1 - p, 3); // easeOutCubic
        this.box = from.map((v, i) => v + (target[i] - v) * e);
        this._apply();
        if (p < 1) this._anim = requestAnimationFrame(step);
        else this._anim = null;
      };
      this._anim = requestAnimationFrame(step);
    }

    flyTo(latlngs, opts) {
      opts = opts || {};
      const pts = ptsOf(latlngs);
      if (!pts.length) return;
      const target = this._capSpan(
        this.fitBox(boxOf(pts), opts.padding != null ? opts.padding : 0.35, opts.minSpan),
        opts.maxSpan
      );
      this.flyToBox(target, opts.duration || 1000);
    }

    setTheme(dark) {
      this._dark = dark;
      this.el.classList.toggle('dark', dark);
    }

    _bindInteraction() {
      let dragging = false, sx = 0, sy = 0, sbox = null, moved = false;
      const svg = this.svg;
      svg.addEventListener('pointerdown', (e) => {
        if (e.button !== 0) return;
        dragging = true; moved = false;
        sx = e.clientX; sy = e.clientY; sbox = this.box.slice();
        this.stopAnim();
        svg.setPointerCapture(e.pointerId);
        this.el.classList.add('dragging');
      });
      svg.addEventListener('pointermove', (e) => {
        if (!dragging) return;
        const dx = e.clientX - sx, dy = e.clientY - sy;
        if (Math.abs(dx) + Math.abs(dy) > 3) {
          moved = true;
          if (this.onDrag) this.onDrag();
        }
        const w = this.el.clientWidth || 800, h = this.el.clientHeight || 500;
        const scale = Math.min(w / sbox[2], h / sbox[3]);
        this.box = [sbox[0] - dx / scale, sbox[1] - dy / scale, sbox[2], sbox[3]];
        this._apply();
      });
      const end = (e) => {
        if (!dragging) return;
        dragging = false;
        this.el.classList.remove('dragging');
        try { svg.releasePointerCapture(e.pointerId); } catch (_) {}
      };
      svg.addEventListener('pointerup', end);
      svg.addEventListener('pointercancel', end);
      svg.addEventListener('click', () => { if (!moved) this.hidePopup(); });
      svg.addEventListener('wheel', (e) => {
        e.preventDefault();
        if (this.onDrag) this.onDrag();
        const pt = this.svg.createSVGPoint();
        pt.x = e.clientX; pt.y = e.clientY;
        const loc = pt.matrixTransform(this.svg.getScreenCTM().inverse());
        this.zoomBy(e.deltaY > 0 ? 1.18 : 0.85, loc.x, loc.y);
      }, { passive: false });
      svg.addEventListener('dblclick', (e) => {
        e.preventDefault();
        const pt = this.svg.createSVGPoint();
        pt.x = e.clientX; pt.y = e.clientY;
        const loc = pt.matrixTransform(this.svg.getScreenCTM().inverse());
        this.zoomBy(0.6, loc.x, loc.y);
      });
    }
  }

  global.GeoView = GeoView;
  global.GeoProjection = { project, unproject, pathOfGeometry, pathOfLatLngs, boxOf, CHINA_BOX };
})(window);
