import base64
import json
import re
import subprocess
import sys
import urllib.request


def main():
    run_id, start, end = sys.argv[1:]
    if not re.fullmatch(r'[0-9TZ]+', run_id):
        raise ValueError('Invalid run identifier')
    info = json.loads(subprocess.check_output(['docker', 'inspect', 'pomi-openobserve']))[0]
    env = dict(item.split('=', 1) for item in info['Config']['Env'] if '=' in item)
    auth = base64.b64encode((env['ZO_ROOT_USER_EMAIL'] + ':' + env['ZO_ROOT_USER_PASSWORD']).encode()).decode()
    queries = [
        ('traces', 'routes', 'SELECT http_route, count(*) AS requests, max(duration) AS max_duration_us FROM "default" WHERE service_name=\'pomi-data\' AND span_kind=\'2\' AND http_user_agent=\'PomiLoadTest/' + run_id + '\' GROUP BY http_route ORDER BY requests DESC LIMIT 30'),
        ('traces', 'slow_traces', 'SELECT trace_id, http_route, http_target, duration FROM "default" WHERE service_name=\'pomi-data\' AND span_kind=\'2\' AND http_user_agent=\'PomiLoadTest/' + run_id + '\' ORDER BY duration DESC LIMIT 10'),
        ('logs', 'events', 'SELECT event, count(*) AS occurrences FROM "pomi_container_logs" WHERE container_name=\'pomi-data-api-test\' GROUP BY event ORDER BY occurrences DESC LIMIT 20'),
    ]
    results = {}
    for kind, name, sql in queries:
        payload = {'query': {'sql': sql, 'start_time': int(float(start) * 1000000), 'end_time': int(float(end) * 1000000), 'size': 30}, 'search_type': 'ui'}
        request = urllib.request.Request('http://127.0.0.1:5080/api/default/_search?type=' + kind, data=json.dumps(payload).encode(), headers={'Authorization': 'Basic ' + auth, 'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                result = json.load(response)
            results[name] = {'hits': result.get('hits', []), 'took': result.get('took'), 'scan_size': result.get('scan_size')}
        except Exception as error:
            results[name] = {'error': type(error).__name__}
    trace_ids = [hit['trace_id'] for hit in results.get('slow_traces', {}).get('hits', []) if re.fullmatch(r'[0-9a-f]{32}', hit.get('trace_id', ''))]
    if trace_ids:
        selected = ','.join("'" + value + "'" for value in trace_ids)
        sql = 'SELECT operation_name, count(*) AS spans, max(duration) AS max_duration_us FROM "default" WHERE trace_id IN (' + selected + ') AND db_system_name IS NOT NULL GROUP BY operation_name ORDER BY max_duration_us DESC LIMIT 20'
        payload = {'query': {'sql': sql, 'start_time': int(float(start) * 1000000), 'end_time': int(float(end) * 1000000), 'size': 20}, 'search_type': 'ui'}
        request = urllib.request.Request('http://127.0.0.1:5080/api/default/_search?type=traces', data=json.dumps(payload).encode(), headers={'Authorization': 'Basic ' + auth, 'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                result = json.load(response)
            results['slow_trace_database_spans'] = {'hits': result.get('hits', []), 'took': result.get('took')}
        except Exception as error:
            results['slow_trace_database_spans'] = {'error': type(error).__name__}
    print(json.dumps(results))


if __name__ == '__main__':
    main()
