#!/usr/bin/env bash

set -euo pipefail

command -v aws >/dev/null 2>&1 || {
  echo "Erro: 'aws' não está instalado." >&2
  exit 1
}

aws_region="${AWS_REGION:-$(aws configure get region 2>/dev/null || true)}"
aws_region="${aws_region:-sa-east-1}"
parameter_name="${POMI_KEYCLOAK_SMTP_PASSWORD_PARAMETER_NAME:-/pomi/planner/test/keycloak-smtp-password}"

if aws ssm get-parameter \
  --region "$aws_region" \
  --name "$parameter_name" \
  --query Parameter.Name \
  --output text >/dev/null 2>&1; then
  read -r -p "O parâmetro $parameter_name já existe. Substituir? [s/N] " overwrite
  case "$overwrite" in
    s|S|sim|SIM) ;;
    *)
      echo "Nenhuma alteração realizada."
      exit 0
      ;;
  esac
fi

umask 077
secret_file="$(mktemp "${TMPDIR:-/tmp}/pomi-keycloak-smtp.XXXXXX")"
trap 'rm -f "$secret_file"' EXIT

read -r -s -p "Senha SMTP de accounts@ominira.dev: " smtp_password
printf '\n'
if [[ -z "$smtp_password" ]]; then
  echo "A senha não pode ficar vazia." >&2
  exit 1
fi

printf '%s' "$smtp_password" > "$secret_file"
unset smtp_password

aws ssm put-parameter \
  --region "$aws_region" \
  --name "$parameter_name" \
  --description "Senha SMTP do Keycloak do planejador POMI" \
  --type SecureString \
  --tier Standard \
  --value "file://$secret_file" \
  --overwrite >/dev/null

echo "Senha SMTP do Keycloak gravada em $parameter_name."
