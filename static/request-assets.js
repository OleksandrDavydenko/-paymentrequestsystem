// Блок «Матеріальні активи» у формі заявки (templates/request/_assets.html): видно, коли вибрана стаття — з активами
// («Налаштування → Активи»); рядки додаються й прибираються тут, сума рядка й разом рахуються одразу.
(function () {
  const block = document.getElementById('assets-block');
  const body = document.getElementById('assets-body');
  if (!block || !body) return;
  const codes = JSON.parse(block.dataset.codes || '[]');
  const code = document.getElementById('expense_code');
  const none = document.getElementById('assets-none');
  const totalCell = document.getElementById('assets-total');
  const currency = document.getElementById('currency');
  const num = s => { const n = parseFloat(String(s || '').replace(/[\s  ]/g, '').replace(',', '.')); return isNaN(n) ? null : n; };
  const fmt = n => n.toLocaleString('uk-UA', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  let next = body.rows.length;

  function toggle() {
    block.hidden = !(code && codes.includes(code.value));
  }

  function refresh() {
    let total = 0;
    for (const tr of body.rows) {
      const q = num(tr.querySelector('.as-qty').value), p = num(tr.querySelector('.as-price').value);
      const sum = q && p ? q * p : null;
      tr.querySelector('.as-line-sum').textContent = sum === null ? '' : fmt(sum);
      total += sum || 0;
    }
    totalCell.textContent = body.rows.length ? fmt(total) + ' ' + ((currency && currency.value) || '') : '';
    if (none) {  // «активів немає» — лише коли рядків немає
      none.disabled = body.rows.length > 0;
      if (none.disabled) none.checked = false;
    }
  }

  function addRow() {
    const i = next++;
    const tr = document.createElement('tr');
    tr.innerHTML =
      `<td><input type="text" name="assets-${i}-name" maxlength="300" autocomplete="off" placeholder="Напр.: Ноутбук Lenovo ThinkPad E14"></td>` +
      `<td><input type="text" inputmode="numeric" name="assets-${i}-qty" value="1" class="as-qty" autocomplete="off"></td>` +
      `<td><input type="text" inputmode="decimal" name="assets-${i}-price" class="as-price" autocomplete="off"></td>` +
      '<td class="num as-line-sum"></td>' +
      '<td><button type="button" class="btn-link as-remove" title="Видалити рядок">✕</button></td>';
    body.appendChild(tr);
    refresh();
    tr.querySelector('input').focus();
  }

  document.getElementById('assets-add').addEventListener('click', addRow);
  body.addEventListener('click', e => {
    if (e.target.classList.contains('as-remove')) { e.target.closest('tr').remove(); refresh(); }
  });
  body.addEventListener('input', refresh);
  if (code) code.addEventListener('change', toggle);  // подія від expense-picker.js (не спливає)
  if (currency) currency.addEventListener('change', refresh);
  toggle();
  refresh();
})();
