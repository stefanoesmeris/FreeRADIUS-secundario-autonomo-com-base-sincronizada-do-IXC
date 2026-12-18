# FreeRADIUS secundário autônomo com base sincronizada do IXC

Guia de instalação e operação de um FreeRADIUS secundário que funciona mesmo sem
o IXC. O servidor roda Debian 13 com FreeRADIUS 3.2 e MariaDB, e atende os BRAS
Huawei NE8000.

## Como funciona

- A cada 10 minutos, um timer do systemd roda o `ixc_radius_sync.py`.
- O script baixa pela API do IXC os logins (`radusuarios`), os planos
  (`radgrupos`) e o status dos contratos (`cliente_contrato`).
- Depois converte esses dados para as tabelas padrão do FreeRADIUS: `radcheck`,
  `radreply`, `radusergroup` e `radgroupreply`. A velocidade do plano vira
  atributos Huawei.
- A gravação acontece numa transação única. O FreeRADIUS continua usando a base
  anterior até a troca terminar.
- Se o IXC estiver fora do ar ou responder pela metade, o script não grava nada.
  O secundário segue autenticando com a última cópia boa.

## Arquivos

| arquivo | destino |
|---|---|
| `ixc_radius_sync.py` | `/usr/local/bin/ixc_radius_sync.py` |
| `ixc-radius-sync.conf.example` | `/etc/ixc-radius-sync.conf` (permissão 600) |
| `LEIAME.md` | este guia |

---

## 1. Pré-requisitos no IXC

1. Crie um usuário de API **só para o sincronizador**, com permissão de leitura
   (listar) em:
   - `radusuarios`
   - `radgrupos`
   - `cliente_contrato`
2. No cadastro desse usuário, libere o IP do servidor secundário. Sem isso, a API
   responde "Seu IP não está liberado para efetuar login".
3. Anote o token no formato `id_usuario:token`.

Esse usuário tem acesso à senha de todos os clientes. Não dê permissão de escrita a
ele e não use o mesmo usuário em outras integrações.

## 2. Pacotes

```bash
apt install freeradius freeradius-mysql freeradius-utils mariadb-server python3-pymysql
```

## 3. Banco de dados

A ordem dos passos importa. Primeiro crie o banco e **importe o schema**, e só
depois conceda as permissões. O MariaDB não concede permissão numa tabela que
ainda não existe. Se a ordem for invertida, o GRANT falha e o FreeRADIUS recusa
todos os clientes (veja a seção 11).

### 3.1 Criar o banco e as tabelas

```bash
mysql -e "CREATE DATABASE radius CHARACTER SET utf8mb4;"
mysql radius < /etc/freeradius/3.0/mods-config/sql/main/mysql/schema.sql
mysql radius -e "SHOW TABLES;"
```

O `SHOW TABLES` deve listar `nas`, `nasreload`, `radacct`, `radcheck`,
`radgroupcheck`, `radgroupreply`, `radpostauth`, `radreply` e `radusergroup`.

### 3.2 Criar os usuários e as permissões

São dois usuários, cada um só com o que precisa:

- `radius`: usado pelo FreeRADIUS. Lê os dados de autenticação e grava o
  accounting (`radacct`) e o registro de tentativas (`radpostauth`).
- `ixcsync`: usado pelo sincronizador. Só mexe nas quatro tabelas que ele mantém.

```bash
mysql <<'SQL'
CREATE USER 'radius'@'localhost'  IDENTIFIED BY 'SENHA_FREERADIUS';
CREATE USER 'ixcsync'@'localhost' IDENTIFIED BY 'SENHA_SYNC';

-- FreeRADIUS
GRANT SELECT                 ON radius.*             TO 'radius'@'localhost';
GRANT INSERT, UPDATE, DELETE ON radius.radacct       TO 'radius'@'localhost';
GRANT INSERT                 ON radius.radpostauth   TO 'radius'@'localhost';

-- Sincronizador
GRANT SELECT, INSERT, DELETE ON radius.radcheck      TO 'ixcsync'@'localhost';
GRANT SELECT, INSERT, DELETE ON radius.radreply      TO 'ixcsync'@'localhost';
GRANT SELECT, INSERT, DELETE ON radius.radusergroup  TO 'ixcsync'@'localhost';
GRANT SELECT, INSERT, DELETE ON radius.radgroupreply TO 'ixcsync'@'localhost';
SQL
```

Se algum usuário já existir de uma tentativa anterior, o `CREATE USER` dá erro.
Nesse caso, ajuste só a senha (`ALTER USER 'radius'@'localhost' IDENTIFIED BY '...';`)
e rode os GRANTs mesmo assim. Repetir um GRANT não causa problema.

Senhas com `#`, `;` ou aspas podem ser mal interpretadas no arquivo de configuração
do sincronizador. Prefira só letras, números, `-` e `_`.

### 3.3 Conferir as permissões

```bash
mysql -e "SHOW GRANTS FOR 'radius'@'localhost'; SHOW GRANTS FOR 'ixcsync'@'localhost';"
```

O resultado esperado é:

| usuário | permissão | tabela |
|---|---|---|
| radius | SELECT | `radius`.* |
| radius | INSERT, UPDATE, DELETE | `radius`.`radacct` |
| radius | INSERT | `radius`.`radpostauth` |
| ixcsync | SELECT, INSERT, DELETE | `radius`.`radcheck` |
| ixcsync | SELECT, INSERT, DELETE | `radius`.`radreply` |
| ixcsync | SELECT, INSERT, DELETE | `radius`.`radusergroup` |
| ixcsync | SELECT, INSERT, DELETE | `radius`.`radgroupreply` |

Depois teste o login dos dois usuários. Cada comando pede a senha e deve mostrar
uma contagem, sem erro de acesso:

```bash
mysql -u radius  -p radius -e "SELECT COUNT(*) FROM radcheck;"
mysql -u ixcsync -p radius -e "SELECT COUNT(*) FROM radcheck;"
```

### 3.4 O que o sincronizador apaga e o que preserva

- Em `radcheck` e `radreply`, o sincronizador **substitui todo o conteúdo** a cada
  execução. Não cadastre usuários à mão nessas duas tabelas.
- Em `radusergroup` e `radgroupreply`, ele só mexe nos grupos com nome iniciado por
  `ixc_`. Grupos criados à mão com outro nome são preservados.

## 4. FreeRADIUS

### 4.1 Módulo SQL

Edite `/etc/freeradius/3.0/mods-available/sql`:

```
dialect = "mysql"
driver = "rlm_sql_${dialect}"
server = "localhost"
login = "radius"
password = "SENHA_FREERADIUS"
radius_db = "radius"
read_clients = no
```

**Desative o TLS.** O arquivo padrão do Debian vem com um bloco `tls { ... }`
dentro de `mysql { }` que aponta para certificados inexistentes. Com ele ativo, o
módulo não carrega e o FreeRADIUS encerra logo na inicialização. Como o MariaDB é
local, comente o bloco inteiro e deixe `mysql {` e a `}` final dele como estão:

```
	mysql {
#		tls {
#			ca_file = "/etc/ssl/certs/my_ca.crt"
#			ca_path = "/etc/ssl/certs/"
#			certificate_file = "/etc/ssl/certs/private/client.crt"
#			private_key_file = "/etc/ssl/certs/private/client.key"
#			cipher = "DHE-RSA-AES256-SHA:AES128-SHA"
#
#			tls_required = yes
#			tls_check_cert = no
#			tls_check_cert_cn = no
#		}

		warnings = auto
	}
```

Ative o módulo:

```bash
ln -s /etc/freeradius/3.0/mods-available/sql /etc/freeradius/3.0/mods-enabled/sql
```

Em `/etc/freeradius/3.0/sites-enabled/default`, as entradas `-sql` das seções
`authorize`, `accounting` e `post-auth` passam a valer assim que o módulo está
ativo. Não é preciso mudar nada nesse arquivo. A única exceção é a seção
`session`: descomente `sql` nela só se ligar `enviar_simultaneous_use`.

### 4.2 Não gravar a senha dos clientes em `radpostauth`

A consulta padrão de `post-auth` grava a senha digitada em texto puro na tabela
`radpostauth`. Para manter o registro de tentativas sem a senha:

```bash
sed -i "s/'%{%{User-Password}:-%{Chap-Password}}'/''/" \
    /etc/freeradius/3.0/mods-config/sql/main/mysql/queries.conf
grep -n "INSERT INTO radpostauth" -A3 /etc/freeradius/3.0/mods-config/sql/main/mysql/queries.conf
```

No resultado do `grep`, a parte `VALUES` deve ficar assim:
`( '%{SQL-User-Name}', '', '%{reply:Packet-Type}', ... )`.

Se a tabela já tiver senhas de testes anteriores, limpe:

```bash
mysql radius -e "UPDATE radpostauth SET pass='';"
```

### 4.3 Dicionário Huawei

Confira se os atributos usados existem no dicionário:

```bash
grep -E "Input-Average-Rate|Output-Average-Rate|Qos-Profile-Name" /usr/share/freeradius/dictionary.huawei
```

### 4.4 Clientes (os NE8000)

O FreeRADIUS só responde a pacotes que vêm de um IP cadastrado em `clients.conf`.
Cadastre o **IP de origem** que cada NE8000 usa para falar com o RADIUS, que não é o
IP da interface. Ele aparece no grupo RADIUS do NE8000, em
`source ip-address` e `radius-server nas-ip-address` (normalmente o IP da
LoopBack0):

```
radius-server group GRUPO_RADIUS
 radius-server ... authentication 203.0.113.10 source ip-address 10.255.0.1 1812 weight 0
 radius-server nas-ip-address 10.255.0.1
```

Em `/etc/freeradius/3.0/clients.conf`, crie um bloco para cada NE8000:

```
client bng-01 {
    ipaddr = 10.255.0.1
    secret = MESMO_SECRET_DO_GRUPO_RADIUS
}
```

Se todos os BNGs usarem o mesmo secret e IPs de origem na mesma faixa, um único
bloco com a faixa resolve:

```
client bngs {
    ipaddr = 10.255.0.0/24
    secret = MESMO_SECRET_DO_GRUPO_RADIUS
}
```

Depois de alterar, rode `systemctl restart freeradius`. Se o IP cadastrado estiver
errado, os pacotes do NE8000 são descartados e aparecem no log como
`Ignoring request ... from unknown client`.

### 4.5 Testar a configuração

```bash
systemctl stop freeradius
freeradius -X
```

Se a configuração estiver certa, a saída termina em `Ready to process requests` e
o processo fica parado esperando requisições. Se ele encerrar sozinho antes disso,
o erro aparece nas últimas linhas (veja a seção 11). Saia com Ctrl+C e suba o
serviço:

```bash
systemctl start freeradius
systemctl enable freeradius
```

## 5. Sincronizador

### 5.1 Instalação

```bash
install -m 755 ixc_radius_sync.py /usr/local/bin/
install -m 600 ixc-radius-sync.conf.example /etc/ixc-radius-sync.conf
mkdir -p /var/lib/ixc-radius-sync
nano /etc/ixc-radius-sync.conf
```

### 5.2 Configuração (`/etc/ixc-radius-sync.conf`)

| seção | campo | o que preencher |
|---|---|---|
| `[ixc]` | `host` | URL do IXC, por exemplo `https://ixc.exemplo.com.br` |
| `[ixc]` | `token` | `id_usuario:token` do usuário de API da seção 1 |
| `[ixc]` | `ip_origem` | só se a máquina tiver mais de um IP e for preciso forçar o IP liberado no IXC |
| `[mysql]` | `usuario` / `senha` | `ixcsync` e a senha definida em 3.2 |
| `[politica]` | `status_liberados` | status do contrato que autenticam normalmente (veja abaixo) |
| `[politica]` | `status_bloqueio` | status que ficam bloqueados |
| `[politica]` | `pool_bloqueio` | nome do pool usado pelos status de `status_bloqueio` sem pool próprio. Vazio = recusar |
| `[politica]` | `bloqueio_manter_velocidade` | `true` (padrão): o bloqueado recebe o pool de bloqueio **e** a velocidade do plano, como no IXC |
| `[politica]` | `herdado_fixar_ip` | `true` (padrão): o valor `H` (herdar) do campo "fixar IP" conta como "sim" |
| `[politica]` | `ip_fixo_somente_publico` | `true` (padrão): só envia `Framed-IP-Address` se o IP cadastrado for público |
| `[politica]` | `herdado_fixar_ipv6` / `herdado_relacionar_mac` | o mesmo que `herdado_fixar_ip`, para o prefixo IPv6 e para a amarração de MAC |
| `[politica]` | `acct_interim_interval` | intervalo de accounting enviado ao NE8000, em segundos (padrão 1200, o mesmo do IXC) |
| `[huawei]` | `base_velocidade` | `1024` (padrão, igual ao IXC): "800M" = 838.860.800 bps |
| `[politica]` | `enviar_framed_pool` | `false` (padrão): nunca envia `Framed-Pool` |
| `[pool_por_status]` | `STATUS = pool` | pool de restrição para cada `status_internet` (ex.: `AA = POOL_AGUARDANDO_ASSINATURA`) |
| `[pools]` | `codigo = nome` | só usado com `enviar_framed_pool = true` (veja abaixo) |
| `[seguranca]` | `minimo_logins` | abaixo desse número de logins, o script não grava nada |
| `[seguranca]` | `queda_maxima_percentual` | queda máxima aceita em relação à base local (padrão: 10%) |

**Status do contrato** (`cliente_contrato.status_internet`):

| código | significado | padrão |
|---|---|---|
| `A` | ativo | liberado |
| `AA` | aguardando assinatura | `POOL_AGUARDANDO_ASSINATURA` (via `[pool_por_status]`) |
| `CM` / `CA` | bloqueio manual / automático | `POOL_BLOQUEIO` |
| `FA` | financeiro em atraso | `POOL_BLOQUEIO`, ou `POOL_AVISO_ATRASO` se for o pool que o IXC usa |
| `D` | desativado | não exportado |

Confira esses códigos no seu IXC antes de usar em produção.

**Clientes bloqueados e em restrição.** O IXC não recusa esses clientes: ele os
autentica num pool de restrição do NE8000, que leva a uma página de aviso. Cada
situação tem o seu pool:

| pool no NE8000 (exemplo de nome) | situação |
|---|---|
| `POOL_BLOQUEIO` | bloqueio (manual ou automático por inadimplência) |
| `POOL_AGUARDANDO_ASSINATURA` | contrato aguardando assinatura |
| `POOL_AVISO_ATRASO` | aviso de atraso |

Na seção `[pool_por_status]` da configuração, informe qual pool corresponde a cada
`status_internet` do contrato:

```
[pool_por_status]
CA = POOL_BLOQUEIO
CM = POOL_BLOQUEIO
AA = POOL_AGUARDANDO_ASSINATURA
# FA = POOL_AVISO_ATRASO
```

Os status de `status_bloqueio` que não estiverem nessa seção usam o `pool_bloqueio`
da seção `[politica]`. Se esse campo estiver vazio, eles são recusados. Um status
listado em `[pool_por_status]` autentica no pool indicado mesmo que não esteja em
`status_bloqueio`.

O cliente num pool de restrição recebe:

- `Framed-Pool` com o pool da situação dele;
- a velocidade do plano;
- `Acct-Interim-Interval`;
- nenhum IP fixo e nenhum prefixo IPv6, mesmo que tenha cadastro.

Para confirmar qual pool o IXC usa em cada status, veja no NE8000 a faixa de IP de
um cliente nessa situação (`display access-user username LOGIN verbose`) e compare
com os gateways de `display ip pool`. A simulação mostra quantos clientes caem em
cada pool, na estatística `restrição status=XX -> pool NOME`.

**Endereçamento IP.** O script segue o mesmo modelo do IXC com o NE8000:

- **Cliente comum:** o script não envia IP nem pool. O NE8000 atribui um IP do pool
  local configurado no domínio do BNG.
- **Cliente com IP público contratado:** o script envia `Framed-IP-Address` com o IP
  cadastrado no login.

Um login recebe `Framed-IP-Address` quando atende às três condições:

1. o campo IP do login está preenchido;
2. o campo "fixar IP" está como `S`, ou como `H` com `herdado_fixar_ip = true`;
3. o IP é público. IPs privados e de CGNAT (10.0.0.0/8, 172.16.0.0/12,
   192.168.0.0/16, 100.64.0.0/10) são ignorados. Isso evita que um IP dinâmico
   gravado no cadastro pelo "auto preencher IP" vire IP fixo.

A simulação mostra a contagem de logins por tipo de IP cadastrado, por exemplo
`IP cadastrado público, fixar_ip=H: N`. Esse número deve bater com a quantidade
de clientes com IP público contratado.

**IPv6.** O login tem dois prefixos, e cada um vira um atributo diferente:

| campo do login | opção "fixar" | atributo enviado |
|---|---|---|
| `pd_ipv6` (prefixo delegado para a LAN) | `fixar_ipv6` | `Delegated-IPv6-Prefix` |
| `framed_pd_ipv6` (prefixo da WAN) | `framed_fixar_ipv6` | `Framed-IPv6-Prefix` |

O prefixo só é enviado se o campo estiver preenchido e a opção "fixar" estiver como
`S`, ou como `H` com `herdado_fixar_ipv6 = true`. Com "auto preencher" ligado, o IXC
só grava o prefixo depois que o cliente conecta e o NE8000 informa o prefixo no
accounting. Até lá, não há nada para enviar. A simulação mostra essa situação na
estatística `fixar_ipv6=S mas pd_ipv6 vazio`.

**Pools (desligado por padrão).** O IXC guarda o pool como código no campo
"pool radius" do login, e não como o nome usado no NE8000. Se um dia for preciso
enviar `Framed-Pool`, ligue `enviar_framed_pool = true` e informe a equivalência
entre código e nome:

```
[pools]
9 = NOME_DO_POOL_NO_NE8000
```

### 5.3 Simular

A simulação baixa os dados e mostra o resultado, sem gravar nada no banco:

```bash
ixc_radius_sync.py -c /etc/ixc-radius-sync.conf --simular
```

Exemplo de saída:

```
INFO baixados do IXC: 24350 logins, 100 planos, 28852 contratos (40.5s)
INFO resultado: 11182 liberados, 612 bloqueados, 12453 inativos, 103 ignorados
WARNING contrato com status_internet='AA' (login não exportado): 89
WARNING tipo de autenticação 'H' não tratado (login ignorado): 5
WARNING plano 86 (...): velocidade não reconhecida up='' down='220M': 1
```

Os avisos explicam por que cada login ficou de fora. Os mais comuns:

- **status_internet='XX'**: o contrato está num status que não aparece em
  `status_liberados` nem em `status_bloqueio`.
- **tipo de autenticação não tratado**: o script só trata logins PPPoE (`L`).
- **velocidade não reconhecida**: o plano está sem upload ou sem download no IXC.
  Corrija o cadastro do plano.
- **logins sem plano**: o login aponta para um plano que não existe e autenticaria
  sem limite de velocidade. Corrija o login no IXC.

**Campos S/N/H.** No IXC, vários campos do login aceitam `S` (sim), `N` (não) ou
`H` (herdar da configuração geral). O script trata `S` como sim, `N` como não e `H`
conforme as opções `herdado_*`.

Para ver o que seria gerado para um cliente específico (a senha não aparece):

```bash
ixc_radius_sync.py -c /etc/ixc-radius-sync.conf --mostrar-login LOGIN
```

### 5.4 Primeira carga

```bash
ixc_radius_sync.py -c /etc/ixc-radius-sync.conf
```

A saída deve terminar em `INFO base local atualizada: 0 -> N logins`. Na primeira
carga, a trava de queda brusca não atua, porque a base local ainda está vazia.

## 6. Testar a autenticação local

Use um login de teste, ou o de um cliente liberado, com a senha que está no banco:

```bash
radtest LOGIN SENHA 127.0.0.1 0 testing123
```

O resultado esperado, para um plano de 800M:

```
Received Access-Accept ...
        Huawei-Input-Average-Rate = 838860800
        Huawei-Output-Average-Rate = 838860800
        Acct-Interim-Interval = 1200
```

O IXC converte a velocidade em base 1024: "800M" = 800 × 1024 × 1024 bps.

Se aparecer `Access-Reject`, veja a seção 11.

## 7. Sincronização automática

A sincronização roda por um timer do systemd **em horário fixo de relógio**: a cada
10 minutos, nos minutos :00, :10, :20, :30, :40 e :50. Execuções manuais não mudam
esse horário. Se uma execução ainda estiver rodando quando chegar a próxima, a
segunda sai sem fazer nada (o script tem uma trava contra execuções simultâneas).

### 7.1 Serviço

`/etc/systemd/system/ixc-radius-sync.service`:

```
[Unit]
Description=Sincroniza base RADIUS do IXC
After=network-online.target mariadb.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ixc_radius_sync.py -c /etc/ixc-radius-sync.conf
```

### 7.2 Timer

`/etc/systemd/system/ixc-radius-sync.timer`:

```
[Unit]
Description=Sincroniza base RADIUS do IXC a cada 10 min

[Timer]
OnCalendar=*:0/10
AccuracySec=30s
Persistent=false

[Install]
WantedBy=timers.target
```

O que cada linha faz:

- `OnCalendar=*:0/10`: dispara a cada 10 minutos, alinhado ao relógio, a partir do
  minuto 0 de cada hora. Para outro intervalo, troque o `10`. Por exemplo,
  `*:0/5` roda a cada 5 minutos e `*:0/15` a cada 15 minutos.
- `AccuracySec=30s`: o disparo acontece no máximo 30 segundos depois do horário
  marcado. Sem essa linha, o systemd pode atrasar até 1 minuto para agrupar tarefas.
- `Persistent=false`: se o servidor estava desligado num horário marcado, essa
  execução é simplesmente pulada, e não repetida quando ele volta.

Não use `OnBootSec` nem `OnUnitActiveSec` neste timer. O `OnUnitActiveSec` conta a
partir da última execução, inclusive das manuais, e o horário fica imprevisível. O
`OnBootSec` dispara na hora quando o timer é ativado depois do tempo configurado
desde o boot.

### 7.3 Ativar

```bash
systemctl daemon-reload
systemctl enable --now ixc-radius-sync.timer
```

Se o timer já estava ativo com a configuração antiga, recarregue e reinicie:

```bash
systemctl daemon-reload
systemctl restart ixc-radius-sync.timer
```

### 7.4 Conferir

**Próxima execução e última execução:**

```bash
systemctl list-timers ixc-radius-sync.timer
```

A coluna `NEXT` deve mostrar o próximo múltiplo de 10 minutos, por exemplo
`11:20:00`, e a coluna `LAST`, o horário da última execução. Enquanto uma
sincronização está rodando, `NEXT` aparece como `-`. Isso é normal.

**Conferir a regra do timer sem esperar:**

```bash
systemd-analyze calendar --iterations=4 '*:0/10'
```

Mostra os próximos quatro horários em que o timer vai disparar.

**Resultado da última execução:**

```bash
systemctl status ixc-radius-sync.service
journalctl -u ixc-radius-sync.service -n 20 --no-pager
```

Entre execuções, o serviço aparece como `inactive (dead)` com `status=0/SUCCESS`.
Isso é normal, porque ele roda e termina. Durante a sincronização, que leva cerca de
45 segundos, ele aparece como `activating (start)`. No `journalctl`, a linha
esperada é `base local atualizada: N -> N logins`.

**Histórico de execuções do dia:**

```bash
journalctl -u ixc-radius-sync.service --since today --no-pager | grep -E "Starting|base local|ERROR"
```

As linhas `Starting` devem aparecer a cada 10 minutos, nos horários :00, :10,
:20 e assim por diante. Cada uma deve vir seguida de uma linha `base local
atualizada`. Uma linha `ERROR` indica falha naquela execução (veja os códigos de
saída na seção 10).

**Há quanto tempo foi a última sincronização boa:**

```bash
read t n < /var/lib/ixc-radius-sync/ultimo_sucesso; echo "última sincronização: $(date -d @$t) — $n logins — há $(( ($(date +%s) - t) / 60 )) min"
```

Com o timer de 10 minutos, o valor deve ficar sempre abaixo de uns 11 minutos. Se
passar de 20, as execuções estão falhando.

**Rodar uma sincronização na hora, sem esperar o timer:**

```bash
systemctl start ixc-radius-sync.service && journalctl -u ixc-radius-sync.service -n 5 --no-pager
```

Rodar à mão não muda o horário das próximas execuções.

## 8. NE8000

Em cada NE8000, adicione o secundário ao grupo RADIUS, tanto para autenticação
quanto para accounting, como servidor de reserva do IXC. Use o mesmo formato das
linhas do IXC:

```
radius-server group GRUPO_RADIUS
 radius-server shared-key-cipher SECRET authentication IP_DO_SECUNDARIO source ip-address IP_LOOPBACK 1812 weight 0
 radius-server shared-key-cipher SECRET accounting     IP_DO_SECUNDARIO source ip-address IP_LOOPBACK 1813 weight 0
```

- **Prioridade:** no modo master-backup, o NE8000 usa como primário o servidor de
  maior `weight`. Com pesos iguais, vale a ordem de configuração. Antes do `commit`,
  confira com `display radius-server configuration group GRUPO_RADIUS` se o IXC continua
  como primário.
- **Rede:** o NE8000 precisa alcançar o secundário nas portas UDP 1812 e 1813 a
  partir do IP de origem. Libere essas portas no firewall do secundário.
- **Tempo de troca:** os tempos de `radius-server timeout` e `radius-server retransmit`
  definem quanto o NE8000 espera o IXC antes de usar o secundário. Ajuste e teste
  em laboratório antes de aplicar em produção.

## 9. Validar antes de colocar em produção

1. **Velocidade e accounting.** Para um cliente de cada plano, compare o que o
   NE8000 recebeu do IXC com o que o script gera. No NE8000, os itens que vieram do
   RADIUS aparecem marcados com `(Radius)`. Para um plano de 800M, eles são:
   `Inbound cir: 838861(kbps)(Radius)`, `Outbound cir: 838861(kbps)(Radius)` e
   `Realtime-accounting-interval(sec): 1200 (Radius)`.
   - no NE8000: `display access-user username LOGIN verbose`
   - no secundário: `ixc_radius_sync.py -c /etc/ixc-radius-sync.conf --mostrar-login LOGIN`

   Se o IXC mandar outro atributo ou outra unidade, ajuste a seção `[huawei]` da
   configuração.
2. **Failover.** Num BRAS ou domínio de teste, deixe só o secundário no grupo RADIUS
   e conecte uma ONU. Confira se a velocidade está certa e se a sessão aparece no
   accounting:
   ```bash
   mysql radius -e "SELECT username, nasipaddress, acctstarttime, acctstoptime FROM radacct ORDER BY radacctid DESC LIMIT 5;"
   ```

## 10. Operação e monitoramento

### Versão do script

```bash
ixc_radius_sync.py --versao
```

A versão também aparece na primeira linha do log de cada execução
(`INFO ixc_radius_sync.py versão ...`). Ao receber uma versão nova, compare com a
instalada antes e depois do `install`.

### Comandos úteis

```bash
systemctl list-timers ixc-radius-sync.timer                 # próxima e última execução
systemctl status ixc-radius-sync.service                    # estado da última execução
journalctl -u ixc-radius-sync.service -n 30 --no-pager      # saída das últimas execuções
journalctl -u ixc-radius-sync.service --since today --no-pager | grep -E "Starting|base local|ERROR"   # histórico do dia
tail -f /var/log/ixc-radius-sync.log                        # log do sincronizador ao vivo
systemctl start ixc-radius-sync.service                     # sincronizar agora (pelo systemd)
ixc_radius_sync.py -c /etc/ixc-radius-sync.conf --simular   # ver o resultado sem gravar
ixc_radius_sync.py -c /etc/ixc-radius-sync.conf --forcar    # gravar mesmo com queda brusca
```

Mais detalhes sobre a conferência do timer estão na seção 7.4.

Só use `--forcar` depois de confirmar no IXC que a redução no número de logins
foi real, por exemplo depois de um cancelamento em massa.

### Códigos de saída

| código | significado | o que acontece com a base local |
|---|---|---|
| 0 | sincronizou | atualizada |
| 1 | IXC fora do ar ou resposta incompleta | mantida |
| 2 | trava de segurança acionada (poucos logins ou queda brusca) | mantida |
| 3 | erro no banco local (acesso ou gravação) | mantida (transação desfeita) |

### Monitoramento

O arquivo `/var/lib/ixc-radius-sync/ultimo_sucesso` guarda o horário (epoch) e o
número de logins da última sincronização boa. Configure um alerta, no Zabbix ou na
ferramenta que vocês usam, para quando esse arquivo passar de 30 minutos sem
atualização.

## 11. Solução de problemas

| sintoma | causa | solução |
|---|---|---|
| `freeradius -X` encerra logo após `Instantiating module "sql"`, com `Unable to check file "/etc/ssl/certs/my_ca.crt"` | bloco `tls` ativo no módulo SQL | comente o bloco `tls { }` (seção 4.1) |
| `Access-Reject` **com** os atributos Huawei na resposta | a senha foi aceita, mas a gravação em `radpostauth` falhou. No debug aparece `INSERT command denied to user 'radius'@'localhost' for table radpostauth` | `GRANT INSERT ON radius.radpostauth TO 'radius'@'localhost';` (seção 3.2) |
| `Access-Reject` **sem** atributos na resposta | senha diferente ou login fora do banco | `mysql radius -e "SELECT * FROM radcheck WHERE username='LOGIN';"` e `--mostrar-login LOGIN` |
| `Access denied for user 'radius'` no debug | senha em `mods-available/sql` diferente da senha no MariaDB | acerte uma das duas (`ALTER USER ...`) |
| sincronizador: `não consegui acessar o banco local: (1045, "Access denied for user 'ixcsync'...")` | usuário `ixcsync` inexistente ou com outra senha | seção 3.2. Teste com `mysql -u ixcsync -p radius` |
| sincronizador: `Seu IP não está liberado para efetuar login` | IP do secundário não liberado no usuário de API | seção 1, item 2 |
| sincronizador: `Recurso ... não está disponível` | usuário de API sem permissão na tabela | libere a leitura de `radusuarios`, `radgrupos` e `cliente_contrato` |
| sincronizador: `queda brusca de logins` | o número de logins caiu mais que o limite configurado | confira no IXC. Se a queda for real, rode com `--forcar` |
| cliente com IP público contratado não recebe `Framed-IP-Address` | IP vazio no cadastro, `fixar_ip = N`, IP privado ou `herdado_fixar_ip = false` | confira com `--mostrar-login LOGIN` e no cadastro do login no IXC |
| cliente com "fixar PD" ligado não recebe `Delegated-IPv6-Prefix` | o campo `pd_ipv6` está vazio no IXC. O cliente ainda não reconectou, ou o NE8000 não envia o prefixo no accounting para o IXC | derrube a sessão, espere a reconexão e confira se o IXC gravou o prefixo. Se não gravou, revise o accounting IPv6 no NE8000 |
| resposta com `Framed-Pool = "9"` (versões antigas do script) | o campo "pool radius" do IXC guarda um código, não o nome do pool | atualize o script; com `enviar_framed_pool = false` o pool não é enviado |
| cliente bloqueado ou aguardando assinatura é recusado no secundário, mas no IXC navega (vai para a página de aviso) | status sem pool definido (`pool_bloqueio` vazio ou status fora de `[pool_por_status]`) | defina o pool do status em `[pool_por_status]`. A simulação avisa `status_internet='XX' recusado (sem pool definido)` |
| timer roda em horários imprevisíveis ou logo depois de uma execução manual | timer antigo com `OnBootSec` / `OnUnitActiveSec` | use o timer com `OnCalendar=*:0/10` (seção 7.2), depois `systemctl daemon-reload` e `systemctl restart ixc-radius-sync.timer` |
| failover não autentica ninguém; no log do FreeRADIUS aparece `Ignoring request ... from unknown client` | `clients.conf` com o IP da interface do NE8000, e não com o IP de origem do RADIUS | cadastre o IP de `source ip-address` / `nas-ip-address` (seção 4.4) |
| aviso de "BlastRADIUS" no debug | recomendação de exigir o atributo Message-Authenticator | quando o NE8000 estiver enviando esse atributo, use `require_message_authenticator = yes` nos clientes dele em `clients.conf` |

Para ver só o processamento das requisições no debug:

```bash
systemctl stop freeradius
freeradius -X 2>&1 | grep -E "^\([0-9]+\)"
# em outro terminal: radtest ...
# ao terminar: Ctrl+C e systemctl start freeradius
```

## 12. Segurança

- `/etc/ixc-radius-sync.conf` contém o token do IXC e a senha do banco. Mantenha
  permissão 600, com dono root.
- O banco `radius` guarda a senha de todos os clientes em texto puro, porque é o
  formato que o IXC entrega. Mantenha o MariaDB acessível só pela própria máquina
  (`bind-address = 127.0.0.1`) e com os usuários restritos da seção 3.
- Não grave senhas em `radpostauth` (seção 4.2).
- Ao compartilhar saídas de debug ou de `radtest`, troque login e senha por valores
  fictícios.
