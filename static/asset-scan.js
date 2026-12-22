// Сканер QR на сторінці «Активи» (templates/assets.html, кнопка — лише на сенсорних екранах): тильна камера,
// розпізнавання — вбудоване в браузер (BarcodeDetector, Chrome на Android), а де його немає (Safari на iPhone) —
// static/vendor/jsQR.js (підвантажується лише тоді). Прочитаний текст іде на /assets/scan?c=…, а сервер
// (asset_qr.resolve) відкриває картку чи пошук. Камера потребує HTTPS і дозволу людини.
(function () {
  const box = document.getElementById('as-scan'), open = document.getElementById('as-scan-open');
  if (!box || !open) return;
  const video = document.getElementById('as-scan-video'), msg = document.getElementById('as-scan-msg');
  const canvas = document.createElement('canvas'), ctx = canvas.getContext('2d', { willReadFrequently: true });
  let stream = null, timer = null, detector = null, busy = false;

  function say(text) { msg.textContent = text; }
  function stop() {
    clearTimeout(timer); timer = null;
    if (stream) stream.getTracks().forEach(t => t.stop());
    stream = null; video.srcObject = null;
  }
  function close() { stop(); box.hidden = true; document.body.style.overflow = ''; }
  function found(text) {
    stop();
    if (navigator.vibrate) navigator.vibrate(80);
    say('Знайдено: ' + text);
    location.href = box.dataset.url + '?c=' + encodeURIComponent(text);
  }
  function loadJsQR() {
    if (window.jsQR) return Promise.resolve();
    return new Promise((ok, fail) => {
      const s = document.createElement('script');
      s.src = box.dataset.jsqr; s.onload = ok; s.onerror = () => fail(new Error('jsQR'));
      document.head.appendChild(s);
    });
  }
  async function tick() {
    if (!stream || busy) return;
    busy = true;
    try {
      if (video.readyState >= 2) {
        if (detector) {
          const codes = await detector.detect(video);
          if (codes.length && codes[0].rawValue) { found(codes[0].rawValue); return; }
        } else if (window.jsQR) {
          const w = video.videoWidth, h = video.videoHeight, k = Math.min(1, 800 / Math.max(w, h));
          canvas.width = Math.round(w * k); canvas.height = Math.round(h * k);
          ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
          const img = ctx.getImageData(0, 0, canvas.width, canvas.height);
          const code = window.jsQR(img.data, img.width, img.height, { inversionAttempts: 'dontInvert' });
          if (code && code.data) { found(code.data); return; }
        }
      }
    } catch (e) { /* кадр не розпізнано — пробуємо наступний */ }
    finally { busy = false; }
    if (stream) timer = setTimeout(tick, 150);
  }
  async function start() {
    box.hidden = false; document.body.style.overflow = 'hidden';
    say('Вмикаю камеру…');
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      say('Цей браузер не дає доступу до камери (потрібне захищене з\'єднання https). Введіть номер нижче.');
      return;
    }
    try {
      if ('BarcodeDetector' in window) {
        const formats = await window.BarcodeDetector.getSupportedFormats().catch(() => []);
        if (formats.includes('qr_code')) detector = new window.BarcodeDetector({ formats: ['qr_code'] });
      }
      if (!detector) await loadJsQR();
    } catch (e) {
      say('Не вдалося завантажити розпізнавання QR — перевірте з\'єднання. Можна ввести номер нижче.');
      return;
    }
    try {
      stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: 'environment' } }, audio: false });
    } catch (e) {
      say(e && e.name === 'NotAllowedError'
        ? 'Доступ до камери заборонено. Дозвольте камеру для цього сайту в налаштуваннях браузера й спробуйте ще раз — або введіть номер нижче.'
        : 'Камера недоступна. Введіть номер нижче.');
      return;
    }
    video.srcObject = stream;
    try { await video.play(); } catch (e) {}
    say('Наведіть камеру на QR-код наклейки');
    tick();
  }
  open.addEventListener('click', start);
  document.getElementById('as-scan-close').addEventListener('click', close);
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && !box.hidden) close(); });
  document.addEventListener('visibilitychange', () => { if (document.hidden && !box.hidden) close(); });
})();
