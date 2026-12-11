// Кнопки довгих дій (data-loading="Синхронізую…"): після натискання — крутилка й текст, і вдруге не натиснути, поки
// сервер працює (звірка з 1С — 5–15 с, оновлення довідників). Повернулися кнопкою «Назад» — кнопка знову звичайна.
(function () {
  document.addEventListener('submit', e => {
    const btn = e.submitter;
    if (!btn || !btn.hasAttribute('data-loading')) return;
    if (btn.classList.contains('is-loading')) { e.preventDefault(); return; }
    if (e.defaultPrevented) return;
    btn.classList.add('is-loading');
    btn.setAttribute('aria-busy', 'true');
    btn.dataset.idle = btn.innerHTML;
    const spin = document.createElement('span');
    spin.className = 'btn-spin';
    spin.setAttribute('aria-hidden', 'true');
    btn.replaceChildren(spin, document.createTextNode(btn.getAttribute('data-loading') || btn.textContent));
    setTimeout(() => { btn.disabled = true; });  // уже після надсилання: вимкнена кнопка у форму не потрапляє
  });
  addEventListener('pageshow', e => {
    if (!e.persisted) return;
    document.querySelectorAll('button.is-loading').forEach(btn => {
      btn.classList.remove('is-loading');
      btn.removeAttribute('aria-busy');
      btn.disabled = false;
      if (btn.dataset.idle !== undefined) btn.innerHTML = btn.dataset.idle;
    });
  });
})();
