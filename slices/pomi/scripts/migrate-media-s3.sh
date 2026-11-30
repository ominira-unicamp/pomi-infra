#!/usr/bin/env bash
set -euo pipefail

pomi_root="${POMI_ROOT:-/opt/pomi}"
runtime_dir="$pomi_root/planner-test"
media_dir="$pomi_root/pict-rs"
backup_dir="$pomi_root/backups"
image='asonix/pictrs:0.5.24@sha256:7c1cada5566fe729c2bd3c2e2c246d3ac031d95268edeed6670a70861d905e83'

[[ "$EUID" -eq 0 ]] || { echo 'Execute como root no host POMI.' >&2; exit 1; }
[[ -f "$runtime_dir/pict-rs-s3.env" && -d "$media_dir/sled-repo" ]] || {
  echo 'Execute reconcile para instalar a configuração S3; o repositório existente é obrigatório.' >&2
  exit 1
}
bucket="$(sed -n 's/^PICTRS__STORE__BUCKET_NAME=//p' "$runtime_dir/pict-rs-s3.env")"
[[ -n "$bucket" ]] || exit 1
if [[ -f "$media_dir/s3-bucket" ]]; then
  [[ "$(cat "$media_dir/s3-bucket")" == "$bucket" ]] || {
    echo 'O repositório já está associado a outro bucket.' >&2
    exit 1
  }
  echo 'Migração já concluída para este bucket.'
  exit 0
fi
mkdir -p "$backup_dir"
chmod 0700 "$backup_dir"
exec 9>"$backup_dir/backup.lock"
flock --nonblock 9 || { echo 'Backup ou limpeza em execução.' >&2; exit 1; }
[[ -d "$media_dir/files" ]] || { echo 'Arquivos de origem ausentes.' >&2; exit 1; }
docker stop --time 40 pomi-app-api-test pomi-pict-rs-test >/dev/null
snapshot="$backup_dir/media-before-s3-$(date --utc +%Y%m%dT%H%M%SZ).tar.gz"
tar --create --gzip --file "$snapshot" --directory "$media_dir" sled-repo files
chmod 0600 "$snapshot"
docker run --rm --user 991:991 \
  --env-file "$runtime_dir/pict-rs-s3.env" \
  --volume "$media_dir:/mnt" --entrypoint /bin/sh "$image" -ec '
  exec pict-rs migrate-store filesystem -p /mnt/files object-storage \
    --use-path-style -e "$PICTRS__STORE__ENDPOINT" \
    -b "$PICTRS__STORE__BUCKET_NAME" -r "$PICTRS__STORE__REGION" \
    -a "$PICTRS__STORE__ACCESS_KEY" -s "$PICTRS__STORE__SECRET_KEY" \
    sled -p /mnt/sled-repo
  '
printf '%s\n' "$bucket" >"$media_dir/s3-bucket"
chmod 0600 "$media_dir/s3-bucket"
echo "Migração concluída. Backup local anterior: $snapshot"
echo 'Os serviços permanecem parados. Aplique o deploy da App API com o Compose S3 e valide as imagens.'
