import argparse
import collections
import datetime
import hashlib
import json
import math
import os
import pathlib
import subprocess
import threading
import time
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = 'https://data.pomi.ominira.dev'
IMAGE = 'grafana/k6@sha256:3d8e5c7f1d53ec59408c2ffbd9943602a0985ffcbd4a2430ec00f3ffca89796e'
POLICY = 'degradation-allowed-v1'
LEVELS = [(1, 180), (2, 180), (5, 180), (10, 180), (15, 180), (25, 600)]


def percentile(values, fraction=0.95):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)] if ordered else None


class Guard:
    def __init__(self):
        self.reference = None
        self.last_sample = None
        self.ready_failures = 0
        self.requests = collections.deque()

    def sample(self, sample, now):
        if 'probe_error' in sample:
            return None
        self.last_sample = now
        if self.reference is None:
            self.reference = sample
        for key in ['container_id', 'image_id', 'restart_count', 'host_oom_kill', 'container_oom_kill', 'started_at']:
            if sample[key] != self.reference[key]:
                return f'Alteração de {key}'
        if not sample['running'] or sample['health'] != 'healthy':
            return 'Data API sem saúde no Docker'
        if sample['backup_active']:
            return 'Backup concorrente'
        if sample.get('concurrent_operation'):
            return 'Implantação ou importação concorrente'

        return None

    def ready(self, success):
        self.ready_failures = 0 if success else self.ready_failures + 1
        return 'Três falhas consecutivas de readiness' if self.ready_failures >= 3 else None

    def request(self, point, now):
        return None

    def tick(self, now, started):
        if now - (self.last_sample if self.last_sample is not None else started) > 10:
            return 'Monitoramento do servidor ausente por mais de 10 segundos'

        return None


class Run:
    def __init__(self, baseline_only=False):
        self.id = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        self.folder = ROOT / '.local' / 'load-tests' / self.id
        self.folder.mkdir(parents=True)
        self.baseline_only = baseline_only
        self.guard = Guard()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.reason = None
        self.phase = 'baseline'
        self.samples = []
        self.points = []
        self.readiness = []
        self.started = time.monotonic()
        self.load_started = None
        self.load_elapsed = 0
        self.max_vus = 0
        self.last_update = 0
        self.initial_points = []
        self.generator = None
        self.monitor = None
        self.container = None
        self.children = []
        self.metadata = {'policy': POLICY, 'scenario_revision': 'frontend-public-journey-v3', 'initial_request_chains': {'semester': 6, 'curriculum': 4, 'consultation': 3}, 'run_id': self.id, 'base_url': BASE, 'k6_image': IMAGE, 'started_at': time.time(), 'max_vus_planned': 25, 'baseline_seconds': 300, 'recovery_seconds': 300}
        self.ssh = ['ssh', '-F', '/dev/null', '-i', str(ROOT / '.local/pomi-lightsail'), '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'StrictHostKeyChecking=yes', '-o', f'UserKnownHostsFile={ROOT / ".local/known_hosts"}', 'ubuntu@' + (ROOT / '.local/lightsail-host').read_text().strip()]

    def write(self, name, value):
        (self.folder / name).write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')

    def fail(self, reason):
        with self.lock:
            if self.reason is None:
                self.reason = reason
                print(f'Interrupção: {reason}', flush=True)

    def monitor_loop(self):
        with (self.folder / 'host.ndjson').open('a') as output:
            for line in self.monitor.stdout:
                try:
                    sample = json.loads(line)
                    sample['received_at'] = time.time()
                    sample['phase'] = self.phase
                    output.write(json.dumps(sample) + '\n')
                    output.flush()
                    with self.lock:
                        self.samples.append(sample)
                        reason = self.guard.sample(sample, time.monotonic())
                    if reason:
                        self.fail(reason)
                except (ValueError, KeyError, TypeError) as error:
                    self.fail('Amostra de monitoramento inválida: ' + type(error).__name__)

    def ready_loop(self):
        with (self.folder / 'readiness.ndjson').open('a') as output:
            while not self.stop.is_set():
                start = time.monotonic()
                status = None
                try:
                    request = urllib.request.Request(BASE + '/ready', headers={'User-Agent': 'PomiLoadTest/' + self.id})
                    with urllib.request.urlopen(request, timeout=3) as response:
                        status = response.status
                except Exception:
                    pass
                point = {'time': time.time(), 'status': status, 'duration_ms': (time.monotonic() - start) * 1000, 'phase': self.phase}
                self.readiness.append(point)
                output.write(json.dumps(point) + '\n')
                output.flush()
                with self.lock:
                    reason = self.guard.ready(status == 200)
                if reason:
                    self.fail(reason)
                self.stop.wait(max(0, 5 - (time.monotonic() - start)))

    def wait(self, seconds, ignore_failure=False):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            with self.lock:
                reason = self.guard.tick(time.monotonic(), self.started)
            if reason:
                self.fail(reason)
            if self.reason and not ignore_failure:
                return False
            if time.monotonic() - self.last_update >= 60:
                sample = next((s for s in reversed(self.samples) if 'available_mib' in s), {})
                print(json.dumps({'phase': self.phase, 'remaining_seconds': round(end-time.monotonic()), 'available_mib': sample.get('available_mib'), 'data_mib': sample.get('data_mib'), 'swap_used_pct': sample.get('swap_used_pct') }), flush=True)
                self.last_update = time.monotonic()
            time.sleep(0.5)
        return True

    def get(self, path):
        if self.reason:
            raise RuntimeError(self.reason)
        request = urllib.request.Request(BASE + path, headers={'User-Agent': 'PomiLoadTest/' + self.id})
        start = time.monotonic()
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.load(response)
        with (self.folder / 'discovery.ndjson').open('a') as output:
            output.write(json.dumps({'path': path, 'duration_ms': (time.monotonic()-start)*1000, 'status': 200}) + '\n')
        return data

    def discover(self):
        course = self.get('/courses?page=1&pageSize=1')['data'][0]
        if 'latestCatalogCourse' in course or 'lastCatalogCourse' in course:
            raise RuntimeError('Contrato antigo de courses ainda presente')
        catalogs = self.get('/catalogs?pageSize=all')['data']
        selected = None
        for catalog in sorted(catalogs, key=lambda c: str(c.get('year', '')), reverse=True)[:5]:
            key = urllib.parse.quote(str(catalog['id']))
            courses = self.get('/catalog-courses?page=1&pageSize=20&filter[catalogId]=' + key)['data']
            programs = self.get('/catalog-program?page=1&pageSize=1&filter[catalogId]=' + key)['data']
            if courses and programs:
                selected = (catalog, courses, programs)
                break
        if selected is None:
            raise RuntimeError('Nenhum catálogo recente com cursos e programas')
        periods = self.get('/study-periods?pageSize=all')['data']
        period_class = None
        for period in sorted(periods, key=lambda p: (str(p.get('year', '')), str(p.get('period', p.get('semester', '')))), reverse=True)[:6]:
            classes = self.get('/classes?page=1&pageSize=1&filter[studyPeriodId]=' + urllib.parse.quote(str(period['id'])))['data']
            if classes:
                period_class = (period, classes[0])
                break
        if period_class is None:
            raise RuntimeError('Nenhum período recente com turmas')
        catalog, courses, programs = selected
        fixtures = {'base_url': BASE, 'catalog_id': catalog['id'], 'catalog_program_id': programs[0]['id'], 'study_period_id': period_class[0]['id'], 'class_id': period_class[1]['id'], 'courses': [{'id': c['courseId'], 'code': c['code']} for c in courses]}
        self.write('fixtures.json', fixtures)

    def browser_gate(self):
        self.phase = 'browser'
        path = self.folder / 'browser-evidence.json'
        print(f'Conferência do navegador: gravar evidência em {path}', flush=True)
        deadline = time.monotonic() + 900
        while not path.exists() and time.monotonic() < deadline:
            if not self.wait(5):
                return False
        if not path.exists():
            self.fail('Conferência de navegador não concluída em 15 minutos')
            return False
        evidence = json.loads(path.read_text())
        if evidence.get('validated') is not True or not evidence.get('cold_requests') or not evidence.get('warm_requests'):
            self.fail('Evidência do navegador ausente ou inválida')
            return False
        source = (ROOT / 'tests/load/data-api.k6.js').read_bytes()
        (self.folder / 'sources/tests/load/data-api.k6.js').write_bytes(source)
        self.metadata['sha256']['tests/load/data-api.k6.js'] = hashlib.sha256(source).hexdigest()
        self.metadata['browser_evidence'] = evidence
        self.metadata['scenario_revision'] = evidence.get('scenario_revision', self.metadata['scenario_revision'])
        self.write('metadata.json', self.metadata)
        return True

    def metric_loop(self, mode, process):
        path = self.folder / f'k6-{mode}.ndjson'
        while not path.exists() and process.poll() is None:
            time.sleep(0.1)
        if not path.exists():
            return
        with path.open() as stream:
            while True:
                line = stream.readline()
                if not line:
                    if process.poll() is not None:
                        break
                    time.sleep(0.1)
                    continue
                try:
                    event = json.loads(line)
                    if event.get('type') != 'Point':
                        continue
                    point = event['data']
                    if event['metric'] == 'vus' and mode == 'load':
                        self.max_vus = max(self.max_vus, point['value'])
                    if event['metric'] == 'pomi_initial_duration':
                        point['mode'] = mode
                        self.initial_points.append(point)
                    if event['metric'] == 'pomi_request_duration':
                        point['mode'] = mode
                        with self.lock:
                            self.points.append(point)
                            self.guard.request(point, time.monotonic())
                except (ValueError, KeyError):
                    self.fail('Saída de métricas do k6 inválida')

    def generate(self, mode):
        self.phase = mode
        self.container = f'pomi-data-load-{self.id.lower()}-{mode}'
        args = ['docker', 'run', '--rm', '--name', self.container, '--user', f'{os.getuid()}:{os.getgid()}', '-v', f'{self.folder / "sources/tests/load/data-api.k6.js"}:/scripts/test.js:ro', '-v', f'{self.folder}:/artifacts', '-e', 'FIXTURES=/artifacts/fixtures.json', '-e', f'RUN_ID={self.id}', '-e', f'MODE={mode}', IMAGE, 'run', '--out', f'json=/artifacts/k6-{mode}.ndjson', '--summary-export', f'/artifacts/k6-{mode}-summary.json', '/scripts/test.js']
        with (self.folder / f'k6-{mode}.console.log').open('w') as output:
            process = subprocess.Popen(args, stdout=output, stderr=subprocess.STDOUT)
            self.generator = process
            reader = threading.Thread(target=self.metric_loop, args=(mode, process), daemon=True)
            reader.start()
            if mode == 'load':
                self.load_started = time.monotonic()
            while process.poll() is None:
                if not self.wait(5):
                    self.stop_generator()
                    break
            code = process.wait(timeout=15)
            reader.join(timeout=5)
            if mode == 'load':
                self.load_elapsed = time.monotonic() - self.load_started
            self.generator = None
            if mode == 'smoke' and code in (0, 99):
                summary_path = self.folder / 'k6-smoke-summary.json'
                summary = json.loads(summary_path.read_text()) if summary_path.exists() else {}
                metric = summary.get('metrics', {}).get('pomi_smoke_completed', {})
                if metric.get('count', metric.get('values', {}).get('count', 0)) != 1:
                    self.fail('Smoke incompleto: os três perfis não foram concluídos')
            if code not in (0, 99):
                self.fail(f'k6 {mode} terminou com código {code}')
            return code in (0, 99) and self.reason is None

    def stop_generator(self):
        if self.generator and self.generator.poll() is None:
            subprocess.run(['docker', 'stop', '--time', '5', self.container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)

    def observe(self):
        recent = next((s for s in reversed(self.samples) if 'available_mib' in s), {})
        if not recent or not recent.get('running') or recent.get('health') != 'healthy':
            self.write('observe.json', {'skipped': 'Data API sem saúde ou monitoramento indisponível após recuperação'})
            return
        args = self.ssh + [f'sudo python3 -u - {self.id} {self.metadata["started_at"]} {time.time()}']
        output = subprocess.run(args, input=(self.folder / 'sources/scripts/data-load-observe.py').read_text(), capture_output=True, text=True, timeout=50)
        if output.returncode:
            self.write('observe.json', {'error': 'Falha na coleta remota'})
        else:
            self.write('observe.json', json.loads(output.stdout))

    def report(self):
        valid = [s for s in self.samples if 'available_mib' in s]
        groups = {}
        for point in self.points:
            tags = point['tags']
            key = '|'.join([point['mode'], tags.get('plateau', ''), tags.get('phase', ''), tags.get('profile', ''), tags.get('route', ''), tags.get('kind', '')])
            groups.setdefault(key, []).append(point)
        rows = [{'group': key, 'samples': len(points), 'failures': sum(p['tags'].get('failed') == '1' for p in points), 'p95_ms': percentile([p['value'] for p in points])} for key, points in sorted(groups.items())]
        completed = []
        elapsed = 0
        for level, duration in LEVELS:
            elapsed += 60 + duration
            if self.load_elapsed >= elapsed:
                completed.append(level)
        accepted = []
        classifications = []
        for level, _ in LEVELS:
            points = [p for p in self.points if p['mode'] == 'load' and p['tags'].get('plateau') == str(level)]
            sessions = [p['value'] for p in self.initial_points if p['mode'] == 'load' and p['tags'].get('plateau') == str(level)]
            violations = []
            if points and sum(p['tags'].get('failed') == '1' for p in points)/len(points) >= 0.01:
                violations.append('erros >=1%')
            for kind, limit in [('detail', 1000), ('paginated', 2000), ('bulk', 10000)]:
                value = percentile([p['value'] for p in points if p['tags'].get('kind') == kind])
                if value is not None and value > limit:
                    violations.append(f'p95 {kind} >{limit}ms')
            if sessions and percentile(sessions) > 30000:
                violations.append('p95 inicialização >30000ms')
            if level in completed:
                state = 'degradado' if violations else 'concluído'
                if not violations and points:
                    accepted.append(level)
            else:
                state = 'interrompido' if points else 'não executado'
            classifications.append({'vus': level, 'state': state, 'samples': len(points), 'violations': violations, 'initial_samples': len(sessions), 'initial_p95_ms': percentile(sessions)})
        recovery = [s for s in valid if s['phase'] == 'recovery']
        databases = [s['postgres']['database'] for s in valid if 'postgres' in s]
        delta = {key: databases[-1][key]-databases[0][key] for key in ['blks_read', 'blks_hit', 'temp_files', 'temp_bytes', 'deadlocks']} if len(databases) > 1 and databases[-1]['stats_reset'] == databases[0]['stats_reset'] else None
        initial_p95 = percentile([p['value'] for p in self.initial_points if p['mode'] == 'load'])
        pressure_peaks = {key: max((s[key] for s in valid if s.get(key) is not None), default=None) for key in ['cpu_pct', 'swap_in_mib_s', 'swap_out_mib_s', 'psi_some_pct', 'psi_full_pct']}
        result = {'pressure_peaks': pressure_peaks, 'policy': POLICY, 'plateaus': classifications, 'initial_p95_ms': initial_p95, 'session_limit_passed': initial_p95 is not None and initial_p95 <= 30000, 'postgres_delta': delta, 'recovery_last_available_mib': recovery[-1]['available_mib'] if recovery else None, 'recovery_last_data_mib': recovery[-1]['data_mib'] if recovery else None, 'load_responses_per_second': sum(p['mode'] == 'load' for p in self.points)/self.load_elapsed if self.load_elapsed else None, 'run_id': self.id, 'reason': self.reason, 'load_started': self.load_started is not None, 'max_vus_observed': self.max_vus, 'completed_plateaus': completed, 'http_accepted_plateaus': accepted, 'load_elapsed_seconds': self.load_elapsed, 'http_groups': rows, 'minimum_available_mib': min((s['available_mib'] for s in valid), default=None), 'peak_data_mib': max((s['data_mib'] or 0 for s in valid), default=None), 'peak_swap_pct': max((s['swap_used_pct'] for s in valid), default=None), 'host_samples': len(valid), 'postgres_samples': sum('postgres' in s for s in valid), 'readiness_failures': sum(p['status'] != 200 for p in self.readiness)}
        self.write('result.json', result)
        self.metadata['ended_at'] = time.time()
        self.write('metadata.json', self.metadata)
        report = ROOT.parent / 'docs/relatorios' / f'carga-data-api-{self.id}.md'
        report.parent.mkdir(parents=True, exist_ok=True)
        lines = [f'# Teste de carga Data API — {self.id}', '', f'Alvo: {BASE}.', f'Cenário: {self.metadata.get("scenario_revision", "não informado")}; política: {POLICY}. Fontes preservadas em `sources/`.', '', f'Resultado: {self.reason or "execução concluída"}.', '', f'Carga iniciada: {"sim" if result["load_started"] else "não"}. Máximo observado: {self.max_vus} VUs.', f'Patamares completos: {completed}. Patamares com critérios HTTP atendidos: {accepted}. Recursos elevados são medidos sem interrupção por limites fixos.', '', f'Amostras do host: {len(valid)}; PostgreSQL: {result["postgres_samples"]}; readiness com falha: {result["readiness_failures"]}.', f'Mínimo MemAvailable: {result["minimum_available_mib"]} MiB; pico Data: {result["peak_data_mib"]} MiB; pico swap: {result["peak_swap_pct"]}%.', '', f'Artefatos locais: `{self.folder}`.', f'Imagem k6: `{IMAGE}`.', '', 'As estatísticas do PostgreSQL são globais e incluem o tráfego existente. Não demonstram causalidade isoladamente. Tendência de memória não comprova vazamento. Patamar não concluído não estabelece capacidade sustentável.', '']
        lines += ['', '## Classificação dos patamares', '', '| VUs | Estado | Amostras | Degradação |', '|---:|---|---:|---|'] + [f'| {p["vus"]} | {p["state"]} | {p["samples"]} | {", ".join(p["violations"]) or "—"} |' for p in classifications] + ['', '## Métricas por rota', '', '| Modo / patamar / fase / perfil / rota / tipo | Amostras | Falhas | p95 ms |', '|---|---:|---:|---:|']
        lines += [f'| {r["group"].replace("|", " / ")} | {r["samples"]} | {r["failures"]} | {r["p95_ms"]:.1f} |' for r in rows]
        report.write_text('\n'.join(lines) + '\n')
        print(f'Relatório: {report}', flush=True)

    def execute(self):
        try:
            for path in ['scripts/run-data-load-test.py', 'scripts/data-load-monitor.py', 'scripts/data-load-observe.py', 'tests/load/data-api.k6.js']:
                source = (ROOT / path).read_bytes()
                self.metadata.setdefault('sha256', {})[path] = hashlib.sha256(source).hexdigest()
                target = self.folder / 'sources' / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source)
            self.metadata['k6_version'] = subprocess.check_output(['docker', 'run', '--rm', IMAGE, 'version'], text=True, timeout=30).strip()
            self.metadata['generator_memory'] = pathlib.Path('/proc/meminfo').read_text()
            self.write('metadata.json', self.metadata)
            error_file = (self.folder / 'monitor.stderr.log').open('w')
            self.monitor = subprocess.Popen(self.ssh + ['sudo python3 -u -'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=error_file, text=True)
            self.monitor.stdin.write((self.folder / 'sources/scripts/data-load-monitor.py').read_text())
            self.monitor.stdin.close()
            for target in [self.monitor_loop, self.ready_loop]:
                thread = threading.Thread(target=target, daemon=True)
                thread.start()
                self.children.append(thread)
            print(f'Execução {self.id}; linha de base de 300 segundos.', flush=True)
            if not self.wait(300):
                return
            recent = [s for s in self.samples if s.get('received_at', 0) >= time.time()-60 and 'available_mib' in s]
            if len(recent) < 10:
                self.fail('Pré-condição não atendida: cobertura de monitoramento no último minuto')
                return
            if self.baseline_only:
                return
            self.phase = 'discovery'
            self.discover()
            if not self.browser_gate():
                return
            if not self.reason and self.generate('smoke'):
                self.generate('load')
        except KeyboardInterrupt:
            self.fail('Interrompido pelo operador')
        except Exception as error:
            self.fail(f'{type(error).__name__}: {error}')
        finally:
            self.stop_generator()
            if self.generator is not None or self.load_started is not None or (self.folder / 'k6-smoke.console.log').exists():
                self.phase = 'recovery'
                self.wait(300, ignore_failure=True)
            try:
                self.observe()
            except Exception as error:
                self.write('observe.json', {'error': type(error).__name__})
            self.stop.set()
            if self.monitor:
                self.monitor.terminate()
                try:
                    self.monitor.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.monitor.kill()
            for thread in self.children:
                thread.join(timeout=4)
            self.report()
        return


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--baseline-only', action='store_true')
    args = parser.parse_args()
    run = Run(args.baseline_only)
    run.execute()
    raise SystemExit(1 if run.reason else 0)


if __name__ == '__main__':
    main()
