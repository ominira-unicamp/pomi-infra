import json
import os
import collections
import queue
import threading
import pathlib
import subprocess
import sys
import time


def command(args, timeout=4):
    return subprocess.check_output(args, timeout=timeout, text=True).strip()


def counters(path):
    result = {}
    for line in pathlib.Path(path).read_text().splitlines():
        parts = line.replace(":", "").split()
        if len(parts) >= 2 and parts[1].isdigit():
            result[parts[0]] = int(parts[1])
    return result


def postgres():
    config = json.loads(command(["docker", "inspect", "pomi-postgres-test"]))[0]
    env = dict(item.split("=", 1) for item in config["Config"]["Env"] if "=" in item)
    query = """BEGIN READ ONLY; SET LOCAL statement_timeout='2s';
SELECT json_build_object(
 'database', (SELECT row_to_json(s) FROM (SELECT numbackends, blks_read, blks_hit, temp_files, temp_bytes, deadlocks, stats_reset FROM pg_stat_database WHERE datname=current_database()) s),
 'activity', (SELECT coalesce(json_agg(s),'[]'::json) FROM (SELECT state,wait_event_type,wait_event,count(*) AS connections FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() GROUP BY 1,2,3) s),
 'active_imports', (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND state='active' AND query ~* '^\\s*(COPY|ALTER|CREATE|DROP|TRUNCATE)'),
 'active_writers', (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND state='active' AND query ~* '^\\s*(INSERT|UPDATE|DELETE|COPY|ALTER|CREATE|DROP|TRUNCATE)'),
 'longest_active_seconds', (SELECT coalesce(max(extract(epoch FROM now()-query_start)),0) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND state='active')
); COMMIT;"""
    output = command(["docker", "exec", "pomi-postgres-test", "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-U", env.get("POSTGRES_USER", "postgres"), "-d", env.get("POSTGRES_DB", "postgres"), "-c", query], 4)
    return json.loads(output)


class PostgresSampler:
    def __init__(self, collect=postgres, interval=15):
        self.collect = collect
        self.interval = interval
        self.results = queue.Queue(maxsize=1)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                result = {'postgres': self.collect()}
                result['concurrent_operation'] = bool(result['postgres'].get('active_imports', 0))
            except Exception as error:
                result = {'postgres_error': type(error).__name__}
            result['postgres_sample_time'] = time.time()
            if self.results.full():
                try:
                    self.results.get_nowait()
                except queue.Empty:
                    pass
            self.results.put_nowait(result)
            self.stop.wait(max(0, self.interval - (time.monotonic() - started)))

    def latest(self):
        try:
            return self.results.get_nowait()
        except queue.Empty:
            return {}


class MemoryRates:
    def __init__(self):
        self.history = collections.deque()

    def update(self, now, vm, pressure, page_size):
        totals = {line.split()[0]: int(line.split('total=')[1]) for line in pressure.splitlines()}
        current = (now, vm['pswpin'], vm['pswpout'], totals['some'], totals['full'])
        if self.history and (now <= self.history[-1][0] or any(current[i] < self.history[-1][i] for i in range(1, 5))):
            self.history.clear()
        self.history.append(current)
        while len(self.history) > 2 and now - self.history[1][0] >= 30:
            self.history.popleft()
        result = {'swap_in_mib_s': None, 'swap_out_mib_s': None, 'psi_some_pct': None, 'psi_full_pct': None, 'memory_window_seconds': None, 'page_size_bytes': page_size}
        if len(self.history) > 1:
            first = self.history[0]
            seconds = now - first[0]
            result.update(swap_in_mib_s=(current[1]-first[1])*page_size/1048576/seconds, swap_out_mib_s=(current[2]-first[2])*page_size/1048576/seconds, psi_some_pct=(current[3]-first[3])/1000000/seconds*100, psi_full_pct=(current[4]-first[4])/1000000/seconds*100, memory_window_seconds=seconds)
        return result


def main():
    rates = MemoryRates()
    previous_cpu = None
    database = PostgresSampler()
    while True:
        started = time.monotonic()
        try:
            info = json.loads(command(["docker", "inspect", "pomi-data-api-test"]))[0]
            mem = counters("/proc/meminfo")
            vm = counters("/proc/vmstat")
            cpu = [int(value) for value in pathlib.Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
            current_cpu = (sum(cpu), cpu[3] + cpu[4])
            usage = None
            if previous_cpu and current_cpu[0] > previous_cpu[0]:
                usage = 100 * (1 - (current_cpu[1] - previous_cpu[1]) / (current_cpu[0] - previous_cpu[0]))
            previous_cpu = current_cpu
            pid = info["State"]["Pid"]
            memory = None
            events = {}
            container_swap = None
            if pid:
                relative = next(line.split(":", 2)[2] for line in pathlib.Path(f"/proc/{pid}/cgroup").read_text().splitlines() if line.startswith("0::"))
                group = pathlib.Path("/sys/fs/cgroup") / relative.lstrip("/")
                stat = counters(group / "memory.stat")
                memory = max(0, int((group / "memory.current").read_text()) - stat.get("inactive_file", 0))
                events = counters(group / "memory.events")
                container_swap = int((group / "memory.swap.current").read_text())
            backup = subprocess.run(["systemctl", "is-active", "pomi-postgres-backup.service"], capture_output=True, text=True, timeout=2).stdout.strip()
            pressure = pathlib.Path("/proc/pressure/memory").read_text().strip()
            sample = {
                "time": time.time(), "image": info["Config"]["Image"], "image_id": info["Image"],
                "container_id": info["Id"], "restart_count": info["RestartCount"],
                "running": info["State"]["Running"], "health": info["State"].get("Health", {}).get("Status"),
                "memory_limit_bytes": info["HostConfig"]["Memory"], "started_at": info["State"]["StartedAt"],
                "available_mib": mem["MemAvailable"] / 1024, "total_mib": mem["MemTotal"] / 1024,
                "swap_used_pct": 100 * (mem["SwapTotal"] - mem["SwapFree"]) / mem["SwapTotal"] if mem["SwapTotal"] else 0,
                "swap_used_mib": (mem["SwapTotal"] - mem["SwapFree"]) / 1024,
                "data_mib": memory / 1048576 if memory is not None else None,
                "data_swap_mib": container_swap / 1048576 if container_swap is not None else None,
                "cpu_pct": usage, "host_oom_kill": vm.get("oom_kill", 0),
                "container_oom_kill": events.get("oom_kill", 0), "pswpin": vm.get("pswpin", 0), "pswpout": vm.get("pswpout", 0),
                "memory_pressure": pressure,
                "backup_active": backup == "active"
            }
            sample.update(rates.update(started, vm, pressure, os.sysconf("SC_PAGE_SIZE")))
            sample.update(database.latest())
            print(json.dumps(sample), flush=True)
        except Exception as error:
            print(json.dumps({"time": time.time(), "probe_error": type(error).__name__}), flush=True)
        if "--once" in sys.argv:
            database.stop.set()
            return
        time.sleep(max(0, 5 - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
