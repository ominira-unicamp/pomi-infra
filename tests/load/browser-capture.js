async (page) => {
  page.__pomiLoad = { events: [], phase: 'cold', started_at: Date.now(), active_all: 0, peak_all: 0 };
  const capture = page.__pomiLoad;
  const requests = new WeakMap();
  await page.route('**/*', async (route) => {
    if (!['GET', 'HEAD', 'OPTIONS'].includes(route.request().method())) return route.abort('blockedbyclient');
    return route.continue();
  });
  page.on('request', (request) => {
    capture.active_all++;
    capture.peak_all = Math.max(capture.peak_all, capture.active_all);
    const url = new URL(request.url());
    if (url.origin !== 'https://data.pomi.ominira.dev' || request.method() !== 'GET') return;
    const event = { path: url.pathname + url.search, phase: capture.phase, start_ms: Date.now() };
    requests.set(request, event);
    capture.events.push(event);
  });
  page.on('requestfinished', async (request) => {
    capture.active_all--;
    const event = requests.get(request);
    if (!event) return;
    event.end_ms = Date.now();
    event.status = (await request.response())?.status();
  });
  page.on('requestfailed', (request) => {
    capture.active_all--;
    const event = requests.get(request);
    if (!event) return;
    event.end_ms = Date.now();
    event.error = request.failure()?.errorText;
  });
  await page.goto('https://pomi.ominira.dev/planejamentos-de-semestre/novo', { waitUntil: 'domcontentloaded' });
  await page.waitForLoadState('networkidle', { timeout: 45000 });
  return { url: page.url(), peak_all: capture.peak_all, events: capture.events };
}
