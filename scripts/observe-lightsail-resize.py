import argparse
import datetime
import json
import os
import pathlib
import subprocess
import time


def sample():
    memory = {}
    for line in pathlib.Path('/proc/meminfo').read_text().splitlines():
        key, value = line.split(':', 1)
        memory[key] = int(value.split()[0])
    counters = dict(line.split() for line in pathlib.Path('/proc/vmstat').read_text().splitlines())
    disks = {}
    for mount in ['/', '/opt/pomi/postgres-data']:
        value = os.statvfs(mount)
        disks[mount] = {
            'total_bytes': value.f_blocks * value.f_frsize,
            'available_bytes': value.f_bavail * value.f_frsize,
        }
    result = subprocess.run(
        ['docker', 'ps', '--all', '--format', '{{json .}}'],
        capture_output=True,
        text=True,
        timeout=20,
    )
    containers = []
    for line in result.stdout.splitlines():
        entry = json.loads(line)
        if entry['Names'].startswith('pomi-'):
            containers.append({key: entry[key] for key in ['Names', 'State', 'Status']})
    return {
        'timestamp': datetime.datetime.now(datetime.timezone.utc).isoformat(),
        'memory_kib': {key: memory[key] for key in ['MemTotal', 'MemAvailable', 'SwapTotal', 'SwapFree']},
        'load_average': os.getloadavg(),
        'oom_kills': int(counters.get('oom_kill', 0)),
        'swap_pages': {key: int(counters.get(key, 0)) for key in ['pswpin', 'pswpout']},
        'disks': disks,
        'docker_ok': result.returncode == 0,
        'containers': containers,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--duration-seconds', type=int, default=86400)
    parser.add_argument('--interval-seconds', type=int, default=300)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    if args.duration_seconds <= 0 or args.interval_seconds <= 0:
        parser.error('Duracao e intervalo devem ser positivos.')
    deadline = time.monotonic() + args.duration_seconds
    while True:
        try:
            entry = sample()
        except Exception as error:
            entry = {'timestamp': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'error': type(error).__name__}
        print(json.dumps(entry), flush=True)
        remaining = deadline - time.monotonic()
        if args.once or remaining <= 0:
            break
        time.sleep(min(args.interval_seconds, remaining))


if __name__ == '__main__':
    main()
