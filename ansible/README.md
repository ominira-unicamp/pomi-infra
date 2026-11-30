# Ansible

O Ansible reconcilia o host Lightsail sem recriá-lo. Ele é executado no computador do operador; somente o Docker e os arquivos operacionais residem no host remoto.

## Preparação

```bash
cd ansible
ansible-galaxy collection install -r requirements.yml
export LIGHTSAIL_HOST="$(tofu -chdir=../terraform output -raw lightsail_static_ip)" # state homolog inicializado
export ANSIBLE_PRIVATE_KEY_FILE=../.local/pomi-lightsail
```

## Reconciliação do host e Caddy

```bash
ansible-playbook playbooks/reconcile-host.yml --check --diff
ansible-playbook playbooks/reconcile-host.yml
```

As roles `pomi` e `host` descrevem o estado da plataforma: arquivos de ambiente,
autenticação temporária no ECR, adoção de contêineres legados e Compose. Nenhum
segredo deve ser gravado em inventário, `group_vars` ou Git.

## Deploy de produto

Os playbooks consultam o state OpenTofu, recuperam os segredos no Parameter
Store, criam e enviam as imagens necessárias com tag UTC ao ECR e somente então
aplicam o serviço remoto. A autenticação no ECR é temporária e o fluxo inclui a
remoção da credencial após a operação.

```bash
ansible-playbook playbooks/deploy-pomi.yml
```

O POMI também pode ser atualizado por componente:

```bash
ansible-playbook playbooks/deploy-migrate.yml
ansible-playbook playbooks/deploy-data.yml
ansible-playbook playbooks/deploy-app.yml
ansible-playbook playbooks/deploy-injection.yml
```

Partes do backend podem ser publicadas em conjunto. O playbook inicializa os
outputs, segredos e autenticação no ECR uma vez, constrói as imagens do backend
com um único `buildx bake` e aplica os serviços selecionados juntos:

```bash
ansible-playbook playbooks/deploy-pomi-components.yml \
  -e pomi_requested_components=data,app
```

Pelo Makefile, use `make deploy-components TARGET_ENV=homolog
COMPONENTS=injection,data`. O valor aceita uma lista separada por vírgulas.
Os atalhos individuais continuam disponíveis.

Os três deploys de serviço verificam migrations pendentes antes de alterar
ambiente ou containers. Se houver migration pendente, execute explicitamente
`deploy-migrate.yml` e depois repita o deploy do componente. Nenhum deploy de
serviço executa migrations automaticamente.

Para rollback, informe uma tag que já exista no ECR:

```bash
ansible-playbook playbooks/deploy-pomi.yml \
  -e pomi_use_existing_image=true \
  -e pomi_image_tag=20260804201043
```


## Parada segura do POMI

O `reconcile-host.yml` instala `pomi-postgres-backup.timer`, que executa todos
os dias às 05:00 em `America/Sao_Paulo`. O serviço gera o dump no host, valida
a estrutura com `pg_restore`, envia o arquivo ao S3 com SSE e confirma tamanho
e checksum do objeto remoto. Uma execução manual usa a mesma unidade:

```bash
ansible-playbook playbooks/backup-pomi.yml
```

`stop-pomi.yml` chama esse mesmo serviço e somente então para API e PostgreSQL.
Por fim, Caddy passa a responder 503 para o hostname do POMI.

```bash
ansible-playbook playbooks/stop-pomi.yml
```

Use `-e pomi_force_stop=true` somente quando aceitar explicitamente parar sem
backup válido.

Os scripts `slices/pomi/scripts/deploy-local.sh` e `stop-local.sh` permanecem
como atalhos compatíveis para esses playbooks; não contêm mais build, SSH, SCP
ou manipulação remota de Docker.

## Migrations com backfill de identidade

A limpeza de identidade exige parar `data-api`, `app-api`, `injection` e `notifier`,
suspender os agendamentos que possam escrever ou reiniciar esses serviços e
confirmar um backup restaurável antes de aplicar o schema. PostgreSQL, Keycloak
e pict-rs podem permanecer ativos. A variável de confirmação não para serviços.

Após a parada efetiva, executar pela raiz de `pomi-infra`:

```bash
make deploy-migrate TARGET_ENV=homolog POMI_MIGRATION_WRITERS_STOPPED=true
```

O playbook verifica que os escritores do projeto Compose não estão ativos e
repassa `POMI_AUTHUSER_WRITERS_STOPPED=1` ao executor. Sem a opção, o executor
continua bloqueando essa migração em banco populado. Usar `npm run prisma:deploy`
na imagem de migration; não substituir por `prisma migrate deploy`, que pula
a conversão de grants entre expansão e contração.

Depois, atualizar em conjunto os componentes que compartilham Prisma e reativar
os agendamentos suspensos. Após remover aliases, o binário anterior não é
compatível com o schema novo; rollback exige restauração ou correção progressiva.
O contexto `pomi_scrapper_dir` da injection aponta para `../unicamp-crawler`,
que conserva os workspaces `unicamp-scrapper-lib` e `unicamp-scrapper-cli`.
