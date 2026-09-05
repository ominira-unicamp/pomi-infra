#!/bin/sh
set -eu

dashboard_dir=${1:?Informe o diretório dos dashboards.}
openobserve_env=/opt/pomi/secrets/openobserve.env
base_url=http://127.0.0.1:5080/api/default
folder=default

test -r "$openobserve_env"
test -d "$dashboard_dir"
command -v curl >/dev/null
command -v jq >/dev/null

set -a
. "$openobserve_env"
set +a

auth_file=$(mktemp)
trap 'rm -f "$auth_file"' EXIT HUP INT TERM
umask 077
escaped_email=$(printf '%s' "$ZO_ROOT_USER_EMAIL" | sed 's/\\/\\\\/g; s/"/\\"/g')
escaped_password=$(printf '%s' "$ZO_ROOT_USER_PASSWORD" | sed 's/\\/\\\\/g; s/"/\\"/g')
printf 'user = "%s:%s"\n' "$escaped_email" "$escaped_password" > "$auth_file"

request() {
  curl --fail --silent --show-error --config "$auth_file" "$@"
}

find_dashboard_id() {
  title=$1
  request "$base_url/dashboards?folder=$folder" |
    jq -r --arg title "$title" '[.dashboards[] | select(.title == $title) | .dashboard_id] | if length == 1 then .[0] elif length == 0 then empty else error("Há dashboards duplicados com o título: " + $title) end'
}

find_legacy_empty_dashboard_id() {
  request "$base_url/dashboards?folder=$folder" |
    jq -r '[.dashboards[] | select(.title == "Dashboard" and (((.v3.tabs // .tabs // [])[0].panels // []) | length == 0)) | .dashboard_id] | if length == 1 then .[0] elif length == 0 then empty else error("Há dashboards vazios legados duplicados") end'
}

update_dashboard() {
  dashboard_id=$1
  dashboard_file=$2
  attempt=1

  while test "$attempt" -le 2; do
    current=$(request "$base_url/dashboards/$dashboard_id?folder=$folder")
    hash=$(printf '%s' "$current" | jq -er '.hash')
    current_dashboard=$(printf '%s' "$current" | jq -c '(.v5 // .v4 // .v3 // .v2 // .v1) | walk(if type == "number" then (tostring | tonumber) elif type == "object" then with_entries(select(.value != null)) else . end) | del(.dashboardId, .created, .owner)')
    desired_dashboard=$(jq -c 'walk(if type == "number" then (tostring | tonumber) elif type == "object" then with_entries(select(.value != null)) else . end) | del(.dashboardId, .created, .owner)' "$dashboard_file")

    if jq -en --argjson current "$current_dashboard" --argjson desired "$desired_dashboard" '$current == $desired' >/dev/null; then
      return 2
    fi

    response=$(curl --silent --show-error --config "$auth_file" \
      -o /tmp/openobserve-dashboard-response.$$ \
      -w '%{http_code}' \
      -X PUT \
      -H 'Content-Type: application/json' \
      "$base_url/dashboards/$dashboard_id?folder=$folder&hash=$hash" \
      --data-binary "@$dashboard_file")

    if test "$response" -ge 200 && test "$response" -lt 300; then
      rm -f /tmp/openobserve-dashboard-response.$$ /tmp/openobserve-dashboard-error.$$
      return 0
    fi

    if test "$response" = 409; then
      attempt=$((attempt + 1))
      continue
    fi

    cat /tmp/openobserve-dashboard-response.$$ >&2
    rm -f /tmp/openobserve-dashboard-response.$$
    return 1
  done

  rm -f /tmp/openobserve-dashboard-response.$$
  echo "Não foi possível atualizar o dashboard por conflito concorrente." >&2
  return 1
}

for dashboard_file in "$dashboard_dir"/*.json; do
  test -f "$dashboard_file" || continue
  title=$(jq -er '.title | strings | select(length > 0)' "$dashboard_file")
  dashboard_id=$(find_dashboard_id "$title")

  if test -z "$dashboard_id" && test "$title" = 'POMI — Visão geral'; then
    dashboard_id=$(find_legacy_empty_dashboard_id)
  fi

  if test -n "$dashboard_id"; then
    if update_dashboard "$dashboard_id" "$dashboard_file"; then
      printf 'updated %s\n' "$title"
    else
      status=$?
      if test "$status" -eq 2; then
        printf 'unchanged %s\n' "$title"
      else
        exit "$status"
      fi
    fi
  else
    request -X POST -H 'Content-Type: application/json' \
      "$base_url/dashboards?folder=$folder" \
      --data-binary "@$dashboard_file" >/dev/null
    printf 'created %s\n' "$title"
  fi
done
