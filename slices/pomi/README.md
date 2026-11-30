# POMI

Slice do ambiente de teste ocasional do planejador POMI. Ela controla as APIs Data e App,
Keycloak, PostgreSQL privado, frontend Vercel, hostnames temporários, backup S3 e
ciclo manual de início e parada.

O projeto Vercel do frontend recebe pelo OpenTofu as variáveis públicas
`VITE_DATA_API_URL`, `VITE_APP_API_URL`, `VITE_KEYCLOAK_URL`, `VITE_KEYCLOAK_REALM` e
`VITE_KEYCLOAK_CLIENT_ID`. A URL resultante também é usada pelo Ansible para
configurar o CORS da API e os redirects do cliente público do Keycloak.

O projeto Vercel `pomi-docs` também é gerenciado pela slice, com o domínio
`docs.pomi.ominira.dev`. Previews recebem `PUBLIC_POMI_DOCS_TRY_IT=false`; apenas
produção recebe `true`. Depois do primeiro apply, use a verificação retornada
pelo Vercel para criar manualmente o DNS no Cloudflare e confirme a associação
com um novo plano. A URL da documentação entra somente no CORS da API Data.

Os dados permanecem em `/opt/pomi/postgres-data` quando os containers estão
desligados. A porta do banco nunca é publicada no firewall ou no Docker.

O projeto `pomi-test`, definido em `compose/compose.yaml`, controla as APIs
Data e App, o job único de migrations, a injection agendada e o PostgreSQL. Ele
mantém limites de memória, health checks, rede interna, acesso das APIs à
`pomi-edge` e dependência da saúde do banco antes de iniciá-las.

## Imagens: preparação do pict-rs

O Compose declara `asonix/pictrs:0.5.24` com digest fixado no perfil `media`. Ele compartilha a
rede interna `pomi-test-media` somente com a App API, não publica portas e
guarda os arquivos de imagem e suas variantes em um bucket S3 privado, provisionado
pela slice POMI. O índice técnico `sled-repo` permanece em `/opt/pomi/pict-rs`;
Esse diretório pertence ao UID/GID 991 e não deve ser removido em deploys.
A rede `media-egress` permite ao pict-rs alcançar o S3 sem publicar portas. O processo roda sem privilégios, com raiz somente leitura,
diretório temporário em memória e limites iniciais de CPU, memória, arquivos,
área da imagem e duração de processamento. O limite interno de animação é de
dois frames porque o pict-rs o aplica também ao `list-length` do ImageMagick;
um frame impediu a geração de WebP até para um PNG estático no ensaio real.
O upload da App API continua enviando `allow_animation=false` e
`max_frame_count=1`, e a resposta só aceita formato estático.

Um deploy da App API gera uma chave administrativa aleatória somente se
`/opt/pomi/planner-test/pict-rs.env` ainda não existir. A chave permanece nesse
arquivo protegido e só é copiada para `app.env`, junto de
`PICTRS_URL=http://pict-rs:8080`, quando a mídia é ativada. A App API não repassa o Bearer do estudante
ao pict-rs. Com `pomi_media_enabled=false`, o deploy não adiciona as variáveis
de mídia à App API nem inicia o perfil `media`. Após preparar e revisar a
migration, use `make reconcile TARGET_ENV=homolog POMI_MEDIA_ENABLED=true` para
habilitar o backup coordenado e o timer de limpeza. O estado fica registrado no
ambiente de backup do host; deploys e reconciliações posteriores o preservam
quando `POMI_MEDIA_ENABLED` não é informado. O deploy da App API com mídia exige
esse estado e o timer de backup ativo. O deploy inicia pict-rs antes da App API.
Para desativar explicitamente, use `POMI_MEDIA_ENABLED=false` na reconciliação
e no deploy da App API.

Quando `PICTRS_URL` está configurada, `/ready` da App API consulta também
`/healthz` do pict-rs. O Compose verifica o mesmo endpoint com `wget`, presente
na imagem 0.5.24. O healthcheck e o protocolo de upload, WebP, enumeração e
exclusão passaram em um container local isolado. A integração HTTP da App API
com PostgreSQL e pict-rs descartáveis também passou. A migração S3 e as
leituras no host foram verificadas em 30/10/2026, conforme o registro abaixo.
O Caddy limita o corpo dos uploads de imagem a 6 MB; a App API e o
pict-rs aplicam seus limites próprios em seguida.
A UI aceita arquivos até 5 MiB. A App API limita o corpo multipart completo a
5 MiB + 64 KiB para permitir o envelope sem interpretá-lo; portanto, um cliente
próprio pode enviar um arquivo ligeiramente maior que 5 MiB. Em ensaio local,
um PNG de 5.262.638 bytes foi aceito, enquanto o pict-rs rejeitou um PNG de
6.301.948 bytes e outro com 4.002.000 pixels. Não apresentar 5 MiB como teto
exato imposto pelo servidor.
A App API admite dois uploads simultâneos por processo e, por padrão, até dez
tentativas por identidade a cada quinze minutos. `MEDIA_UPLOAD_RATE_LIMIT_MAX`
e `MEDIA_UPLOAD_RATE_LIMIT_WINDOW_SECONDS` ajustam a taxa. Ao exceder a taxa
ou a concorrência, a API responde 429 com `Retry-After`, antes de transmitir o
corpo ao pict-rs. Esses
controles em memória são por instância da App API; uma implantação com várias
réplicas precisa de um limite compartilhado ou de um controle de borda.
As variantes servidas pela App API usam `Cross-Origin-Resource-Policy: cross-origin`
para carregar no frontend hospedado em outra origem. Cada leitura continua
passando pela autorização da App API e recebe `Cache-Control: private, no-store`.

Após subir os serviços, execute o smoke test no container da App API:

```bash
docker exec pomi-app-api-test npm run media:smoke --workspace @pomi/app
```

Ele verifica `/healthz`, envia um PNG pequeno, lê a variante WebP, confirma a
enumeração administrativa com data de criação para a limpeza de órfãos e exclui
o alias de teste ao terminar. Em seguida,
valide pelo navegador a autorização das rotas da App API e o fluxo de edição;
o smoke test verifica somente o protocolo interno do pict-rs.

`media-cleanup` usa a imagem App em execução única, conectada apenas às redes
`internal` e `media`. O timer `pomi-media-cleanup.timer` segue o agendamento
systemd existente e inicia desabilitado (`pomi_media_enabled=false`). Quando
habilitado pelo reconcile do host, executa a cada seis horas exclusões
pendentes e reconciliação de aliases antigos. O comando também pode ser
executado manualmente após a ativação do pict-rs:

```bash
docker compose --env-file /opt/pomi/planner-test/images.env \
  --file /opt/pomi/compose/pomi.yaml --profile media-job \
  run --rm --no-deps media-cleanup
```

Com `pomi_media_enabled=true`, o serviço diário de backup pausa App API e
pict-rs, produz o dump PostgreSQL e um arquivo do índice `sled-repo`.
No armazenamento S3, copia os objetos para um prefixo exclusivo no bucket de backup,
confere chaves e tamanhos contra o inventário e religa os serviços. Publica
`manifest.json` versão 2 por último, com SHA-256 do dump, índice e inventário; um prefixo sem manifesto não
é um snapshot restaurável. Essa operação interrompe uploads e leituras de
imagens durante a captura. Enquanto a flag estiver falsa, o backup atual de
PostgreSQL continua sem arquivo de mídia. Para verificar o backup coordenado
antes de liberar uploads, publique a nova App API ainda sem mídia para criar
`pict-rs.env`, inicie o pict-rs isoladamente com
`sudo docker compose --file /opt/pomi/compose/pomi.yaml --profile media up --detach --no-deps --wait pict-rs`,
reconcilie o host com `POMI_MEDIA_ENABLED=true`, execute `make backup-pomi` e valide o
manifesto produzido em ambiente isolado com:

```bash
slices/pomi/scripts/validate-backup.sh \
  s3://BUCKET/postgres/daily/AAAA/MM/DD/AAAAmmddTHHMMSSZ/manifest.json
```

O validador confere checksum, estrutura do arquivo de mídia e restaura o dump
em PostgreSQL temporário. Em um ensaio local separado, um dump e os dados do
pict-rs foram restaurados em containers novos; duas mídias vinculadas
continuaram servindo WebP. Após validar o snapshot S3 produzido no host de
implantação, reaplique a imagem da App API com o estado de mídia preservado e
execute o smoke test. Depois de associar uma imagem de teste pela App API,
produza e restaure outro snapshot para confirmar que vínculo, metadados do
pict-rs e objeto ainda servem a variante WebP. O estado S3 no host está registrado abaixo.

O Keycloak responde no hostname configurado, como `https://auth.ominira.dev`, compartilha o
PostgreSQL do planner no schema `keycloak` e é configurado pelo job transitório
`keycloak-config`. O client público aceita a URL configurada do Vercel e
`http://localhost:5174` para desenvolvimento local. A senha bootstrap do
administrador e o token administrativo da Data ficam no Parameter Store.
O SMTP do Keycloak usa parâmetros próprios, separados do SMTP do notifier. Para
preencher ou trocar a senha do Keycloak no Parameter Store sem colocá-la em
arquivo ou no histórico do shell, execute `./scripts/configure-keycloak-smtp-secret.sh`.
Depois, publique apenas o Keycloak com `make deploy-keycloak`.
O access token do frontend vale uma hora. A opção "Lembrar de mim" preserva a
sessão no navegador por até trinta dias desde o login, inclusive após fechar o
navegador; o token de acesso é renovado durante essa sessão e não é persistido
pelo frontend.
O tema `pomi` é importado do checkout irmão `pomi-keycloak-theme` pelo Ansible
e montado como somente leitura no contêiner.
`scripts/configure-secrets.sh` cria os dois parâmetros quando ausentes e não
altera a credencial do PostgreSQL já existente.

O limite de 640 MiB do Keycloak é deliberadamente inferior à recomendação para
produção. Esta configuração depende do swap do host de 1 GB e deve ser tratada
como experimental; reinícios por OOM exigem mover o serviço ou ampliar o host.

O deploy usa `docker compose up --wait`. A parada interrompe a injection antes
do PostgreSQL, preserva os containers e o bind mount do banco com
`docker compose stop`, depois publica o fragmento offline do Caddy. Backup e
validação de restauração continuam sendo operações explícitas anteriores à
parada.

As imagens Data, App e migrate são publicadas no repositório ECR
`pomi-<ambiente>/backend`; a imagem da injection é publicada em
`pomi-<ambiente>/injection`, sempre com tags imutáveis derivadas da mesma
release. A imagem da injection inclui o `unicamp-scrapper-cli` e o
`unicamp-scrapper-lib`. O Lightsail recebe autenticação temporária somente para
baixá-las; nenhuma credencial AWS permanente é armazenada no host.

A injection executa `pomi-injection watch` no container
`pomi-injection-test`. Seus arquivos de entrada e cache ficam em
`/opt/pomi/injection-data`. Os logs usam o OpenObserve configurado para o POMI, mas
com `OPENOBSERVE_STREAM=pomi-injection-logs`.

Solicitações manuais são persistidas no PostgreSQL e processadas pelo mesmo
worker agendado. Para enfileirar uma injection, execute no container:

```bash
docker exec pomi-injection-test \
  node --import @pomi/api-core/telemetry/bootstrap \
  packages/injection/dist/src/cli.js request calendar-snapshot all
```

As execuções agendadas usam exclusivamente as entradas `*-snapshot`; o
workflow `catalog-programs` é o único schedule que cria a etapa
`catalog-programs-snapshot`. Consulte
`pomi-backend/packages/injection/SNAPSHOT_PROTOCOLS.md` para os contratos dos
manifestos e componentes.

Para solicitar um ciclo imediato do notifier:

```bash
docker exec pomi-notifier-test node packages/notifier/dist/src/cli.js request
```

Os comandos retornam o ID do job, consultável com `job-status <id>` no CLI
correspondente.

## Acesso local ao PostgreSQL

Com o ambiente POMI em execução, abra um túnel SSH sem publicar a porta do
banco:

```bash
./slices/pomi/scripts/open-db-tunnel.sh
```

Ele escuta em `127.0.0.1:5433` e encontra o IP interno atual do container. Para
usar outra porta local, defina `POMI_POSTGRES_LOCAL_PORT`, por exemplo
`POMI_POSTGRES_LOCAL_PORT=5434 ./slices/pomi/scripts/open-db-tunnel.sh`.

## Acesso local ao pict-rs

Para testar imagens com a App API local, mantenha outro terminal aberto:

```bash
make pictrs-tunnel TARGET_ENV=homolog
```

O túnel escuta somente em `127.0.0.1:8081` e resolve o IP atual do pict-rs na
rede privada de mídia. Para escolher outra porta, use
`POMI_PICTRS_LOCAL_PORT=8082 make pictrs-tunnel TARGET_ENV=homolog`.

No `.env` local de `pomi-backend`, configure `PICTRS_URL=http://127.0.0.1:8081`
e `PICTRS_API_KEY` com a chave administrativa do ambiente, disponível no arquivo
protegido `/opt/pomi/planner-test/pict-rs.env` do host. Mantenha o `.env` ignorado
pelo Git e com permissão `600`. A App API local compartilha banco e arquivos de
homologação; use uma conta de teste para os uploads.

Com os túneis PostgreSQL e pict-rs abertos, inicie a App API carregando o `.env`:

```bash
cd ../pomi-backend
set -a
source .env
set +a
npm run dev:app
```

`http://localhost:3001/ready` verifica PostgreSQL e pict-rs quando as variáveis
de mídia estão configuradas. O frontend deve usar `VITE_APP_API_URL=http://localhost:3001`.

## Armazenamento de imagens em S3

O recurso `aws_s3_bucket.media` mantém os objetos de usuários e grupos em um bucket
exclusivo e privado, com criptografia AES256, bloqueio de acesso público, exigência
de HTTPS e versionamento. Objetos atuais não têm expiração automática; versões
anteriores seguem `backup_retention` e uploads multipart incompletos expiram em um
dia. A identidade IAM do pict-rs acessa somente esse bucket. A identidade de backup
recebe leitura/listagem da mídia e gravação no prefixo `postgres/` do bucket de
backup. O frontend continua lendo imagens pela App API, com as mesmas permissões.

O output `pomi_media_s3` expõe o nome do bucket e os nomes dos parâmetros SSM,
sem expor as credenciais. O Ansible lê as chaves do Parameter Store e escreve
`/opt/pomi/planner-test/pict-rs-s3.env` com permissão `0600` e `no_log`.
O Compose usa `object_storage`, endpoint regional AWS e acesso por path style.
Documentação do armazenamento e migração: <https://docs.rs/crate/pict-rs/latest>.

Para uma instalação nova, revise e aplique o plano OpenTofu, execute reconcile e
o deploy da App API conforme o fluxo existente. O deploy registra o bucket no
arquivo `/opt/pomi/pict-rs/s3-bucket` antes de criar um repositório novo.

### Migração de uma instalação com arquivos em disco

1. Revise `make tf-plan TARGET_ENV=homolog` e aplique os recursos S3/IAM/SSM.
2. Para atualizar somente mídia e backup, execute o playbook
   `ansible/playbooks/configure-media-s3.yml` com o mesmo inventário, chave SSH e
   `LIGHTSAIL_HOST` usados por `make reconcile`. Ele instala as credenciais S3,
   o script de migração e a nova rotina de backup, preservando o estado de mídia.
   O reconcile completo também inclui essas configurações.
3. Execute `make backup-pomi TARGET_ENV=homolog` e valide o snapshot anterior.
   Enquanto não existir o marcador S3, o backup continua usando o formato legado
   com `sled-repo` e `files`.
4. No host, execute `sudo /opt/pomi/migrate-media-s3.sh`. O script disputa o mesmo
   lock do backup/cleanup, para App API e pict-rs, guarda um arquivo local completo
   do índice e imagens e executa `pict-rs migrate-store`. Só grava o marcador do
   bucket após sucesso. O procedimento exige uma janela sem leitura/upload.
5. Aplique o deploy da App API com o Compose atualizado. O deploy bloqueia a troca
   de armazenamento em repositórios existentes sem o marcador do bucket esperado.
   Confira `/ready` e a leitura de avatares públicos e privados já existentes.
6. Produza e valide um novo backup. Preserve o snapshot anterior até concluir um
   ensaio de restauração. Os arquivos antigos não são apagados pelo nosso script.

Se a migração falhar, os serviços permanecem parados: não reinicie automaticamente
com o armazenamento antigo, pois o índice pode ter sido parcialmente alterado.
Para rollback, restaure o arquivo `media-before-s3-*.tar.gz` com os serviços parados,
remova o marcador S3 se existir e volte ao Compose anterior com `filesystem`.
Uma nova tentativa de migração deve partir do índice e arquivos consistentes.

### Backup e restauração S3

O manifesto versão 2 referencia `postgres.dump`, `pict-rs.tar.gz`,
`media-objects.json` e os objetos copiados no prefixo `media/` do snapshot. O arquivo
do pict-rs contém somente `sled-repo`; as imagens não passam pelo disco local durante
o backup. A captura ocorre com App API e pict-rs parados e o lock impede a limpeza
concorrente. Falhas impedem a publicação do manifesto e o trap tenta reativar os
serviços. Snapshots sem manifesto devem ser tratados como incompletos.

`make validate-backup BACKUP=s3://.../manifest.json` mantém suporte aos snapshots
legados versão 1 e valida, no formato novo, checksums dos arquivos e inventário,
chaves e tamanhos dos objetos no S3, estrutura do índice e restauração PostgreSQL.
Essa verificação de objetos não equivale a comparar seu conteúdo byte a byte.
Para restauração completa, copie o prefixo `media/` do snapshot para um bucket
vazio, restaure o índice e PostgreSQL coordenados, configure o bucket/credenciais e
marcador nesse host e só então inicie os serviços. Confirme a leitura real das
imagens. Nunca restaure o índice antigo sobre um bucket que contém somente o
estado corrente: objetos apagados podem existir apenas no snapshot escolhido.

### Verificações locais da rotina de backup

Execute `python3 slices/pomi/tests/test_media_backup.py` com Jinja2 disponível
(a dependência já acompanha o Ansible). Os testes usam comandos AWS/Docker
simulados e verificam snapshot S3, compatibilidade do formato legado, falha de
cópia e rejeição de inventário divergente com retomada dos serviços. Eles não
substituem o smoke test do pict-rs no S3 e a validação de um snapshot real.

O playbook `ansible/playbooks/migrate-media-s3.yml` automatiza os passos 3–5:
valida uma composição candidata, cria o backup anterior, chama o migrador,
atualiza somente a configuração do pict-rs/redes na composição instalada,
reinicia os serviços e verifica `/ready`. Use-o após `configure-media-s3.yml`.

### Registro de validação — 30/10/2026

Em homologação, o plano limitado aos recursos de mídia criou 12 recursos e
atualizou uma política IAM, sem exclusões. O bucket
`pomi-test-media-63d31f6e06544e5d3e7f64f042` está em `sa-east-1`. O plano completo
continua dependente do token Vercel; o plano aplicado abrangia somente AWS S3/IAM/SSM.
Os playbooks de preparação e migração passaram em check mode e foram aplicados.
A App API voltou a `/ready` com HTTP 200 e o pict-rs usa `object_storage`.

O smoke test em container separado com S3 real passou para health, upload,
leitura de original/WebP e exclusão por alias. Os cinco IDs ativos mantiveram
os status anteriores após a migração: quatro leituras públicas HTTP 200 com
SHA-256 idênticos e uma leitura anônima HTTP 404. Não foi ensaiado upload
pela interface autenticada do frontend nesta mudança de armazenamento.

O backup anterior foi produzido antes da migração, seguido de um snapshot S3
versão 2. Esse snapshot passou por checksum dos arquivos/inventário,
conferência de chaves e tamanhos dos objetos, estrutura do índice e restauração
real PostgreSQL em container descartável com recursos limitados. A restauração
completa das imagens para outro bucket continua pendente de ensaio. O diretório
legado de arquivos e o snapshot local anterior foram preservados para rollback.

Os quatro testes locais da rotina de backup, a sintaxe Bash/Ansible, o formato
e a validação OpenTofu também passaram.
