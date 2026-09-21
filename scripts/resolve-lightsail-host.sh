#!/usr/bin/env bash

set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_dir="$(cd -- "$script_dir/.." && pwd)"
terraform_dir="$repo_dir/terraform"
host_cache="${LIGHTSAIL_HOST_CACHE:-$repo_dir/.local/lightsail-host}"

valid_host() {
  [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]]
}

if [[ -n "${LIGHTSAIL_HOST:-}" ]]; then
  valid_host "$LIGHTSAIL_HOST" || {
    echo "Erro: LIGHTSAIL_HOST contém um valor inválido." >&2
    exit 1
  }
  printf '%s\n' "$LIGHTSAIL_HOST"
  exit 0
fi

if host="$(tofu -chdir="$terraform_dir" output -raw lightsail_static_ip 2>/dev/null)" && valid_host "$host"; then
  mkdir -p "$(dirname -- "$host_cache")"
  temp_file="$(mktemp "${host_cache}.tmp.XXXXXX")"
  printf '%s\n' "$host" >"$temp_file"
  chmod 600 "$temp_file"
  mv -f -- "$temp_file" "$host_cache"
  printf '%s\n' "$host"
  exit 0
fi

if [[ -r "$host_cache" ]]; then
  host="$(sed -n '1p' "$host_cache")"
  if valid_host "$host"; then
    printf 'Aviso: usando o Lightsail registrado em %s; atualize com AWS quando possível.\n' "$host_cache" >&2
    printf '%s\n' "$host"
    exit 0
  fi
fi

echo "Erro: não foi possível resolver o Lightsail pelo OpenTofu e não há registro local válido." >&2
echo "Faça login na AWS uma vez, execute um comando que resolva o host e tente novamente." >&2
exit 1
