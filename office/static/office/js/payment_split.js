(() => {
    const form = document.querySelector('#split');
    const rows = Array.from(form.querySelectorAll('.allocation'));
    const search = form.querySelector('#filter');
    const summary = form.querySelector('output');
    const currency = new Intl.NumberFormat('en-GB', {style: 'currency', currency: 'GBP'});
    function refresh() {
        let allocated = 0, count = 0;
        const query = search.value.trim().toLowerCase();
        for (const row of rows) {
            const input = row.querySelector('input');
            const selected = !!input.value || input.validity.badInput;
            row.hidden = !selected && !row.textContent.toLowerCase().includes(query);
            row.querySelector('button').textContent = selected ? 'Clear' : 'Use full balance';
            if (selected) {
                allocated += Math.round((input.valueAsNumber || 0) * 100);
                count++;
            }
        }
        form.querySelector('#empty').hidden = !rows.length || rows.some(row => !row.hidden);
        const remaining = Number(form.dataset.pence) - allocated;
        summary.textContent = count + ' selected · ' + currency.format(allocated / 100) +
            ' allocated · ' + currency.format(Math.abs(remaining) / 100) +
            (remaining < 0 ? ' over' : ' left');
        summary.dataset.ready = remaining === 0;
        form.querySelector('[type=submit]').disabled = remaining !== 0;
    }
    for (const row of rows) {
        const input = row.querySelector('input');
        row.querySelector('button').addEventListener('click', () => {
            input.value = input.value || input.validity.badInput ? '' : input.max;
            refresh();
        });
    }
    form.addEventListener('input', refresh);
    refresh();
})();
