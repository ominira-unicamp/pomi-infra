#!/usr/bin/env python3

import argparse
import datetime
import fcntl
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys


ROOT = pathlib.Path('/opt/pomi')
STATE = ROOT / 'postgres-storage.json'
DATA = ROOT / 'postgres-data'
STAGING = pathlib.Path('/mnt/pomi-postgres-staging')
VOLUME = 'pomi-postgres-data'
POSTGRES = 'pomi-postgres-test'
TIMERS = ['pomi-postgres-backup.timer', 'pomi-media-cleanup.timer']
WRITERS = ['pomi-data-api-test', 'pomi-app-api-test', 'pomi-injection-test', 'pomi-notifier-test', 'pomi-keycloak-test', 'pomi-pict-rs-test']


def run(*args, capture=True, env=None):
    result = subprocess.run(args, text=True, capture_output=capture, check=True, env=env)
    return result.stdout.strip() if capture else ''


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read_state():
    require(STATE.exists(), 'Disco não preparado; execute prepare antes da reconciliação.')
    return json.loads(STATE.read_text())


def save(state):
    ROOT.mkdir(exist_ok=True)
    temporary = STATE.with_suffix('.tmp')
    temporary.write_text(json.dumps(state, indent=2) + '\n')
    temporary.chmod(0o600)
    temporary.replace(STATE)


def inspect(name):
    return json.loads(run('docker', 'inspect', name))[0]


def sql(query):
    return run('docker', 'exec', '--env', 'PGOPTIONS=-c default_transaction_read_only=off', POSTGRES, 'psql', '-X', '-v', 'ON_ERROR_STOP=1', '-U', 'pomi', '-d', 'pomi', '-At', '-c', query)


def identity():
    return sql('SELECT system_identifier FROM pg_control_system()')


def audit():
    return sql("SELECT format('SELECT %L, count(*) FROM %I.%I;', schemaname || '.' || tablename, schemaname, tablename) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema') ORDER BY schemaname, tablename")


def counts():
    queries = audit()
    return sql(queries) if queries else ''


def check(state, active=True):
    device = pathlib.Path('/dev/disk/by-uuid') / state['uuid']
    require(device.exists(), 'Dispositivo UUID ausente; PostgreSQL não pode iniciar.')
    require(run('blkid', '-s', 'TYPE', '-o', 'value', str(device)) == 'ext4', 'Filesystem divergente.')
    if active:
        require(state['phase'] == 'active', 'Migração incompleta; não executar deploy.')
        require(run('findmnt', '-n', '-o', 'UUID', '--mountpoint', str(DATA)) == state['uuid'], 'Montagem administrativa ausente ou divergente.')
        volume = json.loads(run('docker', 'volume', 'inspect', VOLUME))[0]
        require(volume['Options'] == {'type': 'ext4', 'device': str(device), 'o': 'rw,noatime'}, 'Opções do volume divergentes; não recriar automaticamente.')


def mount_staging(state):
    STAGING.mkdir(exist_ok=True)
    mounted = subprocess.run(['mountpoint', '-q', str(STAGING)]).returncode == 0
    if not mounted:
        run('mount', '-t', 'ext4', '-o', 'noatime', 'UUID=' + state['uuid'], str(STAGING))
    require(run('findmnt', '-n', '-o', 'UUID', '--mountpoint', str(STAGING)) == state['uuid'], 'Staging pertence a outro filesystem.')


def prepare(args):
    if STATE.exists():
        state = read_state()
        require(state['disk_name'] == args.disk_name, 'Disco diferente do estado persistido.')
        check(state, active=False)
        print(json.dumps(state))
        return
    device = pathlib.Path(args.device).resolve()
    require(device.is_block_device(), 'Dispositivo inválido.')
    require(run('lsblk', '-dn', '-o', 'TYPE', str(device)) == 'disk', 'Somente disco inteiro é aceito.')
    require(int(run('blockdev', '--getsize64', str(device))) == args.size_gb * 1024**3, 'Capacidade não corresponde ao disco aprovado.')
    require(len(run('lsblk', '-nr', '-o', 'NAME', str(device)).splitlines()) == 1, 'Disco possui partições.')
    require(not run('lsblk', '-nr', '-o', 'MOUNTPOINTS', str(device)).strip(), 'Disco está montado.')
    signatures = json.loads(run('wipefs', '--json', str(device)))['signatures']
    require(not signatures, 'Disco contém assinaturas; formatação recusada.')
    root_source = run('findmnt', '-n', '-o', 'SOURCE', '/')
    require(device.name not in run('lsblk', '-snr', '-o', 'NAME', root_source).splitlines(), 'Disco do sistema recusado.')
    run('mkfs.ext4', '-m', '1', '-L', 'pomi-postgres', str(device))
    run('udevadm', 'settle')
    state = {'phase': 'prepared', 'disk_name': args.disk_name, 'uuid': run('blkid', '-s', 'UUID', '-o', 'value', str(device)), 'size_gb': args.size_gb}
    save(state)
    mount_staging(state)
    (STAGING / '.pomi-postgres-disk').write_text(args.disk_name + '\n')
    print(json.dumps(state))


def environment():
    env = os.environ.copy()
    for line in (ROOT / 'secrets/postgres-backup.env').read_text().splitlines():
        if line and not line.startswith('#'):
            key, value = line.split('=', 1)
            env[key] = value
    return env


def backup(validate=False, database_only=False):
    env = environment()
    if database_only:
        env['POMI_MEDIA_ENABLED'] = 'false'
    output = run('/usr/local/sbin/pomi-postgres-backup', env=env)
    matches = re.findall(r's3://\S+', output)
    require(matches, 'Backup não publicou URI validada.')
    uri = matches[-1]
    print('BACKUP_VALIDADO', uri, flush=True)
    if validate:
        run('bash', '/usr/local/lib/pomi/validate-backup.sh', uri, env=env)
        print('RESTAURACAO_VALIDADA', flush=True)
    return uri


def archive_logs(name, archive):
    container = inspect(name)
    log = container.get('LogPath')
    if log:
        for source in pathlib.Path(log).parent.glob(pathlib.Path(log).name + '*'):
            shutil.copy2(source, archive / source.name)


def wait_healthy():
    import time
    for _ in range(60):
        container = inspect(POSTGRES)
        if container['State'].get('Health', {}).get('Status') == 'healthy':
            return
        time.sleep(2)
    raise RuntimeError('PostgreSQL não ficou saudável.')


def reconcile(state, migrating=False):
    check(state, active=False)
    require(state['phase'] == 'active' or (migrating and state['phase'] == 'cutover'), 'Execute migrate antes de reconcile.')
    line = f"UUID={state['uuid']} {DATA} ext4 defaults,noatime,nofail,x-systemd.device-timeout=10s 0 2"
    fstab = pathlib.Path('/etc/fstab')
    lines = fstab.read_text().splitlines()
    conflicting = [s for s in lines if s.strip() and not s.lstrip().startswith('#') and len(s.split()) > 1 and s.split()[1] == str(DATA) and s != line]
    require(not conflicting, 'fstab possui montagem conflitante.')
    if line not in lines:
        fstab.write_text('\n'.join(lines + [line]) + '\n')
        run('systemctl', 'daemon-reload')
    DATA.mkdir(exist_ok=True)
    if subprocess.run(['mountpoint', '-q', str(DATA)]).returncode:
        require(not any(DATA.iterdir()), 'Diretório não vazio; montagem recusada.')
        run('mount', str(DATA))
    require(run('findmnt', '-n', '-o', 'UUID', '--mountpoint', str(DATA)) == state['uuid'], 'UUID montado divergente.')
    result = subprocess.run(['docker', 'volume', 'inspect', VOLUME], capture_output=True)
    if result.returncode:
        run('docker', 'volume', 'create', '--driver', 'local', '--opt', 'type=ext4', '--opt', 'device=/dev/disk/by-uuid/' + state['uuid'], '--opt', 'o=rw,noatime', VOLUME)
    check(dict(state, phase='active'))


def migrate():
    state = read_state()
    require(state['phase'] == 'prepared', 'Migração já iniciada; consulte o estado e o rollback.')
    check(state, active=False)
    pg = inspect(POSTGRES)
    require(pg['State'].get('Health', {}).get('Status') == 'healthy', 'Banco não saudável.')
    require(pg['Mounts'][0]['Source'] == str(DATA), 'Origem PostgreSQL inesperada.')
    require(sql("SELECT count(*) FROM pg_tablespace WHERE pg_tablespace_location(oid) <> ''") == '0', 'Tablespaces externos não suportados.')
    require(sql('SHOW data_directory') == '/var/lib/postgresql/18/docker', 'PGDATA inesperado.')
    state['initial_backup'] = backup(validate=True)
    state['running'] = [n for n in WRITERS if inspect(n)['State']['Running']]
    state['timers'] = [t for t in TIMERS if subprocess.run(['systemctl', 'is-active', '--quiet', t]).returncode == 0]
    state['image'] = pg['Image']
    state['cluster_id'] = identity()
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    state['original'] = str(ROOT / ('postgres-data-before-dedicated-' + stamp))
    archive = ROOT / 'log-archives' / ('postgres-storage-' + stamp)
    archive.mkdir(parents=True, mode=0o700)
    state['archive'] = str(archive)
    shutil.copy2(ROOT / 'compose/pomi.yaml', archive / 'pomi-before.yaml')
    shutil.copy2(ROOT / 'caddy/sites/pomi.caddy', archive / 'pomi-before.caddy')
    state['phase'] = 'quiescing'
    save(state)
    for timer in TIMERS:
        run('systemctl', 'stop', timer)
    for service in ['pomi-postgres-backup.service', 'pomi-media-cleanup.service']:
        require(subprocess.run(['systemctl', 'is-active', '--quiet', service]).returncode != 0, 'Job em execução; retome pelo procedimento de recuperação.')
    site = ROOT / 'caddy/sites/pomi.caddy'
    hosts = re.findall(r'^([^\s#{}]+)\s*\{', site.read_text(), re.MULTILINE)
    require(hosts, 'Hostnames Caddy não encontrados.')
    site.write_text('\n'.join(h + ' {\n respond "Manutencao do PostgreSQL" 503\n}\n' for h in hosts))
    run('docker', 'exec', 'pomi-caddy', 'caddy', 'reload', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile')
    for name in state['running']:
        run('docker', 'stop', '--time', '60', name)
    sql('ALTER SYSTEM SET default_transaction_read_only = on')
    sql('SELECT pg_reload_conf()')
    sql('SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND backend_type = \'client backend\'')
    state['counts'] = counts()
    state['final_backup'] = backup(database_only=True)
    state['phase'] = 'copying'
    save(state)
    run('docker', 'stop', '--time', '120', POSTGRES)
    require(inspect(POSTGRES)['State']['ExitCode'] == 0, 'PostgreSQL não encerrou de forma limpa.')
    archive_logs(POSTGRES, archive)
    mount_staging(state)
    size = int(run('du', '-sxB1', str(DATA)).split()[0])
    require(shutil.disk_usage(STAGING).free > size * 2, 'Disco sem margem de 100% sobre os dados atuais.')
    run('rsync', '-aHAX', '--numeric-ids', str(DATA) + '/', str(STAGING) + '/')
    differences = run('rsync', '-naci', '--delete', '--exclude=lost+found', '--exclude=.pomi-postgres-disk', str(DATA) + '/', str(STAGING) + '/')
    require(not differences, 'Cópia difere da origem; não fazer cutover.')
    run('sync')
    run('umount', str(STAGING))
    DATA.rename(state['original'])
    state['phase'] = 'cutover'
    state['writers_released'] = False
    save(state)
    reconcile(state, migrating=True)
    shutil.copy2('/usr/local/lib/pomi/pomi-dedicated.yaml', ROOT / 'compose/pomi.yaml')
    run('docker', 'compose', '--env-file', str(ROOT / 'planner-test/images.env'), '--file', str(ROOT / 'compose/pomi.yaml'), 'up', '--detach', '--no-deps', '--pull', 'never', 'postgres')
    wait_healthy()
    require(inspect(POSTGRES)['Image'] == state['image'], 'Imagem PostgreSQL alterada.')
    require(identity() == state['cluster_id'], 'Identificador do cluster alterado.')
    require(counts() == state['counts'], 'Contagens alteradas.')
    state['post_migration_backup'] = backup(validate=True, database_only=True)
    state['phase'] = 'active'
    save(state)
    print('MIGRACAO_VALIDADA: banco permanece somente leitura; execute release após revisar.', flush=True)


def release():
    state = read_state()
    check(state)
    require(identity() == state['cluster_id'], 'Identificador do cluster alterado.')
    if not state.get('writers_released'):
        require(counts() == state['counts'], 'Contagens alteradas antes da liberação.')
    sql('ALTER SYSTEM RESET default_transaction_read_only')
    sql('SELECT pg_reload_conf()')
    state['writers_released'] = True
    save(state)
    for name in state['running']:
        run('docker', 'start', name)
    shutil.copy2(pathlib.Path(state['archive']) / 'pomi-before.caddy', ROOT / 'caddy/sites/pomi.caddy')
    run('docker', 'exec', 'pomi-caddy', 'caddy', 'reload', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile')
    for timer in state['timers']:
        run('systemctl', 'start', timer)
    print('SERVICOS_LIBERADOS', flush=True)


def monitor(state):
    check(state)
    disk = os.statvfs(DATA)
    used = 100 * (disk.f_blocks - disk.f_bfree) / disk.f_blocks
    inodes = 100 * (disk.f_files - disk.f_ffree) / disk.f_files
    maximum = max(used, inodes)
    level = 'critical' if maximum >= 85 else 'warning' if maximum >= 70 else 'ok'
    print(json.dumps({'postgres_storage': level, 'used_percent': round(used, 2), 'inode_percent': round(inodes, 2)}))
    return 2 if level == 'critical' else 1 if level == 'warning' else 0


def rollback():
    state = read_state()
    require(state['phase'] in ['quiescing', 'copying', 'cutover', 'active'], 'Cutover ainda não iniciado ou rollback já concluído.')
    subprocess.run(['systemctl', 'stop', 'pomi-postgres-storage-monitor.timer'], check=False)
    for timer in TIMERS:
        run('systemctl', 'stop', timer)
    for name in WRITERS:
        if inspect(name)['State']['Running']:
            run('docker', 'stop', '--time', '60', name)
    current = inspect(POSTGRES)
    if current['State']['Running']:
        run('docker', 'stop', '--time', '120', POSTGRES)
    require(inspect(POSTGRES)['State']['ExitCode'] == 0, 'Banco não encerrou limpo; recuperação manual necessária.')
    archive = pathlib.Path(state['archive'])
    rollback_logs = archive / 'rollback-logs'
    rollback_logs.mkdir(exist_ok=True, mode=0o700)
    archive_logs(POSTGRES, rollback_logs)
    original = pathlib.Path(state['original'])
    if original.exists():
        if state.get('writers_released'):
            require(subprocess.run(['mountpoint', '-q', str(DATA)]).returncode == 0, 'Disco precisa estar disponível para preservar novas escritas.')
            run('rsync', '-aHAX', '--numeric-ids', '--delete', '--exclude=lost+found', '--exclude=.pomi-postgres-disk', str(DATA) + '/', str(original) + '/')
            require(not run('rsync', '-naci', '--delete', '--exclude=lost+found', '--exclude=.pomi-postgres-disk', str(DATA) + '/', str(original) + '/'), 'Cópia de rollback divergente.')
        run('docker', 'rm', POSTGRES)
        if subprocess.run(['mountpoint', '-q', str(DATA)]).returncode == 0:
            run('umount', str(DATA))
        if DATA.exists():
            DATA.rmdir()
        original.rename(DATA)
    else:
        run('docker', 'rm', POSTGRES)
    fstab = pathlib.Path('/etc/fstab')
    lines = [s for s in fstab.read_text().splitlines() if not (s.startswith('UUID=' + state['uuid'] + ' ') and str(DATA) in s)]
    fstab.write_text('\n'.join(lines) + '\n')
    run('systemctl', 'daemon-reload')
    shutil.copy2(archive / 'pomi-before.yaml', ROOT / 'compose/pomi.yaml')
    run('docker', 'compose', '--env-file', str(ROOT / 'planner-test/images.env'), '--file', str(ROOT / 'compose/pomi.yaml'), 'up', '--detach', '--no-deps', '--pull', 'never', 'postgres')
    wait_healthy()
    require(identity() == state['cluster_id'], 'Cluster de rollback divergente.')
    sql('ALTER SYSTEM RESET default_transaction_read_only')
    sql('SELECT pg_reload_conf()')
    for name in state['running']:
        run('docker', 'start', name)
    shutil.copy2(archive / 'pomi-before.caddy', ROOT / 'caddy/sites/pomi.caddy')
    run('docker', 'exec', 'pomi-caddy', 'caddy', 'reload', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile')
    for timer in state['timers']:
        run('systemctl', 'start', timer)
    state['phase'] = 'rolled_back'
    save(state)
    print('ROLLBACK_CONCLUIDO: deploys dedicados permanecem bloqueados.', flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['prepare', 'check', 'reconcile', 'migrate', 'release', 'monitor', 'rollback'])
    parser.add_argument('--device')
    parser.add_argument('--disk-name')
    parser.add_argument('--size-gb', type=int, default=8)
    args = parser.parse_args()
    lock = open('/run/lock/pomi-postgres-storage.lock', 'a')
    fcntl.flock(lock, (fcntl.LOCK_SH if args.action in ['check', 'monitor'] else fcntl.LOCK_EX) | fcntl.LOCK_NB)
    if args.action == 'prepare':
        require(args.device and args.disk_name, 'Informe --device e --disk-name.')
        prepare(args)
    elif args.action == 'migrate':
        migrate()
    elif args.action == 'release':
        release()
    elif args.action == 'rollback':
        rollback()
    elif args.action == 'monitor':
        return monitor(read_state())
    else:
        state = read_state()
        reconcile(state) if args.action == 'reconcile' else check(state)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (RuntimeError, subprocess.CalledProcessError, BlockingIOError) as error:
        print(str(error), file=sys.stderr)
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            print(error.stderr[-2000:], file=sys.stderr)
        sys.exit(1)
