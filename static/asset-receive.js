// Форма підтвердження надходження (templates/asset_receive.html): розподіл рядка на частини — кількість · відділ або
// «У резерв» · працівник. Одна частина — уся кількість (поле кількості частини сховане); «Розділити» додає частину на
// 1 шт., забираючи її з першої; під рядком — скільки розподілено.
(function () {
  const form = document.getElementById('as-receive');
  if (!form) return;
  const num = s => { const n = parseInt(String(s || '').replace(/\s/g, ''), 10); return isNaN(n) ? 0 : n; };

  form.querySelectorAll('.rc-line').forEach(line => {
    const i = line.dataset.line;
    const qty = line.querySelector('.rc-qty');
    const box = line.querySelector('.rc-parts');
    const sum = line.querySelector('.rc-sum');
    const split = line.querySelector('.rc-split');
    if (!qty || !box) return;  // рядок, що вже надійшов, або дешевший за поріг
    const parts = () => [...box.querySelectorAll('.rc-part')];
    let next = parts().length;

    function refresh() {
      const ps = parts();
      const single = ps.length === 1;
      ps.forEach(p => {
        p.querySelector('.rc-part-qty').hidden = single;
        p.querySelector('.rc-part-remove').hidden = single;
      });
      if (single) ps[0].querySelector('.rc-part-qty').value = qty.value;
      const total = num(qty.value);
      const given = ps.reduce((a, p) => a + num(p.querySelector('.rc-part-qty').value), 0);
      sum.textContent = single ? '' : `розподілено ${given} з ${total}`;
      sum.classList.toggle('rc-bad', !single && given !== total);
      split.hidden = total < 2 || ps.length >= total;
    }

    split.addEventListener('click', () => {
      const ps = parts();
      const first = ps[0];
      const fq = first.querySelector('.rc-part-qty');
      if (ps.length === 1) fq.value = qty.value;
      if (num(fq.value) > 1) fq.value = num(fq.value) - 1;
      const k = next++;
      const part = first.cloneNode(true);
      part.querySelector('.rc-part-qty').name = `r-${i}-p${k}-qty`;
      part.querySelector('.rc-part-qty').value = 1;
      const sel = part.querySelector('select.emp-dept');
      sel.name = `r-${i}-p${k}-dep`;
      sel.value = '__reserve__';
      const old = part.querySelector('.emp-pick');
      const pick = document.createElement('div');
      pick.className = 'emp-pick';
      pick.dataset.name = `r-${i}-p${k}-emp`;
      old.replaceWith(pick);
      box.appendChild(part);
      window.EmployeePicker.mount(pick);
      refresh();
    });
    box.addEventListener('click', e => {
      if (!e.target.classList.contains('rc-part-remove') || parts().length < 2) return;
      const part = e.target.closest('.rc-part');
      const first = parts()[0] === part ? parts()[1] : parts()[0];
      const fq = first.querySelector('.rc-part-qty');
      fq.value = num(fq.value) + num(part.querySelector('.rc-part-qty').value);
      part.remove();
      refresh();
    });
    box.addEventListener('input', refresh);
    qty.addEventListener('input', refresh);
    refresh();
  });
})();
