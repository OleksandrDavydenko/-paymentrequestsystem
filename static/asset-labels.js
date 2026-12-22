// QR-наклейки (templates/asset_labels.html): розкладає наклейки з #lbl-src по сторінках у міліметрах за вибраним
// форматом і ставить @page під нього. Термопринтер — одна наклейка на сторінку розміром з наклейку; аркуш A4 —
// сітка (готова чи своя), можна почати не з першої наклейки. Вибір — у localStorage.
(function () {
  const KEY = 'paydesk-asset-labels';
  const THERMAL = { '30x20': [30, 20], '40x30': [40, 30], '50x30': [50, 30], '58x40': [58, 40] };
  // Термопринтери етикеток (Xprinter XP-H500E та подібні) — 203 dpi = 8 точок на мм: модуль QR — ціла кількість
  // точок, інакше квадратики виходять різної ширини й код гірше читається
  const THERMAL_DPMM = 8;
  // [колонок, рядків, ширина, висота, поле зверху, поле зліва, проміжок по горизонталі, по вертикалі]
  const SHEETS = { '3x8': [3, 8, 70, 37, 0.5, 0, 0, 0], '4x10': [4, 10, 52.5, 29.7, 0, 0, 0, 0],
                   '5x13': [5, 13, 38, 21.2, 10.7, 10, 0, 0] };
  const A4 = [210, 297];
  const $ = id => document.getElementById(id);
  const src = [...document.querySelectorAll('#lbl-src .lbl')];
  const out = $('lbl-sheets'), rule = $('lbl-page-rule');
  const defaults = { mode: 'thermal', tp: '40x30', tw: 40, th: 30, sp: '3x8', cols: 3, rows: 8, sw: 70, sh: 37,
                     top: 0.5, left: 0, gx: 0, gy: 0, start: 1 };
  let st;
  try { st = Object.assign({}, defaults, JSON.parse(localStorage.getItem(KEY) || '{}')); } catch (e) { st = { ...defaults }; }
  st.start = 1;  // початок аркуша — щоразу заново

  const fields = { tp: 'lbl-t-preset', tw: 'lbl-t-w', th: 'lbl-t-h', sp: 'lbl-s-preset', cols: 'lbl-s-cols',
                   rows: 'lbl-s-rows', sw: 'lbl-s-w', sh: 'lbl-s-h', top: 'lbl-s-top', left: 'lbl-s-left',
                   gx: 'lbl-s-gx', gy: 'lbl-s-gy', start: 'lbl-s-start' };
  const num = (v, d) => { const n = parseFloat(String(v).replace(',', '.')); return isFinite(n) && n >= 0 ? n : d; };

  function fill() {
    document.querySelectorAll('input[name=mode]').forEach(r => { r.checked = r.value === st.mode; });
    Object.entries(fields).forEach(([k, id]) => { if ($(id)) $(id).value = st[k]; });
  }
  function read() {
    st.mode = (document.querySelector('input[name=mode]:checked') || {}).value || 'thermal';
    st.tp = $('lbl-t-preset').value; st.sp = $('lbl-s-preset').value;
    if (THERMAL[st.tp]) [st.tw, st.th] = THERMAL[st.tp];
    else { st.tw = num($('lbl-t-w').value, 40); st.th = num($('lbl-t-h').value, 30); }
    if (SHEETS[st.sp]) [st.cols, st.rows, st.sw, st.sh, st.top, st.left, st.gx, st.gy] = SHEETS[st.sp];
    else {
      st.cols = Math.max(1, Math.round(num($('lbl-s-cols').value, 3))); st.rows = Math.max(1, Math.round(num($('lbl-s-rows').value, 8)));
      st.sw = num($('lbl-s-w').value, 70); st.sh = num($('lbl-s-h').value, 37);
      st.top = num($('lbl-s-top').value, 0); st.left = num($('lbl-s-left').value, 0);
      st.gx = num($('lbl-s-gx').value, 0); st.gy = num($('lbl-s-gy').value, 0);
    }
    st.start = Math.max(1, Math.round(num($('lbl-s-start').value, 1)));
    // готовий розмір — і в поля «інший…», щоб від нього було зручно відштовхнутися
    if (THERMAL[st.tp]) { $('lbl-t-w').value = st.tw; $('lbl-t-h').value = st.th; }
    if (SHEETS[st.sp]) ['cols', 'rows', 'sw', 'sh', 'top', 'left', 'gx', 'gy'].forEach(k => { $(fields[k]).value = st[k]; });
    try { const { start, ...keep } = st; localStorage.setItem(KEY, JSON.stringify(keep)); } catch (e) {}
  }

  // Одна наклейка w × h мм. Варіанти: QR зліва й номер одним рядком, QR зліва й номер у два рядки («МА-» / цифри),
  // QR зверху й номер під ним. Беремо той, де QR найбільший за читабельного шрифту (не менше fmin); за рівного —
  // номер одним рядком.
  function label(node, w, h, dpmm) {
    const el = node.cloneNode(true);
    const pad = Math.max(1, Math.min(w, h) * 0.06);
    const parts = [...el.querySelectorAll('.lbl-inv span')].map(x => x.textContent.trim());
    const one = parts.join('').length, two = Math.max(...parts.map(p => p.length), 1);
    const fmin = Math.min(6, Math.max(2.5, Math.min(w, h) * 0.11));
    const k = 0.62;  // ширина знака жирного шрифту, частка кегля
    const opts = [];
    let qr = Math.min(h - 2 * pad, w - 3 * pad - one * k * fmin);
    opts.push({ kind: 'row', qr, font: Math.min((w - qr - 3 * pad) / (one * k), h * 0.3), rank: 0 });
    qr = Math.min(h - 2 * pad, w - 3 * pad - two * k * fmin);
    opts.push({ kind: 'row two', qr, font: Math.min((w - qr - 3 * pad) / (two * k), (h - 2 * pad) / 2.6), rank: 2 });
    const fc = Math.min((w - 2 * pad) / (one * k), Math.max(fmin, h * 0.14));
    opts.push({ kind: 'col', qr: Math.min(w - 2 * pad, h - 3 * pad - 1.15 * fc), font: fc, rank: 1 });
    const best = opts.filter(o => o.qr > 0 && o.font > 0)
      .sort((a, b) => (Math.round(b.qr * 2) - Math.round(a.qr * 2)) || (a.rank - b.rank))[0] || opts[0];
    const svg = el.querySelector('.lbl-qr svg');
    const n = svg && svg.viewBox && svg.viewBox.baseVal ? svg.viewBox.baseVal.width : 0;  // модулів разом із полем
    if (dpmm && n) {
      const dots = Math.floor(best.qr * dpmm / n);
      if (dots >= 2) {
        best.qr = dots * n / dpmm;
        if (best.kind === 'row') best.font = Math.min((w - best.qr - 3 * pad) / (one * k), h * 0.3);
        if (best.kind === 'row two') best.font = Math.min((w - best.qr - 3 * pad) / (two * k), (h - 2 * pad) / 2.6);
      }
    }
    el.className = 'lbl ' + best.kind.split(' ').map(x => 'lbl-' + x).join(' ');
    Object.assign(el.style, { width: w + 'mm', height: h + 'mm', padding: pad + 'mm', gap: pad + 'mm' });
    Object.assign(el.querySelector('.lbl-qr').style, { width: Math.max(5, best.qr) + 'mm', height: Math.max(5, best.qr) + 'mm' });
    el.querySelector('.lbl-inv').style.fontSize = Math.max(1.5, best.font) + 'mm';
    return el;
  }

  function render() {
    read();
    document.querySelectorAll('.lbl-group').forEach(g => { g.hidden = g.dataset.mode !== st.mode; });
    document.querySelectorAll('.lbl-custom').forEach(c => { c.hidden = $(c.dataset.for).value !== 'custom'; });
    out.textContent = '';
    if (st.mode === 'thermal') {
      rule.textContent = `@page { size: ${st.tw}mm ${st.th}mm; margin: 0; }`;
      src.forEach(n => {
        const page = document.createElement('div');
        page.className = 'lbl-page lbl-page-thermal';
        // на частку міліметра нижча за папір — щоб округлення не дало порожньої етикетки після кожної
        const ph = Math.max(5, st.th - 0.3);
        Object.assign(page.style, { width: st.tw + 'mm', height: ph + 'mm' });
        page.appendChild(label(n, st.tw, ph, THERMAL_DPMM));
        out.appendChild(page);
      });
    } else {
      rule.textContent = '@page { size: A4; margin: 0; }';
      const per = st.cols * st.rows;
      const slots = [...Array(Math.min(st.start - 1, per - 1)).fill(null), ...src];
      for (let p = 0; p * per < slots.length; p++) {
        const page = document.createElement('div');
        page.className = 'lbl-page lbl-page-sheet';
        Object.assign(page.style, { width: A4[0] + 'mm', height: A4[1] + 'mm' });
        slots.slice(p * per, (p + 1) * per).forEach((n, i) => {
          if (!n) return;
          const el = label(n, st.sw, st.sh);
          Object.assign(el.style, { position: 'absolute',
            left: (st.left + (i % st.cols) * (st.sw + st.gx)) + 'mm',
            top: (st.top + Math.floor(i / st.cols) * (st.sh + st.gy)) + 'mm' });
          page.appendChild(el);
        });
        out.appendChild(page);
      }
    }
  }

  fill();
  $('lbl-settings').addEventListener('input', render);
  $('lbl-settings').addEventListener('change', render);
  $('lbl-print').addEventListener('click', () => { render(); window.print(); });
  render();
})();
