// Self-contained GIF89a encoder for Axon replays. window.AxonGif.encode(frames, {width, delayMs, lastDelayMs, maxFrames, dither}) -> Promise<Blob>
// frames: [{dataUrl, caption}]. Global 256 colour palette built by median cut over all frames, LZW compressed.
(function (root) {
  'use strict';

  function loadImage(src) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      img.onload = () => resolve(img);
      img.onerror = () => reject(new Error('frame failed to load'));
      img.src = src;
    });
  }

  function fitText(ctx, text, maxW) {
    if (ctx.measureText(text).width <= maxW) return text;
    let lo = 0, hi = text.length;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (ctx.measureText(text.slice(0, mid) + '…').width <= maxW) lo = mid; else hi = mid - 1;
    }
    return text.slice(0, lo).trimEnd() + '…';
  }

  function drawFrame(ctx, img, caption, W, H) {
    ctx.fillStyle = '#161616';
    ctx.fillRect(0, 0, W, H);
    const iw = img.naturalWidth || img.width, ih = img.naturalHeight || img.height;
    const s = Math.min(W / iw, H / ih);
    const dw = Math.round(iw * s), dh = Math.round(ih * s);
    ctx.drawImage(img, Math.round((W - dw) / 2), Math.round((H - dh) / 2), dw, dh);
    if (caption) {
      const bar = Math.max(24, Math.round(W / 22));
      ctx.fillStyle = 'rgba(14,14,14,0.88)';
      ctx.fillRect(0, H - bar, W, bar);
      const fs = Math.max(11, Math.round(bar * 0.5));
      ctx.font = fs + 'px system-ui, -apple-system, "Segoe UI", sans-serif';
      ctx.textBaseline = 'middle';
      ctx.fillStyle = '#EDEDED';
      ctx.fillText(fitText(ctx, String(caption), W - 20), 10, H - bar / 2);
    }
  }

  // ---- median cut over a 15-bit (5 bits per channel) histogram ----
  function buildPalette(hist) {
    const entries = [];
    for (let k = 0; k < 32768; k++) if (hist[k]) entries.push(k);
    if (!entries.length) return new Uint8Array(768);
    const chan = (k, c) => (c === 0 ? k >> 10 : c === 1 ? (k >> 5) & 31 : k & 31);
    let boxes = [entries];
    while (boxes.length < 256) {
      let bi = -1, bScore = 0;
      for (let i = 0; i < boxes.length; i++) {
        const b = boxes[i];
        if (b.length < 2) continue;
        let pop = 0; for (const k of b) pop += hist[k];
        if (pop > bScore) { bScore = pop; bi = i; }
      }
      if (bi < 0) break;
      const b = boxes[bi];
      const mn = [31, 31, 31], mx = [0, 0, 0];
      for (const k of b) for (let c = 0; c < 3; c++) { const v = chan(k, c); if (v < mn[c]) mn[c] = v; if (v > mx[c]) mx[c] = v; }
      let axis = 0, best = -1;
      for (let c = 0; c < 3; c++) if (mx[c] - mn[c] > best) { best = mx[c] - mn[c]; axis = c; }
      b.sort((a, d) => chan(a, axis) - chan(d, axis));
      let total = 0; for (const k of b) total += hist[k];
      let acc = 0, cut = 1;
      for (let i = 0; i < b.length - 1; i++) { acc += hist[b[i]]; cut = i + 1; if (acc * 2 >= total) break; }
      boxes.splice(bi, 1, b.slice(0, cut), b.slice(cut));
    }
    const pal = new Uint8Array(768);
    boxes.forEach((b, i) => {
      let r = 0, g = 0, bl = 0, n = 0;
      for (const k of b) { const w = hist[k]; r += (k >> 10) * w; g += ((k >> 5) & 31) * w; bl += (k & 31) * w; n += w; }
      pal[i * 3] = Math.round((r / n) * 255 / 31);
      pal[i * 3 + 1] = Math.round((g / n) * 255 / 31);
      pal[i * 3 + 2] = Math.round((bl / n) * 255 / 31);
    });
    return pal;
  }

  function makeMapper(pal) {
    const cache = new Int16Array(32768).fill(-1);
    return function (r, g, b) {
      const key = ((r >> 3) << 10) | ((g >> 3) << 5) | (b >> 3);
      let v = cache[key];
      if (v >= 0) return v;
      const rr = (r & 0xF8) | 4, gg = (g & 0xF8) | 4, bb = (b & 0xF8) | 4;
      let bd = 1e9; v = 0;
      for (let i = 0; i < 256; i++) {
        const dr = pal[i * 3] - rr, dg = pal[i * 3 + 1] - gg, db = pal[i * 3 + 2] - bb;
        const d = dr * dr * 2 + dg * dg * 4 + db * db * 3;
        if (d < bd) { bd = d; v = i; }
      }
      cache[key] = v;
      return v;
    };
  }

  function indexFrame(data, W, H, pal, map, dither) {
    const out = new Uint8Array(W * H);
    if (!dither) {
      for (let i = 0, p = 0; i < out.length; i++, p += 4) out[i] = map(data[p], data[p + 1], data[p + 2]);
      return out;
    }
    // Floyd-Steinberg
    let cur = new Float32Array((W + 2) * 3), nxt = new Float32Array((W + 2) * 3);
    for (let y = 0; y < H; y++) {
      nxt.fill(0);
      for (let x = 0; x < W; x++) {
        const p = (y * W + x) * 4, e = (x + 1) * 3;
        const r = Math.max(0, Math.min(255, data[p] + cur[e])), g = Math.max(0, Math.min(255, data[p + 1] + cur[e + 1])), b = Math.max(0, Math.min(255, data[p + 2] + cur[e + 2]));
        const idx = map(r | 0, g | 0, b | 0);
        out[y * W + x] = idx;
        const er = r - pal[idx * 3], eg = g - pal[idx * 3 + 1], eb = b - pal[idx * 3 + 2];
        const spread = [[1, 0, 7 / 16], [-1, 1, 3 / 16], [0, 1, 5 / 16], [1, 1, 1 / 16]];
        for (const [dx, dy, w] of spread) {
          const t = dy ? nxt : cur, o = (x + 1 + dx) * 3;
          t[o] += er * w; t[o + 1] += eg * w; t[o + 2] += eb * w;
        }
      }
      const tmp = cur; cur = nxt; nxt = tmp;
    }
    return out;
  }

  // ---- LZW ----
  function lzw(indices, out) {
    const MIN = 8, CLEAR = 256, EOI = 257, HSIZE = 16411;
    const hk = new Int32Array(HSIZE), hv = new Int32Array(HSIZE);
    let bytes = [], cur = 0, nbits = 0;
    const block = [];
    function flushBlock(force) {
      while (block.length >= 255 || (force && block.length)) {
        const n = Math.min(255, block.length);
        out.push(n);
        for (let i = 0; i < n; i++) out.push(block[i]);
        block.splice(0, n);
      }
    }
    function emit(code, size) {
      cur |= code << nbits; nbits += size;
      while (nbits >= 8) { block.push(cur & 255); cur >>>= 8; nbits -= 8; }
      if (block.length >= 255) flushBlock(false);
    }
    out.push(MIN);
    let size = MIN + 1, next = EOI + 1;
    hk.fill(-1);
    emit(CLEAR, size);
    let prefix = indices[0];
    for (let i = 1; i < indices.length; i++) {
      const k = indices[i], key = (prefix << 8) | k;
      let h = (key * 2654435761 >>> 0) % HSIZE;
      let found = -1;
      while (hk[h] !== -1) { if (hk[h] === key) { found = hv[h]; break; } h = (h + 1) % HSIZE; }
      if (found >= 0) { prefix = found; continue; }
      emit(prefix, size);
      if (next === 4096) {
        emit(CLEAR, size);
        next = EOI + 1; size = MIN + 1; hk.fill(-1);
      } else {
        if (next >= (1 << size)) size++;
        hk[h] = key; hv[h] = next++;
      }
      prefix = k;
    }
    emit(prefix, size);
    emit(EOI, size);
    if (nbits > 0) { block.push(cur & 255); cur = 0; nbits = 0; }
    flushBlock(true);
    out.push(0);
  }

  async function encode(frames, opts) {
    opts = opts || {};
    const maxFrames = opts.maxFrames || 40;
    let list = (frames || []).filter((f) => f && f.dataUrl);
    if (list.length > maxFrames) {
      // keep first and last, evenly sample the middle
      const pick = [];
      for (let i = 0; i < maxFrames; i++) pick.push(list[Math.round((i * (list.length - 1)) / (maxFrames - 1))]);
      list = pick;
    }
    if (!list.length) throw new Error('no frames');
    const delay = Math.max(20, opts.delayMs || 1200);
    const lastDelay = Math.max(20, opts.lastDelayMs || 2500);
    const first = await loadImage(list[0].dataUrl);
    const fw = first.naturalWidth || first.width, fh = first.naturalHeight || first.height;
    const W = Math.max(16, Math.min(opts.width || 640, 640, fw));
    const H = Math.max(16, Math.round((W * fh) / fw));
    const canvas = document.createElement('canvas');
    canvas.width = W; canvas.height = H;
    const ctx = canvas.getContext('2d', { willReadFrequently: true });
    const raws = [];
    const hist = new Uint32Array(32768);
    for (let i = 0; i < list.length; i++) {
      const img = i === 0 ? first : await loadImage(list[i].dataUrl);
      drawFrame(ctx, img, list[i].caption, W, H);
      const d = ctx.getImageData(0, 0, W, H).data;
      raws.push(new Uint8ClampedArray(d));
      const step = 2; // sample every other pixel for the histogram
      for (let p = 0; p < d.length; p += 4 * step) hist[((d[p] >> 3) << 10) | ((d[p + 1] >> 3) << 5) | (d[p + 2] >> 3)]++;
      if (typeof opts.onProgress === 'function') opts.onProgress(i + 1, list.length);
      await new Promise((r) => setTimeout(r, 0));
    }
    const pal = buildPalette(hist);
    const map = makeMapper(pal);
    const out = [];
    const w16 = (n) => out.push(n & 255, (n >> 8) & 255);
    out.push(0x47, 0x49, 0x46, 0x38, 0x39, 0x61);
    w16(W); w16(H);
    out.push(0xF7, 0, 0); // global table, 256 colours
    for (let i = 0; i < 768; i++) out.push(pal[i]);
    out.push(0x21, 0xFF, 0x0B, ...'NETSCAPE2.0'.split('').map((c) => c.charCodeAt(0)), 3, 1, 0, 0, 0); // loop forever
    for (let i = 0; i < raws.length; i++) {
      const cs = Math.round((i === raws.length - 1 ? lastDelay : delay) / 10);
      out.push(0x21, 0xF9, 4, 0x04, cs & 255, (cs >> 8) & 255, 0, 0); // disposal 1
      out.push(0x2C); w16(0); w16(0); w16(W); w16(H); out.push(0);
      lzw(indexFrame(raws[i], W, H, pal, map, !!opts.dither), out);
      await new Promise((r) => setTimeout(r, 0));
    }
    out.push(0x3B);
    return new Blob([new Uint8Array(out)], { type: 'image/gif' });
  }

  root.AxonGif = { encode };
})(typeof window !== 'undefined' ? window : globalThis);
