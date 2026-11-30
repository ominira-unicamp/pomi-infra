#!/usr/bin/env bash

set -euo pipefail

if [[ $# -ne 1 || "$1" != s3://* || ( "$1" != *.dump && "$1" != */manifest.json ) ]]; then
  echo "Uso: $0 s3://bucket/chave.dump | s3://bucket/prefixo/manifest.json" >&2
  exit 1
fi

for command_name in aws docker mktemp python3 tar; do
  command -v "$command_name" >/dev/null 2>&1 || {
    echo "Erro: '$command_name' não está instalado." >&2
    exit 1
  }
done

backup_uri="$1"
temporary_dir="$(mktemp -d)"
container_name="pomi-backup-validation-$$"

cleanup() {
  docker rm --force --volumes "$container_name" >/dev/null 2>&1 || true
  rm -rf "$temporary_dir"
}
trap cleanup EXIT

if [[ "$backup_uri" == */manifest.json ]]; then
  snapshot_prefix="${backup_uri%/manifest.json}"
  aws s3 cp --no-progress "$backup_uri" "$temporary_dir/manifest.json"
  aws s3 cp --no-progress "$snapshot_prefix/postgres.dump" "$temporary_dir/backup.dump"
  aws s3 cp --no-progress "$snapshot_prefix/pict-rs.tar.gz" "$temporary_dir/pict-rs.tar.gz"
  snapshot_version="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' "$temporary_dir/manifest.json")"
  if [[ "$snapshot_version" == 2 ]]; then
    aws s3 cp --no-progress "$snapshot_prefix/media-objects.json" "$temporary_dir/media-objects.json"
    snapshot_bucket="${snapshot_prefix#s3://}"
    snapshot_bucket="${snapshot_bucket%%/*}"
    snapshot_key="${snapshot_prefix#s3://$snapshot_bucket/}/media/"
    aws s3api list-objects-v2 --bucket "$snapshot_bucket" --prefix "$snapshot_key" \
      --query 'Contents[].{Key:Key,Size:Size}' --output json >"$temporary_dir/media-snapshot.json"
    printf '%s' "$snapshot_key" >"$temporary_dir/media-prefix"
  fi
  python3 - "$temporary_dir" <<'PY'
import hashlib
import json
import pathlib
import sys
import tarfile

root = pathlib.Path(sys.argv[1])
manifest = json.loads((root / "manifest.json").read_text())
if manifest.get("version") not in {1, 2}:
    raise SystemExit("Versão de manifesto inválida")
for key, filename in (("postgres", "backup.dump"), ("pictRs", "pict-rs.tar.gz")):
    source = root / filename
    digest = hashlib.file_digest(source.open("rb"), "sha256").hexdigest()
    if digest != manifest[key]["sha256"]:
        raise SystemExit(f"Checksum inválido: {filename}")
if manifest["version"] == 2:
    store = manifest["store"]
    if store.get("type") != "object_storage" or store.get("prefix") != "media/" or store.get("inventory") != "media-objects.json":
        raise SystemExit("Armazenamento de mídia inválido")
    inventory = root / "media-objects.json"
    if hashlib.file_digest(inventory.open("rb"), "sha256").hexdigest() != store["sha256"]:
        raise SystemExit("Checksum inválido do inventário S3")
    prefix = (root / "media-prefix").read_text()
    expected = {item["Key"]: item["Size"] for item in (json.loads(inventory.read_text()) or [])}
    actual = {item["Key"][len(prefix):]: item["Size"] for item in (json.loads((root / "media-snapshot.json").read_text()) or [])}
    if expected != actual:
        raise SystemExit("Objetos S3 divergentes do inventário")
with tarfile.open(root / "pict-rs.tar.gz", "r:gz") as archive:
    for member in archive.getmembers():
        parts = pathlib.PurePosixPath(member.name).parts
        if not parts or parts[0] not in {"sled-repo", "files"} or ".." in parts:
            raise SystemExit("Caminho inválido no arquivo do pict-rs")
        if not (member.isfile() or member.isdir()):
            raise SystemExit("Entrada inválida no arquivo do pict-rs")
PY
  tar --list --gzip --file "$temporary_dir/pict-rs.tar.gz" >/dev/null
  mkdir "$temporary_dir/pict-rs"
  tar --extract --gzip --file "$temporary_dir/pict-rs.tar.gz" \
    --directory "$temporary_dir/pict-rs"
  [[ -d "$temporary_dir/pict-rs/sled-repo" && ( "$snapshot_version" == 2 || -d "$temporary_dir/pict-rs/files" ) ]] || {
    echo "O backup não contém os diretórios esperados do pict-rs." >&2
    exit 1
  }
else
  aws s3 cp --no-progress "$backup_uri" "$temporary_dir/backup.dump"
fi
docker run --rm \
  --volume "$temporary_dir:/backup:ro" \
  postgres:18-alpine \
  pg_restore --list /backup/backup.dump >/dev/null

docker run \
  --detach \
  --name "$container_name" \
  --memory 256m --memory-swap 256m --cpus 0.5 \
  --env POSTGRES_PASSWORD=validation \
  postgres:18-alpine >/dev/null

for attempt in {1..24}; do
  if [[ "$(docker exec "$container_name" cat /proc/1/comm 2>/dev/null || true)" == postgres ]] &&
    docker exec "$container_name" pg_isready -U postgres >/dev/null 2>&1; then
    break
  fi
  [[ "$attempt" == 24 ]] && {
    docker logs "$container_name" >&2
    exit 1
  }
  sleep 2
done

docker cp "$temporary_dir/backup.dump" "$container_name:/tmp/backup.dump"
docker exec "$container_name" \
  pg_restore --exit-on-error --no-owner --no-privileges -U postgres -d postgres /tmp/backup.dump

echo "Backup restaurado com sucesso em PostgreSQL temporário."
if [[ "$backup_uri" == */manifest.json ]]; then
  echo "Repositório do pict-rs validado estruturalmente; no formato S3, objetos conferidos por chave e tamanho. Leituras de imagens exigem ensaio de restauração completo."
fi
