import http from 'k6/http';
import exec from 'k6/execution';
import { check, randomSeed, sleep } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';

const fixtures = JSON.parse(open(__ENV.FIXTURES || '/artifacts/fixtures.json'));
const base = fixtures.base_url;
const smoke = __ENV.MODE === 'smoke';
const requestDuration = new Trend('pomi_request_duration', true);
const requestFailed = new Rate('pomi_request_failed');
const smokeCompleted = new Counter('pomi_smoke_completed');
const initialDuration = new Trend('pomi_initial_duration', true);
const levels = [[1, 1, 0, 0], [2, 1, 1, 0], [5, 3, 1, 1], [10, 6, 3, 1], [15, 9, 4, 2], [25, 15, 7, 3]];
const profiles = ['semester', 'curriculum', 'consultation'];
const stages = (column) => [...levels.flatMap((row, index) => [
  { duration: '60s', target: row[column] },
  { duration: index === 5 ? '600s' : '180s', target: row[column] },
]), { duration: '30s', target: 0 }];

export const options = {
  discardResponseBodies: true,
  userAgent: `PomiLoadTest/${__ENV.RUN_ID}`,
  scenarios: smoke ? { smoke: { executor: 'shared-iterations', vus: 1, iterations: 1, maxDuration: '10m' } } : Object.fromEntries(profiles.map((profile, index) => [profile, {
    executor: 'ramping-vus', exec: profile, startVUs: 0, stages: stages(index + 1), gracefulRampDown: '30s', gracefulStop: '30s',
  }])),
  thresholds: {
    pomi_request_failed: ['rate<0.01'],
    'pomi_request_duration{kind:detail}': ['p(95)<=1000'],
    'pomi_request_duration{kind:paginated}': ['p(95)<=2000'],
    'pomi_request_duration{kind:bulk}': ['p(95)<=10000'],
    pomi_initial_duration: ['p(95)<=30000'],
  },
};

let expires = 0;
let seeded = false;

function plateau() {
  if (smoke) return { plateau: 'smoke', phase: 'smoke' };
  let elapsed = exec.instance.currentTestRunDuration / 1000;
  for (let index = 0; index < levels.length; index++) {
    if (elapsed < 60) return { plateau: String(levels[index][0]), phase: 'ramp' };
    elapsed -= 60;
    const hold = index === 5 ? 600 : 180;
    if (elapsed < hold) return { plateau: String(levels[index][0]), phase: 'hold' };
    elapsed -= hold;
  }
  return { plateau: '0', phase: 'down' };
}

function spec(path, route, kind = 'detail', paginate = false) {
  return { url: `${base}${path}`, route, kind, paginate, seen: new Set() };
}

async function sequence(resources, profile) {
  await Promise.all(resources.map(async (resource) => {
    while (resource.url) {
      if (!resource.url.startsWith(`${base}/`) || resource.seen.has(resource.url)) exec.test.abort('Invalid pagination link');
      resource.seen.add(resource.url);
      const tags = { route: resource.route, kind: resource.kind, profile, ...plateau() };
      const response = await http.asyncRequest('GET', resource.url, null, {
        timeout: '30s', responseType: resource.paginate ? 'text' : 'none', tags: { name: resource.route, ...tags },
      });
      let valid = response.status === 200;
      let next = null;
      if (valid && resource.paginate) {
        try {
          const body = response.json();
          valid = Array.isArray(body.data) && body.links && (body.links.next === null || typeof body.links.next === 'string');
          if (valid && body.links.next) next = body.links.next.startsWith('/') ? `${base}${body.links.next}` : body.links.next;
        } catch (_) { valid = false; }
      }
      const resultTags = { ...tags, failed: valid ? '0' : '1' };
      requestDuration.add(response.timings.duration, resultTags);
      requestFailed.add(!valid, resultTags);
      check(response, { 'expected HTTP response': () => valid });
      if (!valid || Math.random() < 0.02) console.log(JSON.stringify({ event: 'request_sample', route: resource.route, status: response.status, duration_ms: response.timings.duration, request_id: response.headers['X-Request-Id'] || null, ...resultTags }));
      if (!valid && smoke) exec.test.abort(`Smoke failed: ${resource.route} status=${response.status}`);
      resource.url = next;
    }
  }));
}

function initial(profile) {
  const catalog = fixtures.catalog_id;
  const period = fixtures.study_period_id;
  if (profile === 'semester') return [
    spec('/study-periods?pageSize=all', '/study-periods', 'bulk'),
    spec('/courses?page=1&pageSize=1000', '/courses', 'paginated', true),
    spec('/courses?pageSize=all', '/courses', 'bulk'),
    spec('/catalog-program?pageSize=all', '/catalog-program', 'bulk'),
    spec(`/classes?page=1&pageSize=1000&filter[studyPeriodId]=${period}`, '/classes', 'paginated', true),
    spec(`/class-schedules?page=1&pageSize=1000&filter[studyPeriod][id]=${period}`, '/class-schedules', 'paginated', true),
  ];
  if (profile === 'curriculum') return [
    spec('/courses?pageSize=all', '/courses', 'bulk'),
    spec('/catalog-program?pageSize=all', '/catalog-program', 'bulk'),
    spec(`/catalogs/${catalog}`, '/catalogs/:id'),
    spec(`/catalog-courses?page=1&pageSize=1000&filter[catalogId]=${catalog}`, '/catalog-courses', 'paginated', true),
  ];
  return [spec('/units?pageSize=all', '/units', 'bulk'), spec('/catalogs?pageSize=all', '/catalogs', 'bulk'), spec('/courses?page=1&pageSize=20', '/courses', 'paginated')];
}

async function bootstrap(profile) {
  const resources = initial(profile);
  const openingCount = profile === 'semester' ? 4 : profile === 'curriculum' ? 2 : resources.length;
  await sequence(resources.slice(0, openingCount), profile);
  await sequence(resources.slice(openingCount), profile);
}

function interaction(profile) {
  const course = fixtures.courses[Math.floor(Math.random() * fixtures.courses.length)];
  if (profile === 'semester') return [
    spec(`/classes/${fixtures.class_id}`, '/classes/:id'),
    spec(`/class-schedules?page=1&pageSize=100&filter[class][id]=${fixtures.class_id}`, '/class-schedules', 'paginated'),
  ];
  if (profile === 'curriculum') return [
    spec(`/catalog-program/${fixtures.catalog_program_id}`, '/catalog-program/:id'),
    spec(`/catalog-courses?page=1&pageSize=20&filter[catalogId]=${fixtures.catalog_id}&filter[courseId]=${course.id}`, '/catalog-courses', 'paginated'),
  ];
  return Math.random() < 0.5 ? [spec(`/courses/${course.id}`, '/courses/:id')] : [spec(`/courses?page=1&pageSize=20&filter[code]=${encodeURIComponent(course.code)}`, '/courses', 'paginated')];
}

async function run(profile) {
  if (!seeded) { randomSeed(20261128 + __VU); seeded = true; }
  if (Date.now() >= expires) {
    const start = Date.now();
    await bootstrap(profile);
    initialDuration.add(Date.now() - start, { profile, ...plateau() });
    expires = Date.now() + (180 + Math.random() * 120) * 1000;
  }
  await sequence(interaction(profile), profile);
  sleep(5 + Math.random() * 10);
}

export async function semester() { await run('semester'); }
export async function curriculum() { await run('curriculum'); }
export async function consultation() { await run('consultation'); }
export default async function () {
  for (const profile of profiles) {
    const start = Date.now();
    await bootstrap(profile);
    initialDuration.add(Date.now() - start, { profile, ...plateau() });
    await sequence(interaction(profile), profile);
  }
  smokeCompleted.add(1);
}
