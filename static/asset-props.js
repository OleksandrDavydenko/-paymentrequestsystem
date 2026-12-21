// Властивості активу (templates/_asset_props.html): показує лише поля вибраного типу (решта схована й не
// надсилається), а у формі «Додати вручну» підставляє статтю типу, якщо її ще не вибрано.
// Дані — <script id="as-type-fields"> {id типу: {fields: [id поля], code: стаття}}.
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
      const t = map[sel.value] || { fields: [], code: '' };
      form.querySelectorAll('.as-attr').forEach(el => {
        const on = t.fields.includes(el.dataset.field);
        el.hidden = !on;
        el.querySelectorAll('input, select').forEach(i => { i.disabled = !on; });
      });
      if (fromUser && code && auto && t.code && [...code.options].some(o => o.value === t.code)) code.value = t.code;
    }
    sel.addEventListener('change', () => apply(true));
    apply(false);
  });
})();
