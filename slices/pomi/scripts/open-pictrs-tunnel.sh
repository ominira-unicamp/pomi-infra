#!/usr/bin/env bash

set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_dir="$(cd -- "$script_dir/../../.." && pwd)"
ssh_key="${SSH_KEY_PATH:-$repo_dir/.local/pomi-lightsail}"
known_hosts_file="$repo_dir/.local/known_hosts"

command -v ssh >/dev/null 2>&1 || {
  echo "Erro: 'ssh' não está instalado." >&2
  exit 1
}

[[ -f "$ssh_key" ]] || {
  echo "Erro: chave SSH não encontrada em $ssh_key." >&2
  exit 1
}

local_port="${POMI_PICTRS_LOCAL_PORT:-8081}"
[[ "$local_port" =~ ^[1-9][0-9]*$ && "$local_port" -le 65535 ]] || {
  echo "Erro: POMI_PICTRS_LOCAL_PORT deve estar entre 1 e 65535." >&2
  exit 1
}

lightsail_ip="$($repo_dir/scripts/resolve-lightsail-host.sh)"
ssh_options=(
  -i "$ssh_key"
  -o StrictHostKeyChecking=accept-new
  -o UserKnownHostsFile="$known_hosts_file"
  -o ConnectTimeout=10
  -o ExitOnForwardFailure=yes
  -o ServerAliveInterval=30
  -o ServerAliveCountMax=3
)

pictrs_ip="$(
  ssh "${ssh_options[@]}" "ubuntu@$lightsail_ip" \
    "sudo docker inspect --format '{{if .State.Running}}{{with index .NetworkSettings.Networks \"pomi-test-media\"}}{{.IPAddress}}{{end}}{{end}}' pomi-pict-rs-test"
)"

[[ -n "$pictrs_ip" ]] || {
  echo "Erro: o contêiner pomi-pict-rs-test não está em execução na rede de mídia." >&2
  exit 1
}

printf 'Túnel aberto: http://127.0.0.1:%s para o pict-rs privado\n' "$local_port"
printf 'Mantenha este terminal aberto; pressione Ctrl+C para encerrar.\n'

exec ssh "${ssh_options[@]}" \
  -N \
  -L "127.0.0.1:${local_port}:${pictrs_ip}:8080" \
  "ubuntu@$lightsail_ip"
