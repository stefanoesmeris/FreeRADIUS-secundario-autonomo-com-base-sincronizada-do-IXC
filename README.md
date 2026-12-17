# FreeRADIUS secundário autônomo com base sincronizada do IXC

Servidor Debian 13 com FreeRADIUS 3.2 + MariaDB. Um timer do systemd roda
`ixc_radius_sync.py` a cada 10 minutos. Ele copia logins, planos e status de
contrato do IXC para o banco local. Se o IXC cair, o secundário continua
autenticando com a última cópia boa.

## 1. Pacotes

```bash
apt install freeradius freeradius-mysql freeradius-utils mariadb-server python3-pymysql
```

## 2. Banco

```bash
mysql <<'SQL'
CREATE DATABASE radius CHARACTER SET utf8mb4;
-- usuário que o FreeRADIUS usa (lê autenticação, grava accounting)
CREATE USER 'radius'@'localhost' IDENTIFIED BY 'SENHA_FREERADIUS';
GRANT SELECT ON radius.* TO 'radius'@'localhost';
GRANT INSERT, UPDATE, DELETE ON radius.radacct TO 'radius'@'localhost';
GRANT INSERT ON radius.radpostauth TO 'radius'@'localhost';
-- usuário do sincronizador (só as tabelas que ele gerencia)
CREATE USER 'ixcsync'@'localhost' IDENTIFIED BY 'SENHA_SYNC';
GRANT SELECT, INSERT, DELETE ON radius.radcheck      TO 'ixcsync'@'localhost';
GRANT SELECT, INSERT, DELETE ON radius.radreply      TO 'ixcsync'@'localhost';
GRANT SELECT, INSERT, DELETE ON radius.radusergroup  TO 'ixcsync'@'localhost';
GRANT SELECT, INSERT, DELETE ON radius.radgroupreply TO 'ixcsync'@'localhost';
SQL
mysql radius < /etc/freeradius/3.0/mods-config/sql/main/mysql/schema.sql
```

Atenção: o sincronizador **substitui todo o conteúdo** de `radcheck` e `radreply`
a cada execução. Não cadastre usuários à mão nessas duas tabelas. Grupos criados à
mão em `radusergroup` ou `radgroupreply` são preservados, desde que o nome não
comece com `ixc_`.

## 3. FreeRADIUS

`/etc/freeradius/3.0/mods-available/sql`:

```
dialect = "mysql"
driver = "rlm_sql_${dialect}"
server = "localhost"
login = "radius"
password = "SENHA_FREERADIUS"
radius_db = "radius"
read_clients = no
```

Se o MariaDB for local e sem TLS, comente o bloco `tls { ... }` dentro de
`mysql { }` nesse mesmo arquivo.

```bash
ln -s ../mods-available/sql /etc/freeradius/3.0/mods-enabled/sql
```

Em `/etc/freeradius/3.0/sites-enabled/default`, as entradas `-sql` das seções
`authorize`, `accounting` e `post-auth` já passam a valer com o módulo ativo.
Só descomente `sql` na seção `session` se ligar `enviar_simultaneous_use`.

Confira se o dicionário Huawei tem os atributos usados:

```bash
grep -E "Input-Average-Rate|Output-Average-Rate|Qos-Profile-Name" /usr/share/freeradius/dictionary.huawei
```

`/etc/freeradius/3.0/clients.conf`, um bloco para cada NE8000:

```
client ne8000-01 {
    ipaddr = 10.0.0.1
    secret = MESMO_SECRET_CONFIGURADO_NO_NE8000
}
```

## 4. Sincronizador

```bash
install -m 755 ixc_radius_sync.py /usr/local/bin/
install -m 600 ixc-radius-sync.conf.example /etc/ixc-radius-sync.conf
mkdir -p /var/lib/ixc-radius-sync
# edite /etc/ixc-radius-sync.conf (token, senha do banco, pool de bloqueio)
```

Primeiro teste, sem gravar nada:

```bash
ixc_radius_sync.py -c /etc/ixc-radius-sync.conf --simular
ixc_radius_sync.py -c /etc/ixc-radius-sync.conf --mostrar-login LOGIN_DE_UM_CLIENTE
```

Primeira carga real (a trava de queda não atua com a base vazia):

```bash
ixc_radius_sync.py -c /etc/ixc-radius-sync.conf
```

`/etc/systemd/system/ixc-radius-sync.service`:

```
[Unit]
Description=Sincroniza base RADIUS do IXC
After=network-online.target mariadb.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ixc_radius_sync.py -c /etc/ixc-radius-sync.conf
```

`/etc/systemd/system/ixc-radius-sync.timer`:

```
[Unit]
Description=Sincroniza base RADIUS do IXC a cada 10 min

[Timer]
OnBootSec=2min
OnUnitActiveSec=10min

[Install]
WantedBy=timers.target
```

```bash
systemctl daemon-reload && systemctl enable --now ixc-radius-sync.timer
```

## 5. Validar antes de colocar em produção

1. **Velocidade:** escolha um cliente de cada plano. Compare o que o NE8000 recebeu
   do IXC (`display access-user username LOGIN verbose`, nas linhas de taxa ou de
   perfil de QoS) com o que o script gera (`--mostrar-login LOGIN`). Se o IXC mandar
   outro atributo ou outra unidade, ajuste a seção `[huawei]` do arquivo de configuração.
2. **Autenticação local:** `radtest LOGIN SENHA 127.0.0.1 0 testing123` no próprio
   secundário deve voltar `Access-Accept` com os atributos de velocidade.
3. **Failover:** num NE8000 de teste, deixe só o secundário no grupo RADIUS e
   conecte uma ONU.

## Códigos de saída e monitoramento

| código | significado |
|---|---|
| 0 | sincronizou (ou não havia nada a fazer) |
| 1 | IXC fora ou com resposta incompleta: base local mantida |
| 2 | trava de segurança acionada (poucos logins ou queda brusca): nada gravado |
| 3 | erro no banco local (acesso ou gravação): nada gravado |

`/var/lib/ixc-radius-sync/ultimo_sucesso` guarda o horário (epoch) e o número de
logins da última sincronização boa. Monitore esse arquivo no Zabbix ou em outra
ferramenta para ser avisado se a cópia ficar velha.
