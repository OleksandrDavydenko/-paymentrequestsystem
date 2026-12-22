// «Налаштування → Активи»: статті з активами й відповідальні (templates/admin_settings/_assets.html).
// Стаття — пошук за кодом чи назвою (datalist), під полем — власник статті в 1С; відповідальні — пошук людини
// (співробітники 1С з поштою й користувачі системи), вибрані — плашками; у форму йде прихована «пошта, пошта».
(function () {
  const body = document.getElementById('as-items-body');
  if (!body) return;
  const info = JSON.parse(document.getElementById('as-items-info').textContent || '{}');
  const people = JSON.parse(document.getElementById('as-people-data').textContent || '[]');
  const byEmail = Object.fromEntries(people.map(p => [p.email, p]));
  const EMAIL = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
  let next = body.rows.length;

  const codeOf = raw => (raw || '').split(' — ')[0].trim();

  function showOwner(input) {
    const box = input.parentElement.querySelector('.as-item-owner');
    const raw = input.value.trim();
    let code = codeOf(raw);
    if (!info[code]) {  // ввели назву без коду
      const found = Object.entries(info).find(([, it]) => it.name.toLowerCase() === raw.toLowerCase());
      code = found ? found[0] : code;
    }
    const it = info[code];
    if (!raw) { box.textContent = ''; return; }
    if (!it) { box.textContent = 'Такої статті немає в довіднику — виберіть із підказок'; box.classList.add('err'); return; }
    box.classList.remove('err');
    box.textContent = it.owner ? `Власник (Owner): ${it.owner}` : `Власника в 1С не вказано · ${it.about}`;
    if (it.owner && it.about) box.textContent += ` · ${it.about}`;
    if (it.variants) box.textContent += ` · Варіанти: ${it.variants} — ті самі відповідальні`;
  }

  function peoplePicker(wrap) {
    const hidden = wrap.querySelector('input[type=hidden]');
    let chosen = JSON.parse(wrap.dataset.people || '[]');
    const chips = document.createElement('div');
    chips.className = 'as-chips';
    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'as-people-input';
    input.placeholder = 'Прізвище або пошта…';
    input.autocomplete = 'off';
    const list = document.createElement('ul');
    list.className = 'as-suggest';
    list.hidden = true;
    wrap.append(chips, input, list);
    let found = [], active = -1;

    function save() { hidden.value = chosen.map(p => p.email).join(', '); }
    function render() {
      chips.innerHTML = '';
      chosen.forEach((p, i) => {
        const chip = document.createElement('span');
        chip.className = 'as-chip';
        chip.title = p.email;
        chip.textContent = p.name && p.name !== p.email ? p.name : p.email;
        const x = document.createElement('button');
        x.type = 'button';
        x.textContent = '✕';
        x.title = 'Прибрати';
        x.addEventListener('click', () => { chosen.splice(i, 1); render(); save(); });
        chip.appendChild(x);
        chips.appendChild(chip);
      });
    }
    function add(p) {
      if (!chosen.some(c => c.email === p.email)) chosen.push(p);
      input.value = ''; list.hidden = true; render(); save(); input.focus();
    }
    function suggest() {
      const q = input.value.trim().toLowerCase();
      found = q.length < 2 ? [] : people.filter(p => !chosen.some(c => c.email === p.email)
        && (p.name.toLowerCase().includes(q) || p.email.includes(q))).slice(0, 12);
      if (EMAIL.test(q) && !byEmail[q] && !chosen.some(c => c.email === q)) found.push({email: q, name: q, dept: 'інша пошта'});
      active = found.length ? 0 : -1;
      list.innerHTML = '';
      found.forEach((p, i) => {
        const li = document.createElement('li');
        li.className = i === active ? 'active' : '';
        li.innerHTML = '<strong></strong> <span class="muted"></span>';
        li.firstChild.textContent = p.name;
        li.lastChild.textContent = [p.email !== p.name ? p.email : '', p.dept].filter(Boolean).join(' · ');
        li.addEventListener('mousedown', e => { e.preventDefault(); add(p); });
        list.appendChild(li);
      });
      list.hidden = !found.length;
    }
    input.addEventListener('input', suggest);
    input.addEventListener('keydown', e => {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        if (!found.length) return;
        e.preventDefault();
        active = (active + (e.key === 'ArrowDown' ? 1 : found.length - 1)) % found.length;
        [...list.children].forEach((li, i) => li.classList.toggle('active', i === active));
      } else if (e.key === 'Enter') {
        e.preventDefault();  // не надсилати форму з поля пошуку
        if (active >= 0 && found[active]) add(found[active]);
      } else if (e.key === 'Escape') {
        list.hidden = true;
      } else if (e.key === 'Backspace' && !input.value && chosen.length) {
        chosen.pop(); render(); save();
      }
    });
    input.addEventListener('blur', () => { list.hidden = true; });
    render();
  }

  function initRow(tr) {
    const item = tr.querySelector('.as-item-input');
    item.addEventListener('input', () => showOwner(item));
    item.addEventListener('change', () => showOwner(item));
    showOwner(item);
    peoplePicker(tr.querySelector('.as-people'));
    tr.querySelector('.as-item-remove').addEventListener('click', () => tr.remove());
  }

  function addRow(focus) {
    const i = next++;
    const tr = document.createElement('tr');
    tr.innerHTML =
      `<td data-label="Стаття"><input type="text" name="ai-${i}-code" list="as-items-list" class="as-item-input"` +
      ' autocomplete="off" placeholder="Код або назва статті…"><div class="as-item-owner muted"></div></td>' +
      `<td data-label="Відповідальні"><div class="as-people" data-people="[]"><input type="hidden" name="ai-${i}-emails" value=""></div></td>` +
      '<td><button type="button" class="btn-link as-item-remove" title="Прибрати статтю">✕</button></td>';
    body.appendChild(tr);
    initRow(tr);
    if (focus !== false) tr.querySelector('.as-item-input').focus();
  }

  [...body.rows].forEach(initRow);
  document.getElementById('as-item-add').addEventListener('click', () => addRow());
  if (!body.rows.length) addRow(false);
})();
