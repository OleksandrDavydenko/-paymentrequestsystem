// Пошук працівника (активи: надходження, переміщення, ручне додавання). Розмітка: <div class="emp-pick" data-name="…"
// data-value="<GUID>" data-label="<ім'я>"> усередині контейнера з data-emp-scope, де є <select class="emp-dept">.
// Обрано відділ — підказки лише з нього («показати всіх» розширює); обрали працівника, а відділ порожній — відділ
// підставляється з його картки 1С; «У резерв» — працівника не буває. Дані — <script id="emp-data"> [{guid, name, dept,
// dept_name}]. Нові рядки форми: EmployeePicker.mount(el). «Оновити з 1С» (data-refresh — адреса) — щойно прийнятий
// у 1С співробітник з'являється одразу: список перезавантажується з 1С і підказки показуються заново.
window.EmployeePicker = (function () {
  const RESERVE = '__reserve__';
  const node = document.getElementById('emp-data');
  const people = node ? JSON.parse(node.textContent || '[]') : [];
  const byGuid = Object.fromEntries(people.map(p => [p.guid, p]));
  const refreshUrl = node ? node.dataset.refresh : '';
  let refreshing = null, refreshNote = '';
  function refreshPeople() {  // один запит на сторінку, хоч скільки полів
    if (refreshing) return refreshing;
    refreshing = fetch(refreshUrl, { method: 'POST', headers: { 'X-Requested-With': 'fetch',
        'X-CSRFToken': (document.querySelector('meta[name=csrf-token]') || {}).content || '' } })
      .then(r => { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(data => {
        const before = people.length;
        people.splice(0, people.length, ...data.employees);
        Object.keys(byGuid).forEach(k => delete byGuid[k]);
        people.forEach(p => { byGuid[p.guid] = p; });
        refreshNote = data.ok ? `Оновлено: ${people.length} працівників` + (people.length > before ? ` (+${people.length - before})` : '')
                              : 'Не вдалося оновити список: ' + (data.error || 'помилка');
      })
      .catch(() => { refreshNote = 'Не вдалося оновити список — спробуйте ще раз'; })
      .finally(() => { refreshing = null; });
    return refreshing;
  }

  function mount(box) {
    if (box.dataset.mounted) return;
    box.dataset.mounted = '1';
    const scope = box.closest('[data-emp-scope]') || document;
    const dept = scope.querySelector('select.emp-dept');
    const hidden = document.createElement('input');
    hidden.type = 'hidden';
    hidden.name = box.dataset.name;
    hidden.value = box.dataset.value || '';
    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'emp-input';
    input.autocomplete = 'off';
    input.placeholder = 'Працівник: прізвище…';
    input.setAttribute('aria-label', 'Працівник');
    input.value = box.dataset.label || (byGuid[hidden.value] || {}).name || '';
    const clear = document.createElement('button');
    clear.type = 'button';
    clear.className = 'emp-clear';
    clear.title = 'Не закріплювати за працівником';
    clear.textContent = '✕';
    const list = document.createElement('ul');
    list.className = 'as-suggest emp-suggest';
    list.hidden = true;
    box.append(hidden, input, clear, list);
    let found = [], active = -1, showAll = false;

    const KEEP = '__keep__';  // «не змінювати» відділ (переміщення) — як порожній
    const deptValue = () => (dept && dept.value !== KEEP ? dept.value : '');
    function pick(p) {
      hidden.value = p.guid;
      input.value = p.name;
      list.hidden = true;
      if (dept && !deptValue() && p.dept && [...dept.options].some(o => o.value === p.dept)) {
        dept.value = p.dept;
        dept.dispatchEvent(new Event('change', {bubbles: true}));
      }
      sync();
    }
    function reset() { hidden.value = ''; input.value = ''; sync(); }
    function sync() {
      const reserve = deptValue() === RESERVE;
      input.disabled = reserve;
      if (reserve && hidden.value) { hidden.value = ''; input.value = ''; }
      clear.hidden = !hidden.value;
      input.placeholder = reserve ? 'у резерві — без працівника' : 'Працівник: прізвище…';
    }
    function suggest() {
      const q = input.value.trim().toLowerCase();
      const d = deptValue();
      const limit = d && d !== RESERVE && !showAll;
      const pool = people.filter(p => !limit || p.dept === d);
      found = pool.filter(p => !q || p.name.toLowerCase().includes(q)).slice(0, 40);
      active = found.length ? 0 : -1;
      list.innerHTML = '';
      found.forEach((p, i) => {
        const li = document.createElement('li');
        li.className = i === active ? 'active' : '';
        li.innerHTML = '<strong></strong> <span class="muted"></span>';
        li.firstChild.textContent = p.name;
        li.lastChild.textContent = p.dept_name || '';
        li.addEventListener('mousedown', e => { e.preventDefault(); pick(p); });
        list.appendChild(li);
      });
      if (!found.length) {
        const li = document.createElement('li');
        li.className = 'emp-empty muted';
        li.textContent = limit ? 'У цьому відділі нікого не знайдено' : 'Нікого не знайдено';
        list.appendChild(li);
      }
      if (limit) {
        const li = document.createElement('li');
        li.className = 'emp-all';
        li.textContent = 'Показати працівників усіх відділів';
        li.addEventListener('mousedown', e => { e.preventDefault(); showAll = true; suggest(); });
        list.appendChild(li);
      }
      if (refreshUrl) {
        const li = document.createElement('li');
        li.className = 'emp-all emp-refresh';
        li.textContent = refreshing ? 'Оновлюю список…' : (refreshNote ? refreshNote + ' · оновити ще раз' : '↻ Немає в списку? Оновити список');
        li.addEventListener('mousedown', e => {
          e.preventDefault();
          if (refreshing) return;
          refreshPeople().then(() => { if (document.activeElement === input) suggest(); });
          suggest();
        });
        list.appendChild(li);
      }
      list.hidden = false;
    }
    input.addEventListener('focus', suggest);
    input.addEventListener('input', () => { hidden.value = ''; clear.hidden = true; suggest(); });
    input.addEventListener('keydown', e => {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        if (!found.length) return;
        e.preventDefault();
        active = (active + (e.key === 'ArrowDown' ? 1 : found.length - 1)) % found.length;
        [...list.children].forEach((li, i) => li.classList.toggle('active', i === active));
      } else if (e.key === 'Enter') {
        e.preventDefault();  // не надсилати форму з поля пошуку
        if (active >= 0 && found[active]) pick(found[active]);
      } else if (e.key === 'Escape') {
        list.hidden = true;
      }
    });
    input.addEventListener('blur', () => {
      list.hidden = true;
      if (!hidden.value) input.value = '';  // набране, але не вибране — не залишаємо
    });
    clear.addEventListener('click', reset);
    if (dept) dept.addEventListener('change', () => { showAll = false; sync(); });
    sync();
  }

  document.querySelectorAll('.emp-pick').forEach(mount);
  return {mount};
})();
