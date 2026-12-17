#!/usr/bin/env python3
"""
ixc_radius_sync.py — Sincroniza a base RADIUS do IXC Provedor para um FreeRADIUS
secundário autônomo (MariaDB/MySQL, schema padrão do FreeRADIUS 3.x).

O que ele faz, a cada execução:
  1. Baixa pela API do IXC: logins (radusuarios), planos (radgrupos) e
     status dos contratos (cliente_contrato).
  2. Monta o estado desejado das tabelas radcheck, radreply, radusergroup e
     radgroupreply (atributos Huawei para o NE8000).
  3. Confere travas de segurança (queda brusca no número de logins, etc.).
  4. Substitui o conteúdo dessas tabelas numa ÚNICA transação: o FreeRADIUS
     continua vendo a base antiga até o COMMIT, e se algo falhar nada muda.

Se o IXC estiver fora do ar, o script só registra o erro e sai com código 1:
a base local fica intacta e o FreeRADIUS continua autenticando com ela.

Uso:
  python3 ixc_radius_sync.py -c /etc/ixc-radius-sync.conf            # sincroniza
  python3 ixc_radius_sync.py -c /etc/ixc-radius-sync.conf --simular  # só mostra o que faria
  python3 ixc_radius_sync.py -c ... --mostrar-login fulano           # atributos de um login

Dependência no Debian 13:  apt install python3-pymysql
"""

import argparse
import base64
import configparser
import fcntl
import ipaddress
import http.client
import json
import logging
import os
import re
import ssl
import sys
import time
import urllib.parse

VERSAO = "2026.12.17-2"

log = logging.getLogger("ixc-radius-sync")

# Linhas gravadas por este script levam este prefixo nos nomes de grupo,
# para não misturar com grupos criados à mão no FreeRADIUS.
PREFIXO_GRUPO = "ixc_"


# --------------------------------------------------------------------------
# Cliente da API IXC (somente leitura)
# --------------------------------------------------------------------------
class IXCErro(Exception):
    pass


class IXCClient:
    def __init__(self, host, token, verificar_ssl=True, timeout=120, ip_origem=None, rp=1000):
        host = host.rstrip("/")
        if not host.startswith(("http://", "https://")):
            host = "https://" + host
        u = urllib.parse.urlparse(host + "/webservice/v1")
        self.https, self.netloc, self.prefixo = u.scheme == "https", u.netloc, u.path
        self.headers = {
            "Authorization": "Basic " + base64.b64encode(token.encode()).decode(),
            "Content-Type": "application/json",
            "ixcsoft": "listar",
        }
        self.timeout, self.ip_origem, self.rp = timeout, ip_origem, rp
        self.ctx = ssl.create_default_context() if verificar_ssl else ssl._create_unverified_context()

    def _post(self, tabela, corpo):
        origem = (self.ip_origem, 0) if self.ip_origem else None
        try:
            if self.https:
                conn = http.client.HTTPSConnection(self.netloc, timeout=self.timeout,
                                                   context=self.ctx, source_address=origem)
            else:
                conn = http.client.HTTPConnection(self.netloc, timeout=self.timeout, source_address=origem)
            conn.request("POST", f"{self.prefixo}/{tabela}", body=json.dumps(corpo).encode(),
                         headers=self.headers)
            r = conn.getresponse()
            texto = r.read().decode("utf-8", errors="replace")
            conn.close()
        except OSError as e:
            raise IXCErro(f"falha de conexão com o IXC: {e}") from None
        try:
            texto = texto.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
        if r.status >= 400:
            raise IXCErro(f"HTTP {r.status} em {tabela}: {texto[:200]}")
        try:
            dados = json.loads(texto)
        except json.JSONDecodeError:
            limpo = re.sub(r"<[^>]+>", "", texto).strip()
            raise IXCErro(f"resposta inválida em {tabela}: {limpo[:200]}") from None
        if isinstance(dados, dict) and dados.get("type") == "error":
            raise IXCErro(f"erro da API em {tabela}: {dados.get('message')}")
        return dados

    def listar_tudo(self, tabela):
        """Baixa a tabela inteira. Falha (exceção) se não conseguir TODAS as páginas."""
        registros, pagina, total = [], 1, None
        while True:
            dados = self._post(tabela, {
                "qtype": f"{tabela}.id", "query": "0", "oper": ">",
                "page": str(pagina), "rp": str(self.rp),
                "sortname": f"{tabela}.id", "sortorder": "asc",
            })
            lote = dados.get("registros") or []
            if total is None:
                total = int(dados.get("total") or 0)
            registros.extend(lote)
            if not lote or len(registros) >= total:
                break
            pagina += 1
        if len(registros) < total:
            raise IXCErro(f"{tabela}: recebi {len(registros)} de {total} registros (resposta incompleta)")
        return registros


# --------------------------------------------------------------------------
# Conversão IXC -> FreeRADIUS
# --------------------------------------------------------------------------
def velocidade_bps(valor, base=1024):
    """Converte a velocidade do plano do IXC em bits/s.
    O IXC usa base 1024: '800M' -> 800*1024*1024 = 838860800 (NE8000 mostra 838861 kbps).
    Sem sufixo = kbps. '' -> None."""
    v = str(valor or "").strip().upper().replace(" ", "").replace(",", ".")
    if not v:
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMG]?)(?:BPS|B)?", v)
    if not m:
        return None
    mult = {"": base, "K": base, "M": base ** 2, "G": base ** 3}[m.group(2)]
    return int(round(float(m.group(1)) * mult))


def _mt(v):
    """Campo de velocidade do IXC no formato do Mikrotik (texto como no IXC, vazio = 0)."""
    t = str(v or "").strip().replace(" ", "")
    return t if t else "0"


def mikrotik_rate_limit(plano):
    """Monta o Mikrotik-Rate-Limit igual ao IXC:
    'up/down burst_up/burst_down th_up/th_down tempo_up/tempo_down  prioridade garantia_up/garantia_down'
    Ex.: '275M/275M 0/0 0/0 0/0  1 0/0'"""
    up, down = _mt(plano.get("upload")), _mt(plano.get("download"))
    if up == "0" and down == "0":
        return ""
    g = plano.get
    return (f"{up}/{down} "
            f"{_mt(g('upload_busrt'))}/{_mt(g('download_busrt'))} "
            f"{_mt(g('upload_busrt_th'))}/{_mt(g('download_busrt_th'))} "
            f"{_mt(g('upload_busrt_time'))}/{_mt(g('download_busrt_time'))}  "
            f"{str(g('prioridade') or '').strip() or '8'} "
            f"{_mt(g('garantia_upload'))}/{_mt(g('garantia_download'))}")


def sim(v):
    return str(v or "").strip().upper() == "S"


def flag(v, herdado):
    """S = sim, N = não, H = herdar da configuração geral (valor de 'herdado')."""
    t = str(v or "").strip().upper()
    if t == "S":
        return True
    if t == "H":
        return herdado
    return False


def valor(v):
    """Texto do campo, tratando os 'vazios' do IXC ('', '0', '0.0.0.0') como vazio."""
    t = str(v or "").strip()
    return "" if t in ("0", "0.0.0.0", "::", "NULL") else t


class Conversor:
    def __init__(self, cfg):
        s = cfg["politica"]
        self.status_liberados = {x.strip().upper() for x in s.get("status_liberados", "A").split(",") if x.strip()}
        self.status_bloqueio = {x.strip().upper() for x in s.get("status_bloqueio", "CM,CA,FA").split(",") if x.strip()}
        self.pool_bloqueio = s.get("pool_bloqueio", "").strip()
        # status_internet -> pool específico (ex.: AA = pool_aguardando_assinatura)
        self.pool_por_status = ({k.strip().upper(): v.strip() for k, v in cfg["pool_por_status"].items() if v.strip()}
                                if cfg.has_section("pool_por_status") else {})
        self.bloqueio_manter_velocidade = s.getboolean("bloqueio_manter_velocidade", True)
        self.vincular_mac = s.getboolean("vincular_mac", False)
        self.exigir_contrato = s.getboolean("exigir_contrato", True)
        self.simultaneous_use = s.getboolean("enviar_simultaneous_use", False)
        # Como tratar o valor "H" (herdar da configuração geral do IXC) nos campos S/N/H
        self.herdado = {
            "ip": s.getboolean("herdado_fixar_ip", True),
            "ipv6": s.getboolean("herdado_fixar_ipv6", False),
            "mac": s.getboolean("herdado_relacionar_mac", False),
        }
        self.pool_com_ip_fixo = s.getboolean("enviar_pool_com_ip_fixo", False)
        self.enviar_pool = s.getboolean("enviar_framed_pool", False)
        self.ip_somente_publico = s.getboolean("ip_fixo_somente_publico", True)
        # Código do pool no IXC (pool_radius / radgrupos.id_pool) -> nome do pool no NE8000
        self.mapa_pools = dict(cfg["pools"]) if cfg.has_section("pools") else {}
        self.estat = {}
        self.interim = s.get("acct_interim_interval", "1200").strip()
        h = cfg["huawei"]
        self.usar_perfil_nome = h.getboolean("usar_nome_perfil_quando_definido", True)
        self.base_vel = h.getint("base_velocidade", 1024)
        self.attr_up = h.get("atributo_upload", "Huawei-Input-Average-Rate")
        self.attr_down = h.get("atributo_download", "Huawei-Output-Average-Rate")
        self.attr_perfil = h.get("atributo_perfil", "Huawei-Qos-Profile-Name")
        self.extras_grupo = [l.strip() for l in h.get("atributos_extras", "").splitlines() if l.strip()]
        m = cfg["mikrotik"]
        self.mt_enviar = m.getboolean("enviar_rate_limit", True)
        self.mt_attr = m.get("atributo_rate_limit", "Mikrotik-Rate-Limit")
        self.wispr_enviar = m.getboolean("enviar_wispr", True)
        self.avisos = {}

    def avisar(self, chave, msg):
        self.avisos.setdefault(chave, [0, msg])[0] += 1

    def nome_pool(self, codigo, origem):
        """Converte o código do pool do IXC no nome usado no NE8000 (seção [pools]).
        Código numérico sem equivalência: não envia pool e avisa."""
        if not codigo:
            return ""
        k = f"{origem}={codigo}"
        self.estat[k] = self.estat.get(k, 0) + 1
        if codigo in self.mapa_pools:
            return self.mapa_pools[codigo].strip()
        if codigo.isdigit():
            self.avisar(f"pool_{origem}_{codigo}",
                        f"{origem}={codigo} sem nome na seção [pools] (Framed-Pool não enviado)")
            return ""
        return codigo   # já é um nome

    def grupo_plano(self, plano):
        """Atributos de resposta de um plano (radgroupreply)."""
        nome = f"{PREFIXO_GRUPO}plano_{plano['id']}"
        attrs = []
        perfil = str(plano.get("nome_perfil_router_huawei") or "").strip()
        if self.usar_perfil_nome and sim(plano.get("usa_perfil_huawei")) and perfil:
            attrs.append((self.attr_perfil, ":=", perfil))
        else:
            up = velocidade_bps(plano.get("upload"), self.base_vel)
            down = velocidade_bps(plano.get("download"), self.base_vel)
            if up is None or down is None:
                self.avisar(f"vel_{plano['id']}", f"plano {plano['id']} ({plano.get('grupo')}): "
                            f"velocidade não reconhecida up={plano.get('upload')!r} down={plano.get('download')!r}")
            if up:
                attrs.append((self.attr_up, ":=", str(up)))
            if down:
                attrs.append((self.attr_down, ":=", str(down)))
        # Mikrotik: mesma string que o IXC monta (o NE8000 ignora; o Mikrotik ignora os Huawei)
        if self.mt_enviar:
            rl = mikrotik_rate_limit(plano)
            if rl:
                attrs.append((self.mt_attr, ":=", rl))
        if self.wispr_enviar:
            up = velocidade_bps(plano.get("upload"), self.base_vel)
            down = velocidade_bps(plano.get("download"), self.base_vel)
            if up:
                attrs.append(("WISPr-Bandwidth-Max-Up", ":=", str(up)))
            if down:
                attrs.append(("WISPr-Bandwidth-Max-Down", ":=", str(down)))
        if self.interim and self.interim != "0":
            attrs.append(("Acct-Interim-Interval", ":=", self.interim))
        pool_plano = self.nome_pool(valor(plano.get("id_pool")), "radgrupos.id_pool") if self.enviar_pool else ""
        if pool_plano:
            # "=" só adiciona se o login não tiver pool próprio (o do login tem prioridade)
            attrs.append(("Framed-Pool", "=", pool_plano))
        for linha in self.extras_grupo:
            m = re.fullmatch(r"([\w-]+)\s*(:=|=|\+=)\s*(.+)", linha)
            if m:
                attrs.append((m.group(1), m.group(2), m.group(3).strip().strip('"')))
        return nome, attrs

    def montar(self, logins, planos, contratos):
        planos_por_id = {str(p["id"]): p for p in planos}
        status_contrato = {str(c["id"]): str(c.get("status_internet") or "").strip().upper() for c in contratos}

        radcheck, radreply, radusergroup, radgroupreply = [], [], [], []
        grupos_usados = set()
        pools_restricao = {}
        cont = {"exportados": 0, "bloqueados": 0, "ignorados_inativos": 0, "ignorados_outros": 0}
        vistos = set()

        for u in logins:
            login = str(u.get("login") or "").strip()
            senha = str(u.get("senha") or "")
            if not login:
                cont["ignorados_outros"] += 1
                continue
            if login in vistos:
                self.avisar("dup", "logins duplicados no IXC (mantido o primeiro)")
                cont["ignorados_outros"] += 1
                continue
            if not sim(u.get("ativo")):
                cont["ignorados_inativos"] += 1
                continue
            if str(u.get("autenticacao") or "L").upper() != "L":
                self.avisar(f"aut_{u.get('autenticacao')}",
                            f"tipo de autenticação {u.get('autenticacao')!r} não tratado (login ignorado)")
                cont["ignorados_outros"] += 1
                continue
            if sim(u.get("senha_md5")):
                self.avisar("md5", "logins com senha_md5=S ignorados (só a senha em texto é suportada)")
                cont["ignorados_outros"] += 1
                continue

            st = status_contrato.get(str(u.get("id_contrato")))
            if st is None and self.exigir_contrato:
                self.avisar("sem_contrato", "logins sem contrato encontrado (ignorados)")
                cont["ignorados_outros"] += 1
                continue

            # Pool de restrição: primeiro o específico do status, depois o pool_bloqueio geral
            pool_restricao = self.pool_por_status.get(st) if st else None
            bloqueado = st in self.status_bloqueio or pool_restricao is not None
            if bloqueado and not pool_restricao:
                pool_restricao = self.pool_bloqueio
            if st is not None and not bloqueado and st not in self.status_liberados:
                self.avisar(f"st_{st}", f"contrato com status_internet={st!r} (login não exportado)")
                cont["ignorados_outros"] += 1
                continue
            if bloqueado and not pool_restricao:
                cont["bloqueados"] += 1      # sem pool definido para esse status: não autentica
                self.avisar(f"rec_{st}", f"contrato com status_internet={st!r} recusado (sem pool definido)")
                continue

            vistos.add(login)
            radcheck.append((login, "Cleartext-Password", ":=", senha))

            sim_uso = str(u.get("login_simultaneo") or "").strip()
            if self.simultaneous_use and sim_uso.isdigit() and int(sim_uso) > 0:
                radcheck.append((login, "Simultaneous-Use", ":=", sim_uso))

            mac = valor(u.get("mac"))
            if self.vincular_mac and mac and flag(u.get("relacionar_mac_ao_login"), self.herdado["mac"]):
                radcheck.append((login, "Calling-Station-Id", "==", mac))

            plano = planos_por_id.get(str(u.get("id_grupo")))

            if bloqueado:
                # Igual ao IXC: pool de restrição + velocidade do plano; sem IP fixo e sem IPv6
                cont["bloqueados"] += 1
                grupo = f"{PREFIXO_GRUPO}restricao_{re.sub(r'[^A-Za-z0-9_-]', '_', pool_restricao)}"
                radusergroup.append((login, grupo, 1))
                grupos_usados.add(grupo)
                pools_restricao[grupo] = pool_restricao
                k = f"restrição status={st} -> pool {pool_restricao}"
                self.estat[k] = self.estat.get(k, 0) + 1
                if plano and self.bloqueio_manter_velocidade:
                    gp = f"{PREFIXO_GRUPO}plano_{plano['id']}"
                    radusergroup.append((login, gp, 2))
                    grupos_usados.add(gp)
                continue

            ip = valor(u.get("ip"))
            ip_fixo = False
            if ip:
                fx = str(u.get("fixar_ip") or "").strip().upper() or "?"
                try:
                    publico = ipaddress.ip_address(ip).is_global
                except ValueError:
                    publico = None
                tipo = "público" if publico else ("privado/CGNAT" if publico is False else "inválido")
                k = f"IP cadastrado {tipo}, fixar_ip={fx}"
                self.estat[k] = self.estat.get(k, 0) + 1
                ip_fixo = (publico is not None
                           and flag(u.get("fixar_ip"), self.herdado["ip"])
                           and (publico or not self.ip_somente_publico))
                if publico is None:
                    self.avisar("ip_inv", "logins com IP inválido no cadastro (IP não enviado)")
            if ip_fixo:
                radreply.append((login, "Framed-IP-Address", ":=", ip))
            if self.enviar_pool:
                pool = self.nome_pool(valor(u.get("pool_radius")), "pool_radius")
                if pool and (self.pool_com_ip_fixo or not ip_fixo):
                    radreply.append((login, "Framed-Pool", ":=", pool))
            # IPv6: PD (prefixo da LAN) -> Delegated-IPv6-Prefix ; Framed (WAN) -> Framed-IPv6-Prefix
            for campo, campo_fixar, atributo in (
                    ("pd_ipv6", "fixar_ipv6", "Delegated-IPv6-Prefix"),
                    ("framed_pd_ipv6", "framed_fixar_ipv6", "Framed-IPv6-Prefix")):
                pfx = valor(u.get(campo))
                fx6 = str(u.get(campo_fixar) or "").strip().upper() or "?"
                if pfx:
                    k = f"{campo} preenchido, {campo_fixar}={fx6}"
                    self.estat[k] = self.estat.get(k, 0) + 1
                    if flag(u.get(campo_fixar), self.herdado["ipv6"]):
                        radreply.append((login, atributo, ":=", pfx))
                elif fx6 == "S":
                    k = f"{campo_fixar}=S mas {campo} vazio (nada a enviar)"
                    self.estat[k] = self.estat.get(k, 0) + 1

            if plano:
                grupo = f"{PREFIXO_GRUPO}plano_{plano['id']}"
                radusergroup.append((login, grupo, 1))
                grupos_usados.add(grupo)
            else:
                self.avisar("sem_plano", "logins sem plano (radgrupos) encontrado: autenticam sem limite de velocidade")
            cont["exportados"] += 1

        for p in planos:
            nome, attrs = self.grupo_plano(p)
            if nome in grupos_usados:
                radgroupreply.extend((nome, a, op, v) for a, op, v in attrs)
        for grupo, pool in sorted(pools_restricao.items()):
            radgroupreply.append((grupo, "Framed-Pool", ":=", pool))
            # garante que o FreeRADIUS processe também o grupo do plano (velocidade)
            radgroupreply.append((grupo, "Fall-Through", "=", "Yes"))
            if self.interim and self.interim != "0":
                radgroupreply.append((grupo, "Acct-Interim-Interval", ":=", self.interim))

        return {"radcheck": radcheck, "radreply": radreply,
                "radusergroup": radusergroup, "radgroupreply": radgroupreply}, cont


# --------------------------------------------------------------------------
# Banco local
# --------------------------------------------------------------------------
def conectar_mysql(cfg):
    import pymysql  # apt install python3-pymysql
    d = cfg["mysql"]
    return pymysql.connect(host=d.get("host", "localhost"), port=d.getint("porta", 3306),
                           user=d["usuario"], password=d["senha"], database=d.get("banco", "radius"),
                           charset="utf8mb4", autocommit=False), "%s"


def contar_logins_atuais(conn):
    cur = conn.cursor()
    cur.execute("SELECT COUNT(DISTINCT username) FROM radcheck WHERE attribute='Cleartext-Password'")
    return int(cur.fetchone()[0])


def gravar(conn, ph, estado):
    """Troca todo o conteúdo gerado pelo IXC numa transação única."""
    cur = conn.cursor()
    try:
        # radcheck e radreply pertencem inteiramente a este script (não cadastre usuários
        # à mão nelas). Em radusergroup/radgroupreply só mexe nos grupos com prefixo ixc_.
        cur.execute("DELETE FROM radreply")
        cur.execute("DELETE FROM radcheck")
        n = len(PREFIXO_GRUPO)
        cur.execute(f"DELETE FROM radusergroup WHERE SUBSTR(groupname, 1, {n}) = {ph}", (PREFIXO_GRUPO,))
        cur.execute(f"DELETE FROM radgroupreply WHERE SUBSTR(groupname, 1, {n}) = {ph}", (PREFIXO_GRUPO,))
        cur.executemany(f"INSERT INTO radcheck (username, attribute, op, value) VALUES ({ph},{ph},{ph},{ph})",
                        estado["radcheck"])
        cur.executemany(f"INSERT INTO radreply (username, attribute, op, value) VALUES ({ph},{ph},{ph},{ph})",
                        estado["radreply"])
        cur.executemany(f"INSERT INTO radusergroup (username, groupname, priority) VALUES ({ph},{ph},{ph})",
                        estado["radusergroup"])
        cur.executemany(f"INSERT INTO radgroupreply (groupname, attribute, op, value) VALUES ({ph},{ph},{ph},{ph})",
                        estado["radgroupreply"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Sincroniza a base RADIUS do IXC para um FreeRADIUS local.")
    ap.add_argument("-c", "--config", default="/etc/ixc-radius-sync.conf")
    ap.add_argument("--versao", action="version", version=f"ixc_radius_sync.py {VERSAO}")
    ap.add_argument("--simular", action="store_true", help="Baixa e converte, mas não grava no banco")
    ap.add_argument("--forcar", action="store_true", help="Ignora a trava de queda brusca de logins")
    ap.add_argument("--mostrar-login", metavar="LOGIN", help="Mostra os atributos gerados para um login")
    a = ap.parse_args()

    cfg = configparser.ConfigParser(interpolation=None)
    if not cfg.read(a.config, encoding="utf-8"):
        sys.exit(f"Arquivo de configuração não encontrado: {a.config}")
    for sec in ("ixc", "mysql", "politica", "huawei", "mikrotik", "seguranca", "pools", "pool_por_status"):
        if not cfg.has_section(sec):
            cfg.add_section(sec)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler()] + (
            [logging.FileHandler(cfg["seguranca"]["log"])] if cfg["seguranca"].get("log") else []))

    # Evita duas execuções simultâneas (cron sobreposto)
    trava = open(cfg["seguranca"].get("arquivo_trava", "/tmp/ixc-radius-sync.lock"), "w")
    try:
        fcntl.flock(trava, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.warning("outra sincronização ainda está rodando; saindo")
        return 0

    conn = ph = None
    if not (a.simular or a.mostrar_login):
        try:
            conn, ph = conectar_mysql(cfg) if not os.getenv("IXC_SYNC_TESTE_SQLITE") else _sqlite_teste()
            contar_logins_atuais(conn)
        except Exception as e:
            log.error("não consegui acessar o banco local: %s — nada foi feito", e)
            return 3

    log.info("ixc_radius_sync.py versão %s", VERSAO)
    i = cfg["ixc"]
    cli = IXCClient(i["host"], i["token"], verificar_ssl=not i.getboolean("ssl_inseguro", False),
                    ip_origem=i.get("ip_origem") or None, rp=i.getint("registros_por_pagina", 1000))
    t0 = time.time()
    try:
        logins = cli.listar_tudo("radusuarios")
        planos = cli.listar_tudo("radgrupos")
        contratos = cli.listar_tudo("cliente_contrato")
    except IXCErro as e:
        log.error("IXC indisponível ou resposta incompleta: %s — base local mantida como está", e)
        return 1
    log.info("baixados do IXC: %d logins, %d planos, %d contratos (%.1fs)",
             len(logins), len(planos), len(contratos), time.time() - t0)

    conv = Conversor(cfg)
    estado, cont = conv.montar(logins, planos, contratos)
    log.info("resultado: %(exportados)d liberados, %(bloqueados)d bloqueados, "
             "%(ignorados_inativos)d inativos, %(ignorados_outros)d ignorados" % cont)
    for n, msg in conv.avisos.values():
        log.warning("%s: %d", msg, n)
    for k in sorted(conv.estat):
        log.info("estatística (logins liberados): %s: %d", k, conv.estat[k])

    if a.mostrar_login:
        alvo = a.mostrar_login
        grupos = [g for u, g, _ in estado["radusergroup"] if u == alvo]
        print(f"radcheck:      {[(x[1], x[2], x[3] if x[1] != 'Cleartext-Password' else '***') for x in estado['radcheck'] if x[0] == alvo]}")
        print(f"radreply:      {[x[1:] for x in estado['radreply'] if x[0] == alvo]}")
        print(f"grupos:        {grupos}")
        print(f"radgroupreply: {[x for x in estado['radgroupreply'] if x[0] in grupos]}")
        return 0

    novos = len({r[0] for r in estado["radcheck"] if r[1] == "Cleartext-Password"})
    minimo = cfg["seguranca"].getint("minimo_logins", 100)
    if novos < minimo:
        log.error("só %d logins gerados (mínimo configurado: %d) — NÃO gravei nada", novos, minimo)
        return 2

    if a.simular:
        log.info("simulação: gravaria %d radcheck, %d radreply, %d radusergroup, %d radgroupreply",
                 *(len(estado[t]) for t in ("radcheck", "radreply", "radusergroup", "radgroupreply")))
        return 0

    atuais = contar_logins_atuais(conn)
    queda_max = cfg["seguranca"].getfloat("queda_maxima_percentual", 10.0)
    if atuais and not a.forcar and novos < atuais * (1 - queda_max / 100):
        log.error("queda brusca de logins: %d na base local -> %d agora (limite %.0f%%). "
                  "NÃO gravei nada. Confira o IXC e rode com --forcar se estiver correto.",
                  atuais, novos, queda_max)
        return 2

    t1 = time.time()
    try:
        gravar(conn, ph, estado)
    except Exception as e:
        log.error("falha ao gravar no banco local (transação desfeita, base anterior mantida): %s", e)
        return 3
    log.info("base local atualizada: %d -> %d logins (%.1fs)", atuais, novos, time.time() - t1)
    if cfg["seguranca"].get("arquivo_status"):
        with open(cfg["seguranca"]["arquivo_status"], "w") as f:
            f.write(f"{int(time.time())} {novos}\n")
    return 0


def _sqlite_teste():
    """Só para testes locais (IXC_SYNC_TESTE_SQLITE=/caminho/banco.db)."""
    import sqlite3
    return sqlite3.connect(os.environ["IXC_SYNC_TESTE_SQLITE"]), "?"


if __name__ == "__main__":
    sys.exit(main())
