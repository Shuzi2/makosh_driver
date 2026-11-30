(() => {
  const colors = { cpu: '#167650', memory: '#2769a5', disk: '#6952a0', rx: '#273747', tx: '#cf4e1a' };
  const names = { rx: 'Вхід', tx: 'Вихід' };
  const minute = 60000;
  const formatNumber = new Intl.NumberFormat('uk-UA', { maximumFractionDigits: 1 });
  const shortTime = new Intl.DateTimeFormat('uk-UA', { timeZone: 'Europe/Kyiv', hour: '2-digit', minute: '2-digit' });
  const fullTime = new Intl.DateTimeFormat('uk-UA', {
    timeZone: 'Europe/Kyiv', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
  });
  const keysFor = key => key === 'network' ? ['rx', 'tx'] : [key];
  const valueText = (value, network) => formatNumber.format(value) + (network ? ' КБ/с' : ' %');

  function draw(canvas, points, keys, start, end, detailed, selected) {
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    if (!width || !height) return null;
    const scale = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = width * scale;
    canvas.height = height * scale;
    const ctx = canvas.getContext('2d');
    ctx.scale(scale, scale);
    const network = keys.length === 2;
    let peak = 1;
    for (const point of points) for (const key of keys) {
      if (Number.isFinite(point[key])) peak = Math.max(peak, point[key]);
    }
    const unit = 10 ** Math.floor(Math.log10(peak));
    const ceiling = network ? Math.ceil(peak / unit * 2) * unit / 2 : 100;
    const left = detailed ? 52 : 4;
    const right = width - (detailed ? 17 : 4);
    const top = 10;
    const bottom = height - (detailed ? 25 : 5);
    const x = time => left + (time - start) / Math.max(end - start, 1) * (right - left);
    const y = value => bottom - value / ceiling * (bottom - top);
    ctx.font = '11px system-ui';
    ctx.fillStyle = '#52616e';
    ctx.strokeStyle = '#e0e5eb';
    for (let step = 0; step <= 2; step++) {
      const value = ceiling * step / 2;
      ctx.beginPath();
      ctx.moveTo(left, y(value));
      ctx.lineTo(right, y(value));
      ctx.stroke();
      if (detailed) ctx.fillText(formatNumber.format(value) + (network ? '' : '%'), 5, y(value) + 4);
    }
    if (detailed) {
      const dateFormat = end - start > 25 * 60 * minute ? fullTime : shortTime;
      const ticks = width < 500 ? 2 : 4;
      for (let step = 0; step <= ticks; step++) {
        const time = start + (end - start) * step / ticks;
        ctx.textAlign = step === 0 ? 'left' : step === ticks ? 'right' : 'center';
        ctx.fillText(dateFormat.format(time), x(time), height - 6);
      }
    }
    const gap = detailed ? 15 * minute : 12_000;
    for (const key of keys) {
      ctx.lineWidth = detailed ? 1.7 : 1.4;
      ctx.strokeStyle = colors[key];
      ctx.fillStyle = colors[key];
      ctx.setLineDash(key === 'tx' ? [5, 3] : []);
      let previous = null;
      ctx.beginPath();
      for (const point of points) {
        if (!Number.isFinite(point[key])) {
          previous = null;
          continue;
        }
        const px = x(point.time);
        const py = y(point[key]);
        if (previous === null || point.time - previous > gap) {
          ctx.moveTo(px - 0.7, py);
          ctx.lineTo(px + 0.7, py);
        } else {
          ctx.lineTo(px, py);
        }
        previous = point.time;
      }
      ctx.stroke();
      if (selected && Number.isFinite(selected[key])) {
        ctx.beginPath();
        ctx.arc(x(selected.time), y(selected[key]), 4, 0, 2 * Math.PI);
        ctx.fill();
      }
    }
    ctx.setLineDash([]);
    return { left, right, ceiling };
  }

  const history = document.querySelector('[data-history-chart]');
  const source = document.getElementById('resource-history-data');
  if (history && source) {
    const data = JSON.parse(source.textContent);
    const canvas = history.querySelector('canvas');
    const summary = history.querySelector('[data-history-summary]');
    const reading = history.querySelector('[data-history-reading]');
    const buttons = [...history.querySelectorAll('[data-series]')];
    let metric;
    let points;
    let selected = -1;
    let geometry;
    function repaint() {
      geometry = draw(canvas, data.samples, keysFor(metric), data.start, data.end, true, points[selected]);
    }
    function select(index) {
      if (!points.length) return;
      const next = Math.max(0, Math.min(points.length - 1, index));
      if (next === selected) return;
      selected = next;
      const point = points[selected];
      reading.textContent = fullTime.format(point.time) + ' · ' + keysFor(metric)
        .filter(key => Number.isFinite(point[key]))
        .map(key => (names[key] ? names[key] + ' ' : '') + valueText(point[key], metric === 'network')).join(' · ');
      repaint();
    }
    function switchMetric(key) {
      metric = key;
      selected = -1;
      buttons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.series === key)));
      const keys = keysFor(key);
      points = data.samples.filter(point => keys.some(item => Number.isFinite(point[item])));
      summary.textContent = keys.map(item => {
        const values = points.filter(point => Number.isFinite(point[item]));
        if (!values.length) return '';
        const sum = values.reduce((total, point) => total + point[item], 0);
        const peak = values.reduce((max, point) => point[item] > max[item] ? point : max);
        const label = names[item] ? names[item] + ' · ' : '';
        return label + 'Середнє ' + valueText(sum / values.length, key === 'network') +
          ' · Пік ' + valueText(peak[item], key === 'network') + ' (' + fullTime.format(peak.time) + ')';
      }).filter(Boolean).join('  |  ');
      reading.textContent = points.length ? 'Торкніться графіка або скористайтеся стрілками на клавіатурі.' : 'За цей період немає даних для вибраного показника.';
      canvas.hidden = !points.length;
      repaint();
    }
    history.hidden = false;
    buttons.forEach(button => button.addEventListener('click', () => switchMetric(button.dataset.series)));
    function selectAtPointer(event) {
      if (!geometry || !points.length) return;
      const fraction = (event.clientX - canvas.getBoundingClientRect().left - geometry.left) / (geometry.right - geometry.left);
      const time = data.start + fraction * (data.end - data.start);
      select(points.reduce((best, point, index) => Math.abs(point.time - time) < Math.abs(points[best].time - time) ? index : best, 0));
    }
    canvas.addEventListener('pointerdown', selectAtPointer);
    canvas.addEventListener('pointermove', event => {
      if (event.pointerType === 'mouse') selectAtPointer(event);
    });
    canvas.addEventListener('keydown', event => {
      if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
      event.preventDefault();
      select(selected < 0 ? 0 : selected + (event.key === 'ArrowLeft' ? -1 : 1));
    });
    switchMetric('cpu');
    new ResizeObserver(repaint).observe(canvas);
  }

  const panel = document.querySelector('[data-resource-url]');
  if (panel) {
    let points = [];
    const cards = [...panel.querySelectorAll('[data-resource-key]')];
    function repaintTrends() {
      const end = points.at(-1)?.time;
      if (!end) return;
      for (const card of cards) {
        const keys = keysFor(card.dataset.resourceKey);
        const figure = card.querySelector('[data-resource-trend]');
        if (!points.some(point => keys.some(key => Number.isFinite(point[key])))) {
          figure.hidden = true;
          continue;
        }
        figure.hidden = false;
        const start = Math.min(points[0].time, end - 15_000);
        const geometry = draw(figure.querySelector('canvas'), points, keys, start, end, false);
        const detail = keys.length === 2 && geometry ? ' · Вхід / вихід · до ' + valueText(geometry.ceiling, true) : ' · шкала 0–100%';
        figure.querySelector('figcaption').textContent = 'До 10 хв від відкриття' + detail;
      }
    }
    panel.addEventListener('resource:sample', ({ detail }) => {
      const time = Date.parse(detail.sampled_at);
      const point = { time };
      for (const row of detail.rows) {
        if (row.key === 'network') {
          point.rx = row.rx;
          point.tx = row.tx;
        } else {
          point[row.key] = row.percent;
        }
      }
      points = [...points.filter(previous => previous.time >= time - 10 * minute), point];
      repaintTrends();
    });
    new ResizeObserver(repaintTrends).observe(panel);
  }
})();
