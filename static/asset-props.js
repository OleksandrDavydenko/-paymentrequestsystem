// Властивості активу (templates/_asset_props.html): показує поля вибраного типу й поля «для всіх типів»
// (решта схована й не надсилається), а у формі «Додати вручну» підставляє статтю типу, якщо її ще не вибрано.
// Дані — <script id="as-type-fields"> {id типу: {fields: [id поля], codes: [стаття типу та її варіанти]}}.
(function () {
  const node = document.getElementById('as-type-fields');
  if (!node) return;
  const map = JSON.parse(node.textContent || '{}');
  document.querySelectorAll('select.as-type-select').forEach(sel => {
    const form = sel.closest('form') || document;
    const code = form.querySelector('#as-code');
    let auto = code && !code.value;  // статтю ще не вибирали — підставляємо статтю типу
    if (code) code.addEventListener('change', () => { auto = false; });
    function apply(fromUser) {
      const t = map[sel.value] || { fields: [], codes: [] };
      form.querySelectorAll('.as-attr').forEach(el => {
        const on = el.dataset.common === '1' || t.fields.includes(el.dataset.field);
        el.hidden = !on;
        el.querySelectorAll('input, select').forEach(i => { i.disabled = !on; });
      });
      const found = code && (t.codes || []).find(c => [...code.options].some(o => o.value === c));
      if (fromUser && auto && found) code.value = found;
    }
    sel.addEventListener('change', () => apply(true));
    apply(false);
  });
})();
