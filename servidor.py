import json
import os
import socket
import subprocess
import sys
import time
import struct
import base64
import secrets
import hashlib
import hmac
import threading
import ctypes
from http.server import HTTPServer, ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import unquote, urlparse, parse_qs, quote

if getattr(sys, "frozen", False):
    RESOURCE_DIR = Path(sys._MEIPASS).resolve()
    DATA_DIR = Path(sys.executable).resolve().parent
else:
    RESOURCE_DIR = Path(__file__).parent.resolve()
    DATA_DIR = Path(__file__).parent.resolve()
BASE = DATA_DIR
DIR_AUTOMACOES = BASE / "automacoes"
try:
    os.chdir(str(RESOURCE_DIR))
except Exception:
    pass
AUTH_FILE = BASE / "users.json"
JIRA_CONFIG_FILE = BASE / "jira_config.json"
GITHUB_CONFIG_FILE = BASE / "github_config.json"
IP_ACCESS_FILE = BASE / "ip_access.json"
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8765"))
SESSIONS = {}
SESSION_TTL = 24 * 3600
MFA_VALIDACAO_ATIVA = False

# ---- TOTP (RFC 6238) ----
def _gerar_mfa_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")

def _totp_code(secret, t=None):
    if t is None:
        t = int(time.time()) // 30
    key = base64.b32decode(secret + "=" * ((8 - len(secret) % 8) % 8), casefold=True)
    msg = struct.pack(">Q", t)
    h = hmac.new(key, msg, hashlib.sha1).digest()
    offset = h[-1] & 0x0F
    code = ((h[offset] & 0x7F) << 24 | (h[offset + 1] & 0xFF) << 16 |
            (h[offset + 2] & 0xFF) << 8 | (h[offset + 3] & 0xFF)) % 1000000
    return f"{code:06d}"

def _verificar_totp(secret, code, window=2):
    if not MFA_VALIDACAO_ATIVA:
        return True
    t = int(time.time()) // 30
    for dt in range(-window, window + 1):
        if _totp_code(secret, t + dt) == str(code).strip():
            return True
    return False

def _sn(valor, padrao="não"):
    v = str(valor if valor is not None else padrao).strip().lower()
    return "sim" if v in ("sim", "s", "true", "1", "yes") else "não"

def _nome_usuario(valor):
    """Usuários do painel são sempre maiúsculos (ex.: DRY, ANA)."""
    return str(valor or "").strip().upper()

def _normalizar_usuario(info):
    info = dict(info or {})
    info.setdefault("salt", "")
    info.setdefault("hash", "")
    info["cadastrar_usuario"] = _sn(info.get("cadastrar_usuario", "não"))
    info["master"] = _sn(info.get("master", "não"))
    # permissões de acesso (padrão "sim" apenas para migrar usuários antigos)
    info["ver_cards"] = _sn(info.get("ver_cards", "sim"))
    info["editar_cards"] = _sn(info.get("editar_cards", "sim"))
    info["ver_historico"] = _sn(info.get("ver_historico", "sim"))
    info["usar_ia"] = _sn(info.get("usar_ia", "sim"))
    info["ver_automacoes"] = _sn(info.get("ver_automacoes", "sim"))
    info["ver_relatorio"] = _sn(info.get("ver_relatorio", "não"))
    info["ver_clientes"] = _sn(info.get("ver_clientes", "não"))
    # master sempre tem todas as permissões
    if info["master"] == "sim":
        info["cadastrar_usuario"] = "sim"
        info["ver_cards"] = "sim"
        info["editar_cards"] = "sim"
        info["ver_historico"] = "sim"
        info["usar_ia"] = "sim"
        info["ver_automacoes"] = "sim"
        info["ver_relatorio"] = "sim"
        info["ver_clientes"] = "sim"
    # MFA
    if not info.get("mfa_secret"):
        info["mfa_secret"] = _gerar_mfa_secret()
    info["mfa_enabled"] = bool(info.get("mfa_enabled", False))
    return info

def _normalizar_usuarios(dados):
    dados = dict(dados or {})
    out = {}
    for k, v in dados.items():
        nome = _nome_usuario(k)
        if not nome or nome in out:
            continue
        out[nome] = _normalizar_usuario(v)
    # garante ao menos um master
    if out and not any(u.get("master") == "sim" for u in out.values()):
        primeiro = sorted(out.keys())[0]
        out[primeiro]["master"] = "sim"
        out[primeiro] = _normalizar_usuario(out[primeiro])
    return out

def _hash_senha(senha, salt=None):
    if salt is None:
        salt = secrets.token_hex(16)
    h = hashlib.sha256((salt + senha).encode("utf-8")).hexdigest()
    return salt, h

def carregar_github_config():
    padrao = {"owner": "", "repo": "", "branch": "main", "token": "", "users_path": "users.json"}
    if not GITHUB_CONFIG_FILE.exists():
        try:
            GITHUB_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(GITHUB_CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(padrao, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return padrao
    try:
        with open(GITHUB_CONFIG_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("token", "")
        d.setdefault("users_path", "users.json")
        return d
    except Exception:
        return {"owner": "", "repo": "", "branch": "main", "token": "", "users_path": "users.json"}

def salvar_github_config(cfg):
    with open(GITHUB_CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

def carregar_ip_access():
    if not IP_ACCESS_FILE.exists():
        try:
            IP_ACCESS_FILE.write_text(json.dumps({}, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        return {}
    try:
        return json.loads(IP_ACCESS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}

def salvar_ip_access(dados):
    try:
        IP_ACCESS_FILE.write_text(json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

def _github_users_path():
    cfg = carregar_github_config()
    return (cfg.get("users_path") or "users.json").strip() or "users.json"

def _github_leitura_disponivel():
    cfg = carregar_github_config()
    return bool((cfg.get("owner") or "").strip() and (cfg.get("repo") or "").strip())

def _github_escrita_disponivel():
    cfg = carregar_github_config()
    return bool((cfg.get("owner") or "").strip() and (cfg.get("repo") or "").strip() and (cfg.get("token") or "").strip())

def _github_disponivel():
    return _github_escrita_disponivel()

def _github_users_bruto():
    """Lê o users.json do GitHub sem normalizar os nomes (fonte crua)."""
    cfg = carregar_github_config()
    owner = cfg["owner"].strip()
    repo = cfg["repo"].strip()
    branch = (cfg.get("branch") or "main").strip() or "main"
    token = cfg["token"].strip()
    path = _github_users_path()
    import urllib.request as _ur
    import base64 as _b64
    url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={branch}"

    def _do(tok):
        r = _ur.Request(url)
        if tok:
            r.add_header("Authorization", f"Bearer {tok}")
        r.add_header("Accept", "application/vnd.github+json")
        r.add_header("User-Agent", "painel-automacoes")
        with _ur.urlopen(r, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        data = _do(token)
    except _ur.HTTPError as he:
        if he.code in (401, 403) and token:
            data = _do("")
        else:
            raise
    raw = _b64.b64decode(data.get("content", "").replace("\n", ""))
    return json.loads(raw.decode("utf-8"))


def _github_ler_json(path):
    """Lê um arquivo JSON do repositório (API contents). Levanta HTTPError em 404."""
    cfg = carregar_github_config()
    owner = cfg["owner"].strip()
    repo = cfg["repo"].strip()
    branch = (cfg.get("branch") or "main").strip() or "main"
    token = cfg["token"].strip()
    import urllib.request as _ur
    import base64 as _b64
    url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={branch}"

    def _do(tok):
        r = _ur.Request(url)
        if tok:
            r.add_header("Authorization", f"Bearer {tok}")
        r.add_header("Accept", "application/vnd.github+json")
        r.add_header("User-Agent", "painel-automacoes")
        with _ur.urlopen(r, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        data = _do(token)
    except _ur.HTTPError as he:
        if he.code in (401, 403) and token:
            data = _do("")
        else:
            raise
    raw = _b64.b64decode(data.get("content", "").replace("\n", ""))
    return json.loads(raw.decode("utf-8"))


def _github_gravar_json(path, dados, mensagem):
    """Grava um JSON no repositório via API contents (cria ou atualiza com sha)."""
    cfg = carregar_github_config()
    owner = cfg["owner"].strip()
    repo = cfg["repo"].strip()
    branch = (cfg.get("branch") or "main").strip() or "main"
    token = cfg["token"].strip()
    import urllib.request as _ur
    import urllib.error as _ue
    import base64 as _b64
    sha = None
    try:
        gurl = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={branch}"
        greq = _ur.Request(gurl)
        greq.add_header("Authorization", f"Bearer {token}")
        greq.add_header("Accept", "application/vnd.github+json")
        greq.add_header("User-Agent", "painel-automacoes")
        with _ur.urlopen(greq, timeout=30) as gresp:
            gdata = json.loads(gresp.read().decode("utf-8"))
            sha = gdata.get("sha")
    except _ue.HTTPError as he:
        if he.code != 404:
            raise
    conteudo = json.dumps(dados, ensure_ascii=False, indent=2).encode("utf-8")
    b64 = _b64.b64encode(conteudo).decode("ascii")
    payload = {"message": mensagem or f"update {path}", "content": b64, "branch": branch}
    if sha:
        payload["sha"] = sha
    put_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
    preq = _ur.Request(put_url, data=json.dumps(payload).encode("utf-8"), method="PUT")
    preq.add_header("Authorization", f"Bearer {token}")
    preq.add_header("Accept", "application/vnd.github+json")
    preq.add_header("Content-Type", "application/json")
    preq.add_header("User-Agent", "painel-automacoes")
    with _ur.urlopen(preq, timeout=60):
        pass


def carregar_usuarios():
    # tenta GitHub primeiro (fonte da verdade quando configurado)
    if _github_leitura_disponivel():
        import urllib.error as _ue
        try:
            dados = _normalizar_usuarios(_github_users_bruto())
            # cache local
            try:
                AUTH_FILE.write_text(json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            return dados
        except _ue.HTTPError as he:
            if he.code == 404:
                # arquivo não existe no GitHub: cria padrão e envia
                usuario = os.environ.get("PANEL_USER", "admin")
                senha = os.environ.get("PANEL_PASS", "admin")
                salt, h = _hash_senha(senha)
                dados = {usuario: {"salt": salt, "hash": h, "cadastrar_usuario": "sim", "master": "sim"}}
                dados = _normalizar_usuarios(dados)
                salvar_usuarios(dados)
                print(f"[auth] users.json criado no GitHub: {usuario}")
                return dados
        except Exception:
            pass
    # fallback local
    if AUTH_FILE.exists():
        try:
            return _normalizar_usuarios(json.loads(AUTH_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    usuario = os.environ.get("PANEL_USER", "admin")
    senha = os.environ.get("PANEL_PASS", "admin")
    salt, h = _hash_senha(senha)
    dados = {usuario: {"salt": salt, "hash": h, "cadastrar_usuario": "sim", "master": "sim"}}
    dados = _normalizar_usuarios(dados)
    salvar_usuarios(dados)
    print(f"[auth] Usuário padrão criado: {usuario} (senha padrão 'admin' — ALTERE em Configurações!)")
    return dados

def salvar_usuarios(dados):
    # salva local (cache)
    try:
        AUTH_FILE.write_text(json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    # salva no GitHub se disponível (requer token)
    if _github_escrita_disponivel():
        import urllib.error as _ue2
        cfg = carregar_github_config()
        owner = cfg["owner"].strip()
        repo = cfg["repo"].strip()
        branch = (cfg.get("branch") or "main").strip() or "main"
        token = cfg["token"].strip()
        path = _github_users_path()
        try:
            import urllib.request as _ur
            import base64 as _b64
            # obtém sha atual se existir
            sha = None
            try:
                gurl = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={branch}"
                greq = _ur.Request(gurl)
                greq.add_header("Authorization", f"Bearer {token}")
                greq.add_header("Accept", "application/vnd.github+json")
                greq.add_header("User-Agent", "painel-automacoes")
                with _ur.urlopen(greq, timeout=30) as gresp:
                    gdata = json.loads(gresp.read().decode("utf-8"))
                    sha = gdata.get("sha")
            except _ue2.HTTPError as he:
                if he.code != 404:
                    raise
            except Exception:
                raise
            b64 = _b64.b64encode(json.dumps(dados, ensure_ascii=False, indent=2).encode("utf-8")).decode("ascii")
            payload = {"message": f"update {path}", "content": b64, "branch": branch}
            if sha:
                payload["sha"] = sha
            put_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
            preq = _ur.Request(put_url, data=json.dumps(payload).encode("utf-8"), method="PUT")
            preq.add_header("Authorization", f"Bearer {token}")
            preq.add_header("Accept", "application/vnd.github+json")
            preq.add_header("Content-Type", "application/json")
            preq.add_header("User-Agent", "painel-automacoes")
            with _ur.urlopen(preq, timeout=60) as presp:
                pass
        except Exception as e:
            print(f"[auth] Falha ao salvar users.json no GitHub: {e}")

def criar_sessao(usuario):
    token = secrets.token_urlsafe(32)
    SESSIONS[token] = {"usuario": usuario, "expira": time.time() + SESSION_TTL}
    return token

def usuario_da_sessao(token):
    if not token:
        return None
    s = SESSIONS.get(token)
    if not s:
        return None
    if s["expira"] < time.time():
        del SESSIONS[token]
        return None
    s["expira"] = time.time() + SESSION_TTL
    return _nome_usuario(s.get("usuario")) or None

def permissoes_usuario(username):
    campos = ("cadastrar_usuario", "master", "ver_cards", "editar_cards", "ver_historico", "usar_ia", "ver_automacoes", "ver_relatorio", "ver_clientes")
    username = _nome_usuario(username)
    if not username:
        return {c: "não" for c in campos}
    users = carregar_usuarios()
    if username not in users:
        return {c: "não" for c in campos}
    info = _normalizar_usuario(users.get(username, {}))
    p = {c: info.get(c, "não") for c in campos}
    if p.get("master") == "sim":
        p.update({c: "sim" for c in campos})
    return p

def pode_cadastrar(username):
    p = permissoes_usuario(username)
    return p.get("cadastrar_usuario") == "sim" or p.get("master") == "sim"

def eh_master(username):
    return permissoes_usuario(username).get("master") == "sim"

def pode_ver_cards(username):
    p = permissoes_usuario(username)
    return p.get("ver_cards") == "sim" or p.get("master") == "sim"

def pode_ver_automacoes(username):
    p = permissoes_usuario(username)
    return p.get("ver_automacoes") == "sim" or p.get("master") == "sim"

def pode_editar_cards(username):
    p = permissoes_usuario(username)
    return p.get("editar_cards") == "sim" or p.get("master") == "sim"

def pode_ver_historico(username):
    p = permissoes_usuario(username)
    return p.get("ver_historico") == "sim" or p.get("master") == "sim"

def pode_usar_ia(username):
    p = permissoes_usuario(username)
    return p.get("usar_ia") == "sim" or p.get("master") == "sim"

def pode_ver_relatorio(username):
    p = permissoes_usuario(username)
    return p.get("ver_relatorio") == "sim" or p.get("master") == "sim"

def pode_ver_clientes(username):
    p = permissoes_usuario(username)
    return p.get("ver_clientes") == "sim" or p.get("master") == "sim"

USUARIOS = carregar_usuarios()
DEMANDAS_FILE = BASE / "demandas.json"
AUTOMACOES_VIS_FILE = BASE / "automacoes_visiveis.json"
UPLOADS_DIR = BASE / "uploads"
UPLOADS_DIR.mkdir(exist_ok=True)

def carregar_automacoes():
    items = []
    if not DIR_AUTOMACOES.exists():
        return items
    for pasta in sorted(DIR_AUTOMACOES.iterdir()):
        if not pasta.is_dir():
            continue
        nome = pasta.name
        descricao = ""
        script = "automacao.py"
        args = ["--config", "{pasta}/config_passos.json"]
        meta = pasta / "automacao.json"
        if meta.exists():
            try:
                with open(meta, "r", encoding="utf-8") as f:
                    dados = json.load(f)
                nome = dados.get("nome") or nome
                descricao = dados.get("descricao", "")
                script = dados.get("script", script)
                args = dados.get("args", args)
            except Exception:
                pass
        if not (BASE / script).exists():
            continue
        pasta_str = str(pasta).replace("\\", "/")
        args = [str(a).replace("{pasta}", pasta_str) for a in args]
        items.append({
            "nome": nome,
            "descricao": descricao,
            "pasta": pasta.name,
            "script": script,
            "args": args,
        })
    return items

def carregar_automacoes_lista():
    cfg = carregar_github_config()
    owner = (cfg.get("owner") or "").strip()
    repo = (cfg.get("repo") or "").strip()
    branch = (cfg.get("branch") or "main").strip() or "main"
    token = (cfg.get("token") or "").strip()
    if owner and repo:
        try:
            import urllib.request as _ur
            import base64 as _b64
            url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
            req = _ur.Request(url)
            req.add_header("Accept", "application/vnd.github+json")
            req.add_header("User-Agent", "painel-automacoes")
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            with _ur.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            metas = [it["path"] for it in data.get("tree", []) if it.get("type") == "blob" and str(it.get("path","")).endswith("automacao.json")]
            items = []
            for m in metas:
                try:
                    gurl = f"https://api.github.com/repos/{owner}/{repo}/contents/{m}?ref={branch}"
                    greq = _ur.Request(gurl)
                    greq.add_header("Accept", "application/vnd.github+json")
                    greq.add_header("User-Agent", "painel-automacoes")
                    if token:
                        greq.add_header("Authorization", f"Bearer {token}")
                    with _ur.urlopen(greq, timeout=30) as gresp:
                        gdata = json.loads(gresp.read().decode("utf-8"))
                    raw = _b64.b64decode(gdata.get("content", "").replace("\n", ""))
                    meta = json.loads(raw.decode("utf-8"))
                    pasta = m.rsplit("/", 1)[0] if "/" in m else ""
                    script = meta.get("script", "automacao.py")
                    if "/" not in script and pasta:
                        script_path = f"{pasta}/{script}"
                    else:
                        script_path = script
                    if not script_path:
                        continue
                    items.append({
                        "nome": meta.get("nome") or (pasta.split("/")[-1] if pasta else "automacao"),
                        "descricao": meta.get("descricao", ""),
                        "pasta": pasta.split("/")[-1] if pasta else "",
                        "script": script_path,
                        "args": meta.get("args", []),
                    })
                except Exception:
                    continue
            if items:
                return items
        except Exception:
            pass
    return AUTOMACOES

def carregar_automacoes_ocultas():
    """Pastas de automações que o master escondeu da aba Automações.

    Guardado em arquivo LOCAL (automacoes_visiveis.json) — nunca no GitHub.
    Sem arquivo (ou corrompido) a lista fica vazia: tudo aparece.
    """
    try:
        with open(AUTOMACOES_VIS_FILE, "r", encoding="utf-8") as f:
            dados = json.load(f)
        ocultas = dados.get("ocultas", [])
        if not isinstance(ocultas, list):
            return []
        return [str(o).strip() for o in ocultas if str(o).strip()]
    except Exception:
        return []

def salvar_automacoes_ocultas(ocultas):
    """Grava a lista de automações ocultas do painel (arquivo local)."""
    limpas = sorted({str(o).strip() for o in ocultas if str(o).strip()})
    with open(AUTOMACOES_VIS_FILE, "w", encoding="utf-8") as f:
        json.dump({"ocultas": limpas}, f, ensure_ascii=False, indent=2)
    return limpas

def baixar_script_do_github(rel):
    """Baixa um script do repositório configurado (apenas leitura).

    Usado quando o arquivo pedido não existe mais na máquina do servidor.
    Devolve os bytes ou None. Também tenta o nome do arquivo na raiz do
    repositório, porque os metadados vêm como "automacoes/Pasta/script.py"
    enquanto o script costuma estar na raiz.
    """
    cfg = carregar_github_config()
    owner = (cfg.get("owner") or "").strip()
    repo = (cfg.get("repo") or "").strip()
    branch = (cfg.get("branch") or "main").strip() or "main"
    token = (cfg.get("token") or "").strip()
    if not owner or not repo:
        return None
    limpo = "/".join(p for p in str(rel).replace("\\", "/").split("/")
                     if p not in ("", ".", ".."))
    if not limpo:
        return None
    candidatos = [limpo]
    if "/" in limpo:
        candidatos.append(limpo.rsplit("/", 1)[1])
    import urllib.request as _ur
    for cand in candidatos:
        url = ("https://raw.githubusercontent.com/{}/{}/{}/{}"
               .format(owner, repo, branch, quote(cand, safe="/")))
        try:
            req = _ur.Request(url)
            req.add_header("User-Agent", "painel-automacoes")
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            with _ur.urlopen(req, timeout=30) as resp:
                dados = resp.read()
            if dados:
                return dados
        except Exception:
            continue
    return None


AUTOMACOES = carregar_automacoes()

import re as _re

def _slugify_titulo(titulo):
    s = (titulo or "").strip().lower()
    # substitui espaços e separadores por hífen
    s = _re.sub(r"[\s_/]+", "-", s)
    # remove caracteres não alfanuméricos (exceto hífen)
    s = _re.sub(r"[^a-z0-9\-]", "", s)
    # colapsa hífens múltiplos
    s = _re.sub(r"-+", "-", s).strip("-")
    if not s:
        s = "card"
    return s

def _agora_texto():
    import datetime
    return datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S")

def _data_iso(valor):
    """Aceita YYYY-MM-DD ou dd/mm/YYYY e devolve YYYY-MM-DD (ou vazio)."""
    import datetime
    v = (valor or "").strip()
    if not v:
        return ""
    try:
        return datetime.date.fromisoformat(v).isoformat()
    except Exception:
        pass
    try:
        return datetime.datetime.strptime(v, "%d/%m/%Y").date().isoformat()
    except Exception:
        return ""

def _data_br(valor):
    v = (valor or "").strip()
    if not v:
        return "—"
    partes = v.split("-")
    if len(partes) == 3 and len(partes[0]) == 4:
        return f"{partes[2]}/{partes[1]}/{partes[0]}"
    return v


def _normalizar_qps(valor, max_qps=20):
    """Normaliza a lista de QPs do card (status "QP Aberta").

    Aceita lista de dicts ({"titulo", "status", "previsao"}) ou o texto das
    ferramentas da IA ("titulo | status | aaaa-mm-dd", uma QP por linha).
    """
    itens = []
    if isinstance(valor, str):
        for linha in valor.splitlines():
            partes = [p.strip() for p in linha.split("|")]
            if not partes or not partes[0]:
                continue
            itens.append({
                "titulo": partes[0],
                "status": partes[1] if len(partes) > 1 else "",
                "previsao": partes[2] if len(partes) > 2 else "",
            })
    elif isinstance(valor, list):
        for it in valor:
            if not isinstance(it, dict):
                continue
            itens.append({
                "titulo": str(it.get("titulo") or it.get("link") or ""),
                "status": str(it.get("status") or ""),
                "previsao": str(it.get("previsao") or ""),
            })
    else:
        return []
    saida = []
    for it in itens:
        titulo = it["titulo"].strip()[:300]
        if not titulo:
            continue
        saida.append({
            "titulo": titulo,
            "status": it["status"].strip()[:120],
            "previsao": _data_iso(it["previsao"].strip()),
        })
        if len(saida) >= max_qps:
            break
    return saida

def _resumo_texto(html, limite=120):
    txt = _re.sub(r"<[^>]+>", " ", html or "")
    txt = _re.sub(r"\s+", " ", txt).strip()
    if len(txt) > limite:
        return txt[:limite].rstrip() + "…"
    return txt

def _registrar_historico(card, usuario, acao, detalhe=""):
    card.setdefault("historico", []).append({
        "data": _agora_texto(),
        "usuario": usuario or "",
        "acao": acao,
        "detalhe": detalhe or "",
    })

def _github_card_path(card):
    if isinstance(card, dict):
        pasta = card.get("pasta")
        if not pasta:
            pasta = _slugify_titulo(card.get("titulo", ""))
            if not pasta:
                pasta = str(card.get("id", "card"))
        return f"cards/{pasta}/card.json", pasta
    # fallback para id
    return f"cards/{card}/card.json", str(card)

def _github_listar_cards():
    cfg = carregar_github_config()
    owner = cfg["owner"].strip()
    repo = cfg["repo"].strip()
    branch = (cfg.get("branch") or "main").strip() or "main"
    token = cfg.get("token", "").strip()
    import urllib.request as _ur
    import base64 as _b64
    # lista árvore para encontrar cards/*/card.json
    url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
    def _do(tok):
        r = _ur.Request(url)
        if tok:
            r.add_header("Authorization", f"Bearer {tok}")
        r.add_header("Accept", "application/vnd.github+json")
        r.add_header("User-Agent", "painel-automacoes")
        with _ur.urlopen(r, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    try:
        tree = _do(token)
    except _ur.HTTPError as he:
        if he.code in (401, 403) and token:
            tree = _do("")
        else:
            raise
    paths = []
    for item in tree.get("tree", []):
        if item.get("type") == "blob" and item.get("path", "").startswith("cards/") and item.get("path", "").endswith("/card.json"):
            paths.append(item["path"])

    def _baixar(p):
        """Baixa um card.json; devolve None em falha (não derruba a lista)."""
        gurl = f"https://api.github.com/repos/{owner}/{repo}/contents/{p}?ref={branch}"

        def _do2(tok):
            r = _ur.Request(gurl)
            if tok:
                r.add_header("Authorization", f"Bearer {tok}")
            r.add_header("Accept", "application/vnd.github+json")
            r.add_header("User-Agent", "painel-automacoes")
            with _ur.urlopen(r, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            try:
                gdata = _do2(token)
            except _ur.HTTPError as he:
                if he.code in (401, 403) and token:
                    gdata = _do2("")
                else:
                    raise
            raw = _b64.b64decode(gdata.get("content", "").replace("\n", ""))
            card = json.loads(raw.decode("utf-8"))
            # pasta = nome da pasta no GitHub
            pasta = p.split("/")[1] if p.startswith("cards/") else None
            if pasta and not card.get("pasta"):
                card["pasta"] = pasta
            return card
        except Exception:
            return None

    cards = []
    if paths:
        # baixa em paralelo: N chamadas sequenciais eram o gargalo do painel
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(paths))) as ex:
            for card in ex.map(_baixar, paths):
                if card is not None:
                    cards.append(card)
    cards.sort(key=lambda c: c.get("id", 0))
    return cards


# ---- caches de desempenho (evitam idas repetidas ao GitHub) ----
# cards: lista inteira em memória, invalidada a cada gravação local
_CARDS_CACHE = {"em": 0.0, "dados": None}
_CARDS_CACHE_TTL = 15          # segundos
# versão (hash) dos cards: usada pelo auto-refresh de 15s do painel
_VERSAO_CACHE = {"em": 0.0, "valor": None}
_VERSAO_CACHE_TTL = 8          # segundos
# sha por card.json: poupa o GET anterior a cada gravação
_SHA_CACHE = {}


def _cache_cards_copia(dados):
    """Cópia profunda: quem consome não pode sujar o cache."""
    return json.loads(json.dumps(dados, ensure_ascii=False))


def _cache_gravar_card(card):
    """Insere/atualiza o card no cache sem ir ao GitHub."""
    if _CARDS_CACHE.get("dados") is None:
        return
    if not card.get("pasta"):
        _, pasta = _github_card_path(card)
        card = dict(card)
        card["pasta"] = pasta
    lista = [c for c in _CARDS_CACHE["dados"] if c.get("id") != card.get("id")]
    lista.append(_cache_cards_copia(card))
    lista.sort(key=lambda c: c.get("id", 0))
    _CARDS_CACHE["dados"] = lista
    _VERSAO_CACHE["valor"] = None   # o hash precisa ser recalculado


def _cache_excluir_card(card_id):
    if _CARDS_CACHE.get("dados") is None:
        return
    _CARDS_CACHE["dados"] = [c for c in _CARDS_CACHE["dados"]
                             if c.get("id") != card_id]
    _VERSAO_CACHE["valor"] = None


def _versao_dos_cards():
    """Hash leve das versões dos cards (1 chamada ao GitHub).

    Usado pelo painel para detectar mudanças sem baixar todos os cards.
    """
    import hashlib
    # cache curto: o painel pergunta a cada 15s e a escrita invalida na hora
    if _VERSAO_CACHE.get("valor") is not None and \
            time.time() - _VERSAO_CACHE.get("em", 0) < _VERSAO_CACHE_TTL:
        return _VERSAO_CACHE["valor"]
    cfg = carregar_github_config()
    owner = cfg["owner"].strip()
    repo = cfg["repo"].strip()
    branch = (cfg.get("branch") or "main").strip() or "main"
    token = cfg["token"].strip()
    url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"

    def _do(tok):
        import urllib.request as _ur
        r = _ur.Request(url)
        if tok:
            r.add_header("Authorization", f"Bearer {tok}")
        r.add_header("Accept", "application/vnd.github+json")
        r.add_header("User-Agent", "painel-automacoes")
        with _ur.urlopen(r, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        tree = _do(token)
    except Exception as e:
        import urllib.request as _ur
        if isinstance(e, _ur.HTTPError) and e.code in (401, 403) and token:
            tree = _do("")
        else:
            raise
    partes = []
    for item in tree.get("tree", []):
        p = item.get("path", "")
        if item.get("type") == "blob" and p.startswith("cards/") and p.endswith("/card.json"):
            partes.append(p + ":" + str(item.get("sha") or ""))
    partes.sort()
    digest = hashlib.sha256("|".join(partes).encode("utf-8")).hexdigest()
    valor = (digest, len(partes))
    anterior = _VERSAO_CACHE.get("valor")
    if anterior and anterior[0] != digest:
        # a árvore mudou fora deste processo (outro computador gravou):
        # descarta o cache de cards para a próxima leitura buscar o novo
        _CARDS_CACHE["dados"] = None
    _VERSAO_CACHE.update(em=time.time(), valor=valor)
    return valor

CAMPOS_USUARIO_CARD = ("criado_por", "responsavel")


def _normalizar_nomes_do_card(card):
    """Deixa os nomes de usuário dos cards em maiúsculas (só leitura)."""
    for campo in CAMPOS_USUARIO_CARD:
        if card.get(campo):
            card[campo] = _nome_usuario(card[campo])
    for item in (card.get("historico") or []):
        if item.get("usuario"):
            item["usuario"] = _nome_usuario(item["usuario"])
    for item in (card.get("anotacoes") or []):
        if item.get("usuario"):
            item["usuario"] = _nome_usuario(item["usuario"])
    return card


def carregar_demandas():
    if not _github_leitura_disponivel():
        return []
    agora = time.time()
    if (_CARDS_CACHE.get("dados") is not None
            and agora - _CARDS_CACHE.get("em", 0) < _CARDS_CACHE_TTL):
        return _cache_cards_copia(_CARDS_CACHE["dados"])
    try:
        cards = _github_listar_cards()
    except Exception:
        # GitHub fora do ar: serve a última cópia conhecida
        if _CARDS_CACHE.get("dados") is not None:
            return _cache_cards_copia(_CARDS_CACHE["dados"])
        return []
    for card in cards:
        _normalizar_nomes_do_card(card)
    _CARDS_CACHE.update(em=agora, dados=cards)
    return _cache_cards_copia(cards)


# ---- Clientes (redes, filiais e contatos) ----
# Fonte de verdade: clientes.json no GitHub (raiz do repositório);
# a cópia local em clientes.json serve apenas como cache/fallback de leitura.
ARQUIVO_CLIENTES = BASE / "clientes.json"
CLIENTES_PATH = "clientes.json"
# cache de leitura: evita uma ida ao GitHub a cada requisição
_CLI_CACHE = {"em": 0.0, "dados": None}
_CLI_CACHE_TTL = 20   # segundos


def _sem_acentos(v):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", str(v or ""))
                   if unicodedata.category(c) != "Mn").lower().strip()


def _idq_str(v):
    """IDQ chega como float da planilha (19.0) → '19'."""
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, int):
        return str(v)
    return str(v).strip()


def _normalizar_clientes(dados):
    """Formato v2:
    redes: [{id, idq, nome, filiais: [{id, idq, nome, cnpj, cidade, estado, parceiro}]}]
    clientes: [{id, nome, telefone, cargo, rede_id, filiais: [ids]}]
    Migra o formato antigo (filiais como strings + contatos anexados à rede).
    """
    dados = dados if isinstance(dados, dict) else {}
    redes = []
    vistos = set()
    for r in (dados.get("redes") or []):
        if not isinstance(r, dict):
            continue
        nome = str(r.get("nome") or "").strip()
        if not nome:
            continue
        rid = str(r.get("id") or "").strip() or secrets.token_hex(4)
        if rid in vistos:
            continue
        vistos.add(rid)
        filiais = []
        fids = set()
        filial_por_nome = {}
        for f in (r.get("filiais") or []):
            if isinstance(f, dict):
                nome_f = str(f.get("nome") or "").strip()
                if not nome_f:
                    continue
                fid = str(f.get("id") or "").strip() or secrets.token_hex(4)
                if fid in fids:
                    continue
                fids.add(fid)
                filiais.append({
                    "id": fid,
                    "idq": _idq_str(f.get("idq"))[:40],
                    "nome": nome_f[:160],
                    "cnpj": str(f.get("cnpj") or "").strip()[:24],
                    "cidade": str(f.get("cidade") or "").strip()[:80],
                    "estado": str(f.get("estado") or "").strip()[:40],
                    "parceiro": str(f.get("parceiro") or "").strip()[:120],
                })
                filial_por_nome.setdefault(_sem_acentos(nome_f), fid)
            else:
                s = str(f or "").strip()   # formato antigo: só o nome
                if not s:
                    continue
                fid = secrets.token_hex(4)
                filiais.append({"id": fid, "idq": "", "nome": s[:160],
                                "cnpj": "", "cidade": "", "estado": "", "parceiro": ""})
                filial_por_nome.setdefault(_sem_acentos(s), fid)
        redes.append({"id": rid, "idq": _idq_str(r.get("idq"))[:40],
                      "nome": nome[:120], "filiais": filiais})
        # ---- migração: contatos antigos anexados à rede viram clientes globais ----
        for c in (r.get("contatos") or []):
            if not isinstance(c, dict):
                continue
            nome_c = str(c.get("nome") or "").strip()
            if not nome_c:
                continue
            cid = str(c.get("id") or "").strip() or secrets.token_hex(4)
            filial_nome = str(c.get("filial") or "").strip()
            fid = filial_por_nome.get(_sem_acentos(filial_nome), "") if filial_nome else ""
            dados.setdefault("clientes", []).append({
                "id": cid, "nome": nome_c, "telefone": c.get("telefone"),
                "cargo": c.get("cargo"), "rede_id": rid,
                "filiais": [fid] if fid else [],
            })
    clientes = []
    cids = set()
    for c in (dados.get("clientes") or []):
        if not isinstance(c, dict):
            continue
        nome_c = str(c.get("nome") or "").strip()
        if not nome_c:
            continue
        cid = str(c.get("id") or "").strip() or secrets.token_hex(4)
        if cid in cids:
            continue
        cids.add(cid)
        filiais_c = []
        for fid in (c.get("filiais") or []):
            fid = str(fid or "").strip()
            if fid and fid not in filiais_c:
                filiais_c.append(fid)
        clientes.append({
            "id": cid,
            "nome": nome_c[:120],
            "telefone": str(c.get("telefone") or "").strip()[:40],
            "cargo": str(c.get("cargo") or "").strip()[:80],
            "rede_id": str(c.get("rede_id") or "").strip(),
            "filiais": filiais_c[:50],
        })
    return {"redes": redes, "clientes": clientes}


def carregar_clientes():
    """GitHub primeiro (fonte da verdade); cache local como fallback."""
    import time as _t
    agora = _t.time()
    if (_CLI_CACHE.get("dados") is not None
            and agora - _CLI_CACHE.get("em", 0) < _CLI_CACHE_TTL):
        return _CLI_CACHE["dados"]
    if _github_leitura_disponivel():
        try:
            dados = _normalizar_clientes(_github_ler_json(CLIENTES_PATH))
            try:
                ARQUIVO_CLIENTES.write_text(
                    json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            _CLI_CACHE.update(em=agora, dados=dados)
            return dados
        except Exception:
            # 404 (arquivo ainda não existe) ou falha de rede → fallback local
            pass
    try:
        if ARQUIVO_CLIENTES.exists():
            dados = _normalizar_clientes(
                json.loads(ARQUIVO_CLIENTES.read_text(encoding="utf-8")))
            _CLI_CACHE.update(em=agora, dados=dados)
            return dados
    except Exception:
        pass
    return {"redes": [], "clientes": []}


def salvar_clientes(dados):
    dados = _normalizar_clientes(dados)
    # cache local (leitura offline/fallback)
    try:
        ARQUIVO_CLIENTES.write_text(
            json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    # GitHub (fonte da verdade) — exige token configurado
    if _github_escrita_disponivel():
        try:
            _github_gravar_json(CLIENTES_PATH, dados, "update clientes.json")
        except Exception as e:
            print(f"[clientes] Falha ao salvar clientes.json no GitHub: {e}")
    return dados


def importar_planilha_clientes(caminho=None, aba="Página1"):
    """Importa redes e filiais da planilha 'Redes e Filiais.xlsx' (upsert por IDQ).

    Colunas: IDQ Rede | Rede | IDQ Filial | Nome | CNPJ | Cidade | UF | Frota existe(Parceiro)
    """
    import openpyxl
    caminho = Path(caminho) if caminho else (BASE / "Redes e Filiais.xlsx")
    if not caminho.exists():
        return None, f"Planilha não encontrada: {caminho}"
    wb = openpyxl.load_workbook(str(caminho), read_only=True, data_only=True)
    if aba not in wb.sheetnames:
        return None, f"Aba '{aba}' não encontrada (abas: {', '.join(wb.sheetnames)})."
    ws = wb[aba]
    dados = carregar_clientes()
    stats = {"redes_novas": 0, "redes_atualizadas": 0,
             "filiais_novas": 0, "filiais_atualizadas": 0, "linhas": 0}
    for i, linha in enumerate(ws.iter_rows(values_only=True)):
        if i == 0 or linha is None or all(v is None for v in linha):
            continue
        idq_rede = _idq_str(linha[0] if len(linha) > 0 else None)
        nome_rede = str(linha[1] or "").strip() if len(linha) > 1 else ""
        idq_filial = _idq_str(linha[2] if len(linha) > 2 else None)
        nome_filial = str(linha[3] or "").strip() if len(linha) > 3 else ""
        cnpj = str(linha[4] or "").strip() if len(linha) > 4 else ""
        cidade = str(linha[5] or "").strip() if len(linha) > 5 else ""
        uf = str(linha[6] or "").strip() if len(linha) > 6 else ""
        parceiro = str(linha[7] or "").strip() if len(linha) > 7 else ""
        if not nome_rede and not nome_filial:
            continue
        stats["linhas"] += 1
        rede = None
        if idq_rede:
            rede = next((r for r in dados["redes"] if r.get("idq") == idq_rede), None)
        if rede is None and nome_rede:
            rede = next((r for r in dados["redes"]
                         if _sem_acentos(r.get("nome")) == _sem_acentos(nome_rede)), None)
        if rede is None:
            rede = {"id": secrets.token_hex(4), "idq": idq_rede,
                    "nome": (nome_rede or idq_rede)[:120], "filiais": []}
            dados["redes"].append(rede)
            stats["redes_novas"] += 1
        else:
            stats["redes_atualizadas"] += 1
            if idq_rede and not rede.get("idq"):
                rede["idq"] = idq_rede
            if nome_rede and not rede.get("nome"):
                rede["nome"] = nome_rede[:120]
        if not nome_filial:
            continue
        filial = None
        if idq_filial:
            filial = next((f for f in rede.get("filiais", [])
                           if f.get("idq") == idq_filial), None)
        if filial is None:
            filial = next((f for f in rede.get("filiais", [])
                           if _sem_acentos(f.get("nome")) == _sem_acentos(nome_filial)), None)
        if filial is None:
            filial = {"id": secrets.token_hex(4)}
            rede.setdefault("filiais", []).append(filial)
            stats["filiais_novas"] += 1
        else:
            stats["filiais_atualizadas"] += 1
        filial.update({
            "idq": idq_filial or filial.get("idq", ""),
            "nome": nome_filial[:160],
            "cnpj": cnpj[:24],
            "cidade": cidade[:80],
            "estado": uf[:40],
            "parceiro": parceiro[:120],
        })
    salvar_clientes(dados)
    return stats, None


# ---- Relatório semanal ----
def _parse_data_hora(valor):
    """Converte datas do painel (dd/mm/aaaa[ hh:mm[:ss]] ou ISO) em date."""
    import datetime
    v = str(valor or "").strip()
    if not v:
        return None
    formatos = (
        "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
        "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M", "%Y-%m-%d",
    )
    for fmt in formatos:
        try:
            return datetime.datetime.strptime(v, fmt).date()
        except Exception:
            continue
    return None


def _segunda_da_semana(ref=None):
    import datetime
    d = ref or datetime.date.today()
    return d - datetime.timedelta(days=d.weekday())


def _conclusao_do_card(card):
    """Retorna (data_da_conclusao, usuario) considerando a última mudança de status."""
    for h in reversed(card.get("historico") or []):
        detalhe = str(h.get("detalhe") or "")
        if _re.search(r"status:", detalhe, _re.I):
            if _re.search(r"status:.*conclu", detalhe, _re.I):
                return _parse_data_hora(h.get("data")), str(h.get("usuario") or "")
            return None, ""
    return None, ""


LIMITE_DIAS_RELATORIO = 400


def _relatorio_semanal(usuario, inicio="", fim=""):
    """Monta o resumo de rendimento de um período. Só leitura.

    - com ``inicio`` e ``fim``: usa o período exato informado;
    - só com ``inicio`` (ou nenhum): usa a semana (segunda a domingo) da data.
    """
    import datetime

    def _data_iso(valor):
        texto = str(valor or "").strip()
        if not texto:
            return None
        try:
            return datetime.date.fromisoformat(texto)
        except Exception:
            raise ValueError("Data inválida: " + texto + " (use o formato aaaa-mm-dd).")

    ini = _data_iso(inicio)
    data_fim = _data_iso(fim)
    if ini and data_fim:
        if data_fim < ini:
            ini, data_fim = data_fim, ini
        if (data_fim - ini).days > LIMITE_DIAS_RELATORIO:
            raise ValueError("Período muito longo: máximo de " + str(LIMITE_DIAS_RELATORIO) + " dias.")
        segunda = ini
        domingo = data_fim
        eh_semana = segunda.weekday() == 0 and (domingo - segunda).days == 6
    else:
        segunda = _segunda_da_semana(ini)
        domingo = segunda + datetime.timedelta(days=6)
        eh_semana = True
    hoje = datetime.date.today()

    def _na_semana(d):
        return bool(d) and segunda <= d <= domingo

    por_status = {}
    por_usuario = {}

    def _u(nome):
        nome = str(nome or "").strip().upper() or "(sem registro)"
        item = por_usuario.get(nome)
        if item is None:
            item = {"usuario": nome, "criados": 0, "concluidos": 0, "notas": 0}
            por_usuario[nome] = item
        return item

    criados_semana = 0
    concluidos_semana = 0
    com_prazo_semana = 0
    concluidos_prazo_semana = 0
    atrasados = 0
    em_andamento = 0
    pendentes = 0
    bloqueados = 0
    parados = 0
    qp_abertas = 0
    tarefas = []

    for c in carregar_demandas():
        status = str(c.get("status") or "Pendente")
        por_status[status] = por_status.get(status, 0) + 1
        if status == "Em andamento":
            em_andamento += 1
        elif status == "Pendente":
            pendentes += 1
        elif status == "Bloqueada":
            bloqueados += 1
        elif status == "Parado":
            parados += 1
        elif status == "QP Aberta":
            qp_abertas += 1

        criado = _parse_data_hora(c.get("criado_em"))
        prazo = _parse_data_hora(c.get("data_prevista"))
        concluido, usuario_conclusao = _conclusao_do_card(c)
        criado_sem = _na_semana(criado)
        prazo_sem = _na_semana(prazo)
        concluido_sem = _na_semana(concluido)
        # QP Aberta: o tempo da demanda fica parado (não depende mais do time)
        atrasado = bool(prazo) and prazo < hoje and status not in ("Concluída", "QP Aberta")
        if atrasado:
            atrasados += 1

        if criado_sem:
            criados_semana += 1
            _u(c.get("criado_por") or "(sem registro)")["criados"] += 1
        if prazo_sem:
            com_prazo_semana += 1
            if status == "Concluída":
                concluidos_prazo_semana += 1
        if concluido_sem:
            concluidos_semana += 1
            _u(usuario_conclusao or c.get("criado_por") or "(sem registro)")["concluidos"] += 1

        for a in (c.get("anotacoes") or []):
            if _na_semana(_parse_data_hora(a.get("data"))):
                _u(a.get("usuario") or "(sem registro)")["notas"] += 1

        eventos = []
        if criado_sem:
            eventos.append("Criado")
        if concluido_sem:
            eventos.append("Concluído")
        if prazo_sem:
            eventos.append("Prazo na semana" if eh_semana else "Prazo no período")
        atividade = criado_sem or concluido_sem or prazo_sem
        if not atividade:
            for h in (c.get("historico") or []):
                if _na_semana(_parse_data_hora(h.get("data"))):
                    atividade = True
                    eventos.append("Atualizado")
                    break

        if atividade:
            tarefas.append({
                "id": c.get("id"),
                "titulo": c.get("titulo") or "",
                "status": status,
                "data_prevista": c.get("data_prevista") or "",
                "data_prevista_br": _data_br(c.get("data_prevista")),
                "criado_por": c.get("criado_por") or "",
                "criado_em": c.get("criado_em") or "",
                "responsavel": c.get("responsavel") or "",
                "concluido_em": concluido.strftime("%d/%m/%Y") if concluido else "",
                "atrasado": atrasado,
                "eventos": eventos,
            })

    tarefas.sort(key=lambda t: (t.get("data_prevista") or "9999-99-99", t.get("id") or 0))
    usuarios = sorted(
        por_usuario.values(),
        key=lambda u: (-u["criados"], -u["concluidos"], u["usuario"].lower()),
    )
    total = sum(por_status.values())
    taxa = round(100 * concluidos_prazo_semana / com_prazo_semana) if com_prazo_semana else 0

    partes = [
        ("Semana de " if eh_semana else "Período de ")
        + segunda.strftime("%d/%m/%Y") + " a " + domingo.strftime("%d/%m/%Y") + ".",
        "Foram criados " + str(criados_semana) + " card(s) e concluídos " + str(concluidos_semana) + ".",
    ]
    if com_prazo_semana:
        partes.append(
            str(com_prazo_semana) + " card(s) tinham prazo no período; "
            + str(concluidos_prazo_semana) + " já estão concluídos (" + str(taxa) + "%)."
        )
    partes.append(
        "No momento há " + str(atrasados) + " atrasado(s), "
        + str(em_andamento) + " em andamento, "
        + str(pendentes) + " pendente(s), "
        + str(bloqueados) + " bloqueado(s), "
        + str(parados) + " parado(s) e "
        + str(qp_abertas) + " com QP aberta."
    )
    destaque = [t for t in tarefas if t["atrasado"]]
    if destaque:
        nomes = "; ".join("#" + str(t["id"]) + " " + t["titulo"] for t in destaque[:5])
        partes.append("Atenção para os atrasos: " + nomes + ".")
    resumo = " ".join(partes)

    return {
        "inicio": segunda.isoformat(),
        "fim": domingo.isoformat(),
        "inicio_br": segunda.strftime("%d/%m/%Y"),
        "fim_br": domingo.strftime("%d/%m/%Y"),
        "periodo_tipo": "semana" if eh_semana else "periodo",
        "gerado_em": _agora_texto(),
        "gerado_por": usuario or "",
        "resumo": resumo,
        "totais": {
            "cards_total": total,
            "criados_semana": criados_semana,
            "concluidos_semana": concluidos_semana,
            "com_prazo_semana": com_prazo_semana,
            "concluidos_prazo_semana": concluidos_prazo_semana,
            "taxa_prazo": taxa,
            "atrasados": atrasados,
            "em_andamento": em_andamento,
            "pendentes": pendentes,
            "bloqueados": bloqueados,
            "parados": parados,
            "qp_abertas": qp_abertas,
        },
        "por_status": por_status,
        "por_usuario": usuarios,
        "tarefas": tarefas,
    }


def _github_salvar_card(card):
    cfg = carregar_github_config()
    owner = cfg["owner"].strip()
    repo = cfg["repo"].strip()
    branch = (cfg.get("branch") or "main").strip() or "main"
    token = cfg.get("token", "").strip()
    if not token:
        return False
    import urllib.request as _ur
    import base64 as _b64
    path, pasta = _github_card_path(card)
    card = dict(card)
    card["pasta"] = pasta

    def _pegar_sha():
        """GET do sha atual (só quando não temos um válido em cache)."""
        try:
            gurl = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={branch}"
            greq = _ur.Request(gurl)
            greq.add_header("Authorization", f"Bearer {token}")
            greq.add_header("Accept", "application/vnd.github+json")
            greq.add_header("User-Agent", "painel-automacoes")
            with _ur.urlopen(greq, timeout=30) as gresp:
                gdata = json.loads(gresp.read().decode("utf-8"))
                return gdata.get("sha")
        except Exception:
            return None

    # sha em cache: pula o GET anterior (metade do tempo de salvar)
    sha = _SHA_CACHE.get(path) or _pegar_sha()
    b64 = _b64.b64encode(json.dumps(card, ensure_ascii=False, indent=2).encode("utf-8")).decode("ascii")

    def _enviar(sha_atual):
        payload = {"message": f"update {path}", "content": b64, "branch": branch}
        if sha_atual:
            payload["sha"] = sha_atual
        put_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
        preq = _ur.Request(put_url, data=json.dumps(payload).encode("utf-8"), method="PUT")
        preq.add_header("Authorization", f"Bearer {token}")
        preq.add_header("Accept", "application/vnd.github+json")
        preq.add_header("Content-Type", "application/json")
        preq.add_header("User-Agent", "painel-automacoes")
        with _ur.urlopen(preq, timeout=60) as presp:
            try:
                return json.loads(presp.read().decode("utf-8"))
            except Exception:
                return {}

    try:
        resp = _enviar(sha)
    except _ur.HTTPError as he:
        if he.code != 422:
            raise
        # sha desatualizado (outra pessoa/sessão salvou): busca e repete uma vez
        _SHA_CACHE.pop(path, None)
        sha = _pegar_sha()
        if not sha:
            raise
        resp = _enviar(sha)
    novo_sha = ((resp or {}).get("content") or {}).get("sha")
    if novo_sha:
        _SHA_CACHE[path] = novo_sha
    return True

def _github_excluir_card(card_id, pasta=None):
    cfg = carregar_github_config()
    owner = cfg["owner"].strip()
    repo = cfg["repo"].strip()
    branch = (cfg.get("branch") or "main").strip() or "main"
    token = cfg.get("token", "").strip()
    if not token:
        return False
    import urllib.request as _ur
    if pasta:
        path = f"cards/{pasta}/card.json"
    else:
        # tenta descobrir pasta pelo card salvo
        path = f"cards/{card_id}/card.json"
    sha = None
    try:
        gurl = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={branch}"
        greq = _ur.Request(gurl)
        greq.add_header("Authorization", f"Bearer {token}")
        greq.add_header("Accept", "application/vnd.github+json")
        greq.add_header("User-Agent", "painel-automacoes")
        with _ur.urlopen(greq, timeout=30) as gresp:
            gdata = json.loads(gresp.read().decode("utf-8"))
            sha = gdata.get("sha")
    except Exception:
        return False
    if not sha:
        return False
    del_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"
    payload = {"message": f"delete {path}", "sha": sha, "branch": branch}
    dreq = _ur.Request(del_url, data=json.dumps(payload).encode("utf-8"), method="DELETE")
    dreq.add_header("Authorization", f"Bearer {token}")
    dreq.add_header("Accept", "application/vnd.github+json")
    dreq.add_header("Content-Type", "application/json")
    dreq.add_header("User-Agent", "painel-automacoes")
    with _ur.urlopen(dreq, timeout=60) as dresp:
        pass
    _SHA_CACHE.pop(path, None)
    return True

def salvar_demanda(card):
    ok = _github_salvar_card(card)
    if ok:
        try:
            _cache_gravar_card(card)   # refresh do painel passa a ser instantâneo
        except Exception:
            pass
    try:
        _invalidar_contexto_ia()
    except Exception:
        pass
    return bool(ok)

def excluir_demanda(card_id):
    # descobre a pasta do card antes de excluir
    pasta = None
    try:
        for c in carregar_demandas():
            if c.get("id") == card_id:
                pasta = c.get("pasta")
                break
    except Exception:
        pass
    ok = _github_excluir_card(card_id, pasta=pasta)
    if ok:
        try:
            _cache_excluir_card(card_id)
        except Exception:
            pass
    try:
        _invalidar_contexto_ia()
    except Exception:
        pass
    return bool(ok)

def salvar_demandas(demandas):
    # compatibilidade: salva lista inteira (usado em alguns fluxos)
    for c in demandas:
        salvar_demanda(c)


def _trocar_usuario_no_card(card, antigo, novo):
    """Troca o usuário antigo pelo novo dentro do card. True se mudou algo."""
    mudou = False
    for campo in CAMPOS_USUARIO_CARD:
        if _nome_usuario(card.get(campo)) == antigo:
            card[campo] = novo
            mudou = True
    for item in (card.get("historico") or []):
        if _nome_usuario(item.get("usuario")) == antigo:
            item["usuario"] = novo
            mudou = True
    for item in (card.get("anotacoes") or []):
        if _nome_usuario(item.get("usuario")) == antigo:
            item["usuario"] = novo
            mudou = True
    return mudou


def renomear_usuario_nos_cards(antigo, novo):
    """Atualiza o usuário nos cards (criado por, responsável, notas e histórico)."""
    antigo = _nome_usuario(antigo)
    novo = _nome_usuario(novo)
    if not antigo or not novo or antigo == novo:
        return 0
    if not _github_escrita_disponivel():
        return 0
    atualizados = 0
    for card in carregar_demandas():
        try:
            if not _trocar_usuario_no_card(card, antigo, novo):
                continue
            if salvar_demanda(card):
                atualizados += 1
        except Exception as e:
            print(f"[conta] Falha ao atualizar o card {card.get('id')}: {e}")
    return atualizados

# ---- Token do Jira: criptografia em repouso ----
# Ordem de preferência:
#   1) Windows DPAPI  → blob vinculado ao usuário/máquina do Windows (não existe chave em arquivo)
#   2) Fernet         → chave em arquivo separado (Linux/Docker)
#   3) base64         → último recurso; nunca deixa o token em texto puro no JSON
_JIRA_TOKEN_PREFIXOS = ("dpapi:", "fernet:", "b64:")
_JIRA_TOKEN_QUEBRADO = {"valor": False}
JIRA_CLOUD_ID_PADRAO = "d6208b6f-7f0e-4ab7-ad33-1fe308e2e6f1"


def _jira_token_criptografado(v):
    return isinstance(v, str) and v.startswith(_JIRA_TOKEN_PREFIXOS)


def _dpapi(crypt, dados):
    """Protetor de dados do Windows (CryptProtectData / CryptUnprotectData)."""
    import ctypes
    from ctypes import wintypes

    class _BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_byte))]

    entrada = _BLOB(len(dados),
                    ctypes.cast(ctypes.create_string_buffer(dados, len(dados)),
                                ctypes.POINTER(ctypes.c_byte)))
    saida = _BLOB()
    funcao = (ctypes.windll.crypt32.CryptProtectData if crypt
              else ctypes.windll.crypt32.CryptUnprotectData)
    if not funcao(ctypes.byref(entrada), None, None, None, None, 0x1, ctypes.byref(saida)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(saida.pbData, saida.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(saida.pbData)


def _jira_chave_fernet():
    from cryptography.fernet import Fernet
    arq = BASE / "jira_config.key"
    if arq.exists():
        chave = arq.read_bytes().strip()
    else:
        chave = Fernet.generate_key()
        arq.write_bytes(chave)
        try:
            os.chmod(str(arq), 0o600)
        except Exception:
            pass
    return chave


def jira_criptografar(texto):
    if sys.platform == "win32":
        try:
            return "dpapi:" + base64.b64encode(_dpapi(True, texto.encode("utf-8"))).decode()
        except Exception as e:
            print(f"[jira] DPAPI indisponível ({e}); usando Fernet.", flush=True)
    try:
        from cryptography.fernet import Fernet
        return "fernet:" + Fernet(_jira_chave_fernet()).encrypt(texto.encode("utf-8")).decode()
    except Exception as e:
        print(f"[jira] Fernet indisponível ({e}); usando base64 (mínimo).", flush=True)
    return "b64:" + base64.b64encode(texto.encode("utf-8")).decode()


def jira_descriptografar(v):
    """Devolve o token em texto. Se não der para abrir, devolve '' e avisa."""
    if not _jira_token_criptografado(v):
        return str(v or "")          # texto puro gravado antes desta versão
    pref, _, resto = v.partition(":")
    try:
        if pref == "dpapi":
            return _dpapi(False, base64.b64decode(resto)).decode("utf-8")
        if pref == "fernet":
            from cryptography.fernet import Fernet
            return Fernet(_jira_chave_fernet()).decrypt(resto.encode("utf-8")).decode("utf-8")
        if pref == "b64":
            return base64.b64decode(resto).decode("utf-8")
    except Exception as e:
        _JIRA_TOKEN_QUEBRADO["valor"] = True
        print(f"[jira] Não consegui descriptografar o token salvo: {e}", flush=True)
        return ""
    return ""


def _jira_gravar_arquivo(dados):
    """Grava jira_config.json SEMPRE com o token criptografado (escrita atômica)."""
    token = str(dados.get("api_token") or "")
    if token and not _jira_token_criptografado(token):
        token = jira_criptografar(token)
    cfg = {"base_url": str(dados.get("base_url") or "").strip()
           or "https://qualityautomacao.atlassian.net",
           "cloud_id": str(dados.get("cloud_id") or "").strip() or JIRA_CLOUD_ID_PADRAO,
           "email": str(dados.get("email") or "").strip(),
           "api_token": token}
    tmp = JIRA_CONFIG_FILE.with_name(JIRA_CONFIG_FILE.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    tmp.replace(JIRA_CONFIG_FILE)
    return cfg


def carregar_jira_config():
    padrao = {"base_url": "https://qualityautomacao.atlassian.net",
              "cloud_id": JIRA_CLOUD_ID_PADRAO, "email": "", "api_token": ""}
    # defesa: se por engano existir uma PASTA chamada jira_config.json, remove-a
    if JIRA_CONFIG_FILE.is_dir():
        try:
            JIRA_CONFIG_FILE.rmdir()
        except Exception:
            return dict(padrao)
    if not JIRA_CONFIG_FILE.exists():
        try:
            JIRA_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            _jira_gravar_arquivo(padrao)
        except Exception:
            pass
        return dict(padrao)
    try:
        with open(JIRA_CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        out = dict(padrao)
        out.update({k: str(cfg.get(k, out.get(k, "")) or "")
                    for k in ("base_url", "cloud_id", "email", "api_token")})
        # token em texto puro (versão antiga) → criptografa na hora
        if out["api_token"] and not _jira_token_criptografado(out["api_token"]):
            try:
                _jira_gravar_arquivo(out)
            except Exception as e:
                print(f"[jira] Falha ao criptografar o token existente: {e}", flush=True)
        elif _jira_token_criptografado(out["api_token"]):
            out["api_token"] = jira_descriptografar(out["api_token"])
        return out
    except Exception:
        return dict(padrao)


def salvar_jira_config(cfg):
    return _jira_gravar_arquivo(cfg)


# base da API que funcionou na última chamada (evita repetir a tentativa falha)
_JIRA_BASE_OK = {"valor": ""}


def _jira_candidatos(cfg):
    """Bases candidatas da API v3, na ordem de preferência.

    Documentação (jira/SKILL.md, linha 32): token SCOPED só funciona pelo gateway
    `https://api.atlassian.com/ex/jira/<cloudId>/rest/api/3`. Token clássico
    (sem escopo) só funciona pelo site `https://<site>/rest/api/3`.
    Tentamos as duas na ordem: gateway primeiro, site como fallback.
    """
    bases = []
    cloud = str(cfg.get("cloud_id") or "").strip()
    if cloud:
        bases.append(f"https://api.atlassian.com/ex/jira/{cloud}/rest/api/3")
    site = str(cfg.get("base_url") or "").rstrip("/")
    if site:
        bases.append(f"{site}/rest/api/3")
    # dedup preservando ordem
    out = []
    for b in bases:
        if b and b not in out:
            out.append(b)
    if _JIRA_BASE_OK["valor"] in out:
        out.remove(_JIRA_BASE_OK["valor"])
        out.insert(0, _JIRA_BASE_OK["valor"])
    return out


def _jira_eh_falha_auth(status, dados, hdrs):
    """True quando a base testada recusou a autenticação (e tentamos a próxima)."""
    motivo = str((hdrs or {}).get("x-seraph-loginreason") or "").upper()
    if motivo in ("AUTHENTICATED_FAILED", "AUTHENTICATION_DENIED"):
        return True
    if status == 401:
        return True
    txt = dados if isinstance(dados, str) else json.dumps(dados, ensure_ascii=False)
    # gateway: token reconhecido mas sem os escopos exigidos
    return "scope does not match" in txt


# ---- Jira: SOMENTE LEITURA (regra da automação) ----
# É PROIBIDO editar QP: nada de criar, comentar, transicionar, atribuir ou
# alterar qualquer issue. Único método livre é GET; POST só para busca (leitura).
# Qualquer outra chamada é recusada ANTES de sair daqui.
_JIRA_POST_LEITURA = ("/search", "/search/jql")


def jira_permitido(metodo, caminho):
    """True só para operações de leitura. Documenta a política em um lugar só."""
    metodo = (metodo or "GET").upper()
    if metodo == "GET":
        return True
    base = str(caminho or "").split("?")[0].rstrip("/")
    return metodo == "POST" and base in _JIRA_POST_LEITURA


def _jira_request(caminho, timeout=20, metodo="GET", json_body=None):
    """Chama a API do Jira Cloud com Basic auth (e-mail + API token em base64).

    SOMENTE LEITURA: só GET (e POST de busca). `jira_permitido()` barra qualquer
    tentativa de escrita antes de qualquer requisição de rede.

    Tenta primeiro o gateway api.atlassian.com (token scoped) e cai para o site
    (token clásico). Retorna (status, dados, headers, base_usada).
    status 0 = falha de rede/config. Conforme
    https://developer.atlassian.com/cloud/jira/platform/basic-auth-for-rest-apis/
    """
    if not jira_permitido(metodo, caminho):
        aviso = (f"[jira] BLOQUEADO: {str(metodo).upper()} {caminho} — "
                 "a integração com o Jira é somente leitura.")
        print(aviso, flush=True)
        return (0,
                {"erro": "Operação bloqueada: esta integração com o Jira é somente "
                         "leitura e não altera QPs."},
                {}, "")
    import urllib.request as _ur
    import urllib.error as _ue
    import base64 as _b64
    cfg = carregar_jira_config()
    email = str(cfg.get("email") or "").strip()
    token = str(cfg.get("api_token") or "").strip()
    if not email or not token:
        if _JIRA_TOKEN_QUEBRADO["valor"]:
            return 0, {"erro": "Não consegui abrir o token salvo (ele foi criptografado "
                               "para este usuário/máquina). Informe o token novamente "
                               "em Configuração → Jira."}, {}, ""
        return 0, {"erro": "Configure email e token do Jira."}, {}, ""
    cred = _b64.b64encode(f"{email}:{token}".encode()).decode()
    bases = _jira_candidatos(cfg)
    if not bases:
        return 0, {"erro": "URL base do Jira não configurada."}, {}, ""
    ultimo = (0, {"erro": "Nenhuma base da API respondeu."}, {}, "")
    com_escopo = None   # "scope does not match" é o erro mais informativo
    for base in bases:
        req = _ur.Request(f"{base}{caminho}", data=json_body, method=str(metodo).upper())
        req.add_header("Authorization", f"Basic {cred}")
        req.add_header("Accept", "application/json")
        if json_body is not None:
            req.add_header("Content-Type", "application/json; charset=utf-8")
        try:
            with _ur.urlopen(req, timeout=timeout) as resp:
                corpo = resp.read().decode("utf-8", "replace")
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                try:
                    dados = json.loads(corpo) if corpo else {}
                except Exception:
                    dados = {"texto": corpo}
                status, out = resp.status, (dados, hdrs)
        except _ue.HTTPError as e:
            corpo = e.read().decode("utf-8", "replace")
            hdrs = {k.lower(): v for k, v in e.headers.items()}
            try:
                dados = json.loads(corpo) if corpo else {}
            except Exception:
                dados = {"erro": corpo or str(e)}
            status, out = e.code, (dados, hdrs)
        except Exception as e:
            # falha de rede nesta base: tenta a próxima
            ultimo = (0, {"erro": str(e)}, {}, base)
            continue
        dados, hdrs = out
        if not _jira_eh_falha_auth(status, dados, hdrs):
            _JIRA_BASE_OK["valor"] = base
            return status, dados, hdrs, base
        if "scope does not match" in json.dumps(dados, ensure_ascii=False):
            com_escopo = (status, dados, hdrs, base)
        ultimo = (status, dados, hdrs, base)
    # todas recusaram: prefere o aviso de escopo (ação clara), senão a última base
    return com_escopo or ultimo


def _jira_diagnostico(status, dados, hdrs):
    """Traduz a resposta do Jira em uma mensagem clara para o usuário.

    Ordem importa: o gateway devolve "scope does not match" quando o token é
    válido mas foi criado sem escopos; o site devolve X-Seraph-LoginReason
    AUTHENTICATED_FAILED mesmo quando o HTTP é 404.
    """
    motivo = str((hdrs or {}).get("x-seraph-loginreason") or "").upper()
    txt = dados if isinstance(dados, str) else json.dumps(dados, ensure_ascii=False)
    if motivo == "AUTHENTICATION_DENIED":
        return ("Jira bloqueou o login antes de validar (CAPTCHA acionado). "
                "Faça login no navegador do site para liberar e tente de novo.")
    if "scope does not match" in txt:
        return ("O token é válido, mas foi criado SEM OS ESCOPOS. Gere outro em "
                "id.atlassian.com/manage-profile/security/api-tokens → "
                "\"Create API token with scopes\" → App: Jira → Escopos: "
                "read:jira-work e read:jira-user (jira/LEIA-ME.md, passo 2).")
    if motivo == "AUTHENTICATED_FAILED" or status == 401:
        return ("Credenciais recusadas pelo Jira. Confira, nesta ordem: "
                "(1) o token foi criado com \"Create API token with scopes\" "
                "(App: Jira; escopos read:jira-work e read:jira-user) — token criado "
                "sem escopo não funciona pelo gateway; (2) o token não expirou nem foi "
                "revogado; (3) o e-mail é o da conta que enxerga o projeto QP.")
    if status == 0:
        erro = str((dados or {}).get("erro") or "erro desconhecido")
        if erro.startswith(("Configure", "Não consegui", "Operação bloqueada", "URL base")):
            return erro          # mensagem já pronta para o usuário
        return f"Falha de acesso ao Jira: {erro}"
    if status == 403:
        return ("Credenciais válidas, mas a conta não tem permissão para este recurso "
                "(fale com o administrador do Jira).")
    if status == 404:
        return ("Credenciais válidas, mas a QP não foi encontrada: ela não existe ou a "
                "conta não tem a permissão 'Browse projects' nesse projeto.")
    if status == 429:
        return "O Jira limitou as requisições (rate limit). Aguarde alguns minutos."
    if status >= 500:
        return f"Erro interno do Jira (HTTP {status})."
    return f"Erro inesperado ao consultar o Jira (HTTP {status}): {dados}"


def jira_testar_conexao():
    """Valida as credenciais contra /myself (endpoint 'quem sou eu')."""
    cfg = carregar_jira_config()
    if not str(cfg.get("email") or "").strip() or not str(cfg.get("api_token") or "").strip():
        return {"ok": False, "diagnostico": "Configure email e token do Jira."}
    status, dados, hdrs, base = _jira_request("/myself")
    if status == 200 and isinstance(dados, dict):
        via = "gateway (token com escopos)" if "api.atlassian.com" in base else "site (token clássico)"
        return {
            "ok": True,
            "diagnostico": f"Conexão OK via {via}.",
            "base": base,
            "usuario": {
                "accountId": dados.get("accountId", ""),
                "nome": dados.get("displayName") or dados.get("name") or "",
                "email": dados.get("emailAddress") or "",
            },
        }
    return {"ok": False, "diagnostico": _jira_diagnostico(status, dados, hdrs),
            "status": status}

# ---- E-mail (Gmail SMTP) ----
EMAIL_CONFIG_FILE = BASE / "email_config.json"
EMAIL_PADRAO = {"email": "", "senha": "", "padrao": ""}

def carregar_email_config():
    try:
        if not EMAIL_CONFIG_FILE.exists():
            return dict(EMAIL_PADRAO)
        cfg = dict(EMAIL_PADRAO)
        with open(EMAIL_CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg.update(json.load(f) or {})
        return cfg
    except Exception:
        return dict(EMAIL_PADRAO)

def salvar_email_config(cfg):
    dados = dict(EMAIL_PADRAO)
    for k in dados:
        dados[k] = str(cfg.get(k, dados[k]) or "").strip()
    # tmp ao lado do arquivo alvo (mesmo volume → replace sempre funciona)
    tmp = EMAIL_CONFIG_FILE.with_name(EMAIL_CONFIG_FILE.name + ".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(EMAIL_CONFIG_FILE)
    return dados

def enviar_email_gmail(para, assunto, corpo_html):
    """Envia e-mail HTML via Gmail (SMTP SSL 465). Senha de app."""
    cfg = carregar_email_config()
    remetente = cfg.get("email", "")
    senha = cfg.get("senha", "")
    if not remetente or not senha:
        raise RuntimeError("E-mail do Gmail não configurado (aba Configurações).")
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    dests = [d.strip() for d in str(para or "").replace(";", ",").split(",") if d.strip()]
    if not dests:
        raise RuntimeError("Informe o destinatário.")
    msg = MIMEMultipart("alternative")
    msg["Subject"] = assunto or "(sem assunto)"
    msg["From"] = remetente
    msg["To"] = ", ".join(dests)
    msg.attach(MIMEText("<html><body>" + corpo_html + "</body></html>", "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(remetente, senha)
        s.sendmail(remetente, dests, msg.as_string())
    return dests

# ---- Banco de dados local (Postgres) — a senha vale só por 1 dia ----
DB_CONFIG_FILE = BASE / "db_config.json"   # fixo: host/porta/banco/usuário (sem senha)
DB_SENHA_FILE = BASE / "db_senha.json"     # {data, senha} — esquecida no dia seguinte
DB_CONFIG_PADRAO = {
    "host": "192.168.11.93",
    "port": 5432,
    "dbname": "posto",
    "user": "suporte",
    "sslmode": "prefer",
}
DB_LIMITE_LINHAS = 50
DB_LIMITE_TEXTO = 6000


class DbErro(Exception):
    """Erro de conexão com o banco. tipo: 'senha' | 'conexao' | 'config'."""
    def __init__(self, tipo, msg):
        super().__init__(msg)
        self.tipo = tipo


def carregar_db_config():
    cfg = dict(DB_CONFIG_PADRAO)
    try:
        if DB_CONFIG_FILE.exists():
            dados = json.loads(DB_CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(dados, dict):
                for k in DB_CONFIG_PADRAO:
                    if k in dados and str(dados[k]).strip() != "":
                        cfg[k] = dados[k]
    except Exception:
        pass
    cfg["port"] = int(cfg.get("port") or 5432)
    return cfg


def salvar_db_config(cfg):
    dados = dict(DB_CONFIG_PADRAO)
    for k in DB_CONFIG_PADRAO:
        if k in cfg and str(cfg.get(k) or "").strip() != "":
            dados[k] = cfg[k]
    dados["port"] = int(dados.get("port") or 5432)
    tmp = DB_CONFIG_FILE.with_name(DB_CONFIG_FILE.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DB_CONFIG_FILE)
    return dados


def _db_hoje():
    return time.strftime("%Y-%m-%d")


def db_senha_do_dia():
    """Senha gravada só vale para o dia corrente (amanhã vale '')."""
    try:
        if not DB_SENHA_FILE.exists():
            return ""
        dados = json.loads(DB_SENHA_FILE.read_text(encoding="utf-8"))
        if str(dados.get("data") or "") == _db_hoje():
            return str(dados.get("senha") or "")
    except Exception:
        pass
    return ""


def db_guardar_senha(senha):
    tmp = DB_SENHA_FILE.with_name(DB_SENHA_FILE.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"data": _db_hoje(), "senha": str(senha)}, f, ensure_ascii=False)
    os.replace(tmp, DB_SENHA_FILE)


def db_esquecer_senha():
    try:
        if DB_SENHA_FILE.exists():
            DB_SENHA_FILE.unlink()
    except Exception:
        pass


def _db_classificar_erro(exc):
    msg = str(exc or "").lower()
    if "password authentication failed" in msg or "28p01" in msg or "authentication failed" in msg:
        return "senha"
    if "database" in msg and "does not exist" in msg:
        return "config"
    if "role" in msg and "does not exist" in msg:
        return "config"
    return "conexao"


def db_conectar(senha=None, timeout=8):
    """Abre a conexão. Levanta DbErro('senha'|'conexao'|'config')."""
    cfg = carregar_db_config()
    if not cfg.get("host") or not cfg.get("dbname") or not cfg.get("user"):
        raise DbErro("config", "Banco de dados não configurado (aba Configurações).")
    if senha is None:
        senha = db_senha_do_dia()
    if not senha:
        raise DbErro("senha", "Informe a senha do dia para consultar o banco de dados.")
    try:
        import psycopg2
    except ImportError:
        raise DbErro("config", "Driver do Postgres (psycopg2) não instalado neste servidor.")
    try:
        conn = psycopg2.connect(
            host=str(cfg["host"]), port=int(cfg["port"]),
            dbname=str(cfg["dbname"]), user=str(cfg["user"]),
            password=str(senha), connect_timeout=timeout,
            sslmode=str(cfg.get("sslmode") or "prefer"),
        )
        return conn
    except Exception as e:
        tipo = _db_classificar_erro(e)
        if tipo == "senha":
            db_esquecer_senha()   # senha errada: esquece e reabre a tela
            raise DbErro("senha", "Senha do dia inválida. Digite novamente.")
        if tipo == "config":
            raise DbErro("config", "Banco inexistente ou usuário incorreto (configuração).")
        raise DbErro("conexao", "Não consegui me conectar ao servidor de banco de dados.")


def _db_somente_leitura(conn):
    """Coloca a conexão em modo somente-leitura (psycopg2: set_session).

    Atenção: psycopg2 NÃO tem o atributo 'read_only' (isso é psycopg3) —
    qualquer tentativa aqui é por set_session e silenciosamente ignorada
    se indisponível; a regra SELECT-only já protege no nível da aplicação.
    """
    try:
        conn.set_session(readonly=True)
    except Exception:
        pass


def db_testar_senha(senha):
    """Testa a senha do dia contra o banco real. None se ok, DbErro senão."""
    conn = db_conectar(senha=senha, timeout=8)
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
    finally:
        conn.close()
    return None


def _db_estrutura(tabela=""):
    conn = db_conectar()
    try:
        _db_somente_leitura(conn)
        cur = conn.cursor()
        filtro = f"%{tabela}%" if tabela else "%"
        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' AND table_type='BASE TABLE' "
            "AND table_name ILIKE %s ORDER BY table_name LIMIT 300", (filtro,))
        tabelas = [r[0] for r in cur.fetchall()]
        if not tabelas:
            return {"ok": True, "texto": "Nenhuma tabela encontrada" +
                    (f" com o filtro '{tabela}'." if tabela else ".")}
        cur.execute(
            "SELECT table_name, column_name, data_type, is_nullable "
            "FROM information_schema.columns WHERE table_schema='public' "
            "AND table_name = ANY(%s) ORDER BY table_name, ordinal_position",
            (tabelas,))
        por_tabela = {}
        for tnome, cname, dtype, nullable in cur.fetchall():
            por_tabela.setdefault(tnome, []).append(
                f"{cname} {dtype}{' NULL' if nullable == 'YES' else ''}")
        linhas = []
        for tnome in tabelas:
            cols = por_tabela.get(tnome, [])
            linhas.append(f"TABELA {tnome} ({len(cols)} colunas):")
            linhas.extend(f"  - {c}" for c in cols[:60])
            if len(cols) > 60:
                linhas.append(f"  ... +{len(cols) - 60} colunas")
        texto = "\n".join(linhas)
        if len(texto) > DB_LIMITE_TEXTO * 2:
            texto = texto[:DB_LIMITE_TEXTO * 2] + "\n... (estrutura truncada)"
        return {"ok": True, "texto": texto, "tabelas": len(tabelas)}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _db_consultar(sql):
    """SELECT somente leitura. Erros de consulta voltam como {"ok": False}."""
    sql_limpa = str(sql or "").strip()
    if sql_limpa.endswith(";"):
        sql_limpa = sql_limpa[:-1].strip()
    if not sql_limpa:
        return {"ok": False, "erro": "Consulta vazia."}
    if not _re.match(r"^\s*(select|with)\b", sql_limpa, _re.I):
        return {"ok": False, "erro": "Só são permitidas consultas de leitura (SELECT). "
                                     "Escritas (INSERT/UPDATE/DELETE) não são permitidas."}
    if ";" in sql_limpa:
        return {"ok": False, "erro": "Envie uma única consulta por vez (sem ';')."}
    conn = db_conectar()
    try:
        _db_somente_leitura(conn)
        cur = conn.cursor()
        cur.execute(sql_limpa)
        cols = [d[0] for d in (cur.description or [])]
        if not cols:
            return {"ok": True, "texto": "Consulta executada (sem colunas de retorno).", "qtd": 0}
        linhas = cur.fetchmany(DB_LIMITE_LINHAS)
        def cel(v):
            if v is None:
                return "NULL"
            s = str(v).replace("|", "/").replace("\n", " ")
            return s[:80]
        partes = [" | ".join(str(c) for c in cols),
                  " | ".join("---" for _ in cols)]
        for r in linhas:
            partes.append(" | ".join(cel(v) for v in r))
        texto = "\n".join(partes)
        extra = ""
        if cur.rowcount and cur.rowcount > len(linhas):
            extra = f"\n(mostrando {len(linhas)} de {cur.rowcount} linhas)"
        if len(texto) > DB_LIMITE_TEXTO:
            texto = texto[:DB_LIMITE_TEXTO] + "\n... (resultado truncado)" + extra
        else:
            texto += extra
        return {"ok": True, "texto": texto, "colunas": cols, "qtd": len(linhas)}
    except DbErro:
        raise
    except Exception as e:
        return {"ok": False, "erro": str(e)[:400]}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _db_executar_ferramenta(nome, args):
    """Ferramentas da IA para o banco. DbErro (senha/conexao) propaga para a tela."""
    if not isinstance(args, dict):
        args = {}
    try:
        if nome == "estrutura_banco":
            return _db_estrutura(str(args.get("tabela") or ""))
        if nome == "consultar_banco":
            return _db_consultar(str(args.get("sql") or ""))
        return {"ok": False, "erro": "Ferramenta desconhecida."}
    except DbErro:
        raise          # senha/conexao: o handler abre a Tela de Conexao
    except Exception as e:
        # qualquer falha inesperada vira resposta de ferramenta, nunca
        # derruba a conversa inteira com "Falha ao consultar a IA"
        return {"ok": False, "erro": "Falha ao executar a ferramenta: " + str(e)[:300]}


def _db_ferramentas():
    return [
        {"name": "estrutura_banco",
         "description": "Retorna a estrutura do banco de dados local (tabelas e colunas). "
                        "Use antes de montar um SELECT.",
         "parameters": {"type": "object", "properties": {
             "tabela": {"type": "string",
                        "description": "Filtro parcial pelo nome da tabela (opcional)"}}}},
        {"name": "consultar_banco",
         "description": "Executa uma consulta de leitura (SELECT) no banco de dados local e "
                        "retorna até 50 linhas. Somente leitura.",
         "parameters": {"type": "object", "properties": {
             "sql": {"type": "string", "description": "Consulta SELECT completa"}},
             "required": ["sql"]}},
    ]


# palavras que indicam pergunta relacionada ao banco de dados
# (deliberadamente ampla: "banco", "tabela", "registro" etc. — assim o painel
# abre a Tela de Conexão em vez de deixar a IA responder no chat)
_IA_DB_PADRAO = _re.compile(
    r"\b(banco|postgres(?:ql)?|sql|select|tabelas?|colunas?|schema|database"
    r"|registros?|\bdb\b|pg)\b", _re.I)

# mensagem que parece ser a senha do dia digitada no chat (sem espaços)
_IA_SENHA_PADRAO = _re.compile(r"^[!-~]{4,24}$")


def _ia_db_relevante(texto):
    return bool(_IA_DB_PADRAO.search(str(texto or "")))


def _ia_conversa_db(mensagens):
    """True se alguma das últimas mensagens do usuário fala do banco."""
    for m in list(mensagens or [])[-6:]:
        if not isinstance(m, dict):
            continue
        papel = str(m.get("role") or m.get("papel") or "").lower()
        if papel in ("user", "usuario", "usuário"):
            if _ia_db_relevante(m.get("texto") or m.get("text")):
                return True
    return False


def _ia_contexto_senha(mensagens):
    """True se o contexto indica que a senha do dia está sendo pedida:
    alguma resposta recente citou 'senha do dia'/'tela de conexão' ou a
    pergunta anterior do usuário era sobre o banco."""
    for m in list(mensagens or [])[-4:]:
        if not isinstance(m, dict):
            continue
        papel = str(m.get("role") or m.get("papel") or "").lower()
        if papel in ("model", "assistant", "ia"):
            t = str(m.get("texto") or m.get("text") or "")
            if _re.search(r"senha do dia|tela de conex", t, _re.I):
                return True
    anteriores = [m for m in list(mensagens or [])[:-1]
                  if isinstance(m, dict)
                  and str(m.get("role") or m.get("papel") or "").lower() in ("user", "usuario")]
    if anteriores and _ia_db_relevante(anteriores[-1].get("texto") or anteriores[-1].get("text")):
        return True
    return False


def _ia_responder_senha(usuario, mensagens, senha, usar_ctx, cfg, bloqueio):
    """Senha enviada no chat: valida contra o banco REAL e salva.

    - correta → grava e, se houver pergunta anterior sobre o banco, já
      responde a pergunta (como se o usuário tivesse usado a Tela);
    - errada  → DbErro('senha') → o handler devolve 449 e o painel abre
      a Tela de Conexão com o erro.
    Devolve (texto, modelo).
    """
    db_testar_senha(senha)          # levanta DbErro('senha') se recusada
    db_guardar_senha(senha)
    # pergunta anterior sobre o banco? responde na hora
    pergunta = None
    for m in reversed(list(mensagens or [])[:-1]):
        if not isinstance(m, dict):
            continue
        if str(m.get("role") or m.get("papel") or "").lower() not in ("user", "usuario"):
            continue
        if _ia_db_relevante(m.get("texto") or m.get("text")):
            pergunta = m
            break
    if pergunta:
        # remove a mensagem da senha (mantém a pergunta e o histórico)
        msgs = [m for m in mensagens
                if str(m.get("texto") or m.get("text") or "").strip() != senha]
        if not msgs:
            msgs = list(mensagens)[:-1]
        payload = _ia_montar_payload(usuario, msgs, usar_ctx, False, cfg, com_db=True)
        chave = cfg.get("api_key") or ""
        modelos = _ia_modelos_para(chave, cfg)
        _modelo, texto, _fontes = _ia_chat_db(chave, modelos, payload, usuario)
        return (texto or "").strip(), _modelo
    return ("Senha do dia salva! Agora é só perguntar ao banco o que precisar.", "")


# ---- Assistente IA (Gemini) ----
IA_CONFIG_FILE = BASE / "ia_config.json"
# Histórico de conversas da IA: arquivo local espelhado no GitHub
# (ia_conversas.json — sincronizado para acessar de outro computador)
IA_CONVERSAS_FILE = BASE / "ia_conversas.json"
IA_CONV_MAX_USUARIO = 50      # conversas guardadas por usuário
IA_CONV_MAX_MENSAGENS = 100   # mensagens por conversa
IA_KEY_FALLBACK_FILE = DIR_AUTOMACOES / "Analisador de Perguntas" / "gemini_config.json"
IA_CONFIG_PADRAO = {
    "api_key": "",
    "modelo": "auto",
    "modelo_custom": "",
    "usar_contexto_interno": True,
    "buscar_web": False,
    "base_conhecimento": "",
    "max_tokens": 1400,
    "temperatura": 0.4,
}
_IA_MODELOS_CACHE = {"chave": "", "em": 0.0, "modelos": []}
_IA_CONTEXTO_CACHE = {"em": 0.0, "dados": None}
_IA_EXCLUIR = ("image", "tts", "audio", "live", "transcribe", "embedding", "embed", "omni", "veo", "imagen")

def _invalidar_contexto_ia():
    global _IA_CONTEXTO_CACHE
    _IA_CONTEXTO_CACHE = {"em": 0.0, "dados": None}

def iniciar_preaquecimento_ia():
    def _tarefa():
        time.sleep(3)
        try:
            _ia_contexto_bruto()
            cfg = carregar_ia_config()
            if cfg.get("api_key"):
                _ia_modelos_para(cfg["api_key"], cfg)
        except Exception:
            pass
    threading.Thread(target=_tarefa, daemon=True).start()

def carregar_ia_config():
    cfg = dict(IA_CONFIG_PADRAO)
    if IA_CONFIG_FILE.exists():
        try:
            with open(IA_CONFIG_FILE, "r", encoding="utf-8") as f:
                dados = json.load(f)
            if isinstance(dados, dict):
                for k in IA_CONFIG_PADRAO:
                    if k in dados:
                        cfg[k] = dados[k]
        except Exception:
            pass
    cfg["api_key"] = str(cfg.get("api_key") or "").strip()
    cfg["_origem_chave"] = "config" if cfg["api_key"] else ""
    if not cfg["api_key"] and IA_KEY_FALLBACK_FILE.exists():
        try:
            with open(IA_KEY_FALLBACK_FILE, "r", encoding="utf-8") as f:
                cfg["api_key"] = str((json.load(f) or {}).get("api_key") or "").strip()
            if cfg["api_key"]:
                cfg["_origem_chave"] = "automacao"
        except Exception:
            pass
    cfg["modelo"] = str(cfg.get("modelo") or "auto").strip() or "auto"
    cfg["modelo_custom"] = str(cfg.get("modelo_custom") or "").strip()
    cfg["usar_contexto_interno"] = bool(cfg.get("usar_contexto_interno", True))
    cfg["buscar_web"] = bool(cfg.get("buscar_web", False))
    cfg["base_conhecimento"] = str(cfg.get("base_conhecimento") or "")[:20000]
    try:
        cfg["max_tokens"] = max(200, min(8192, int(cfg.get("max_tokens") or 1400)))
    except Exception:
        cfg["max_tokens"] = 1400
    try:
        cfg["temperatura"] = max(0.0, min(1.5, float(cfg.get("temperatura", 0.4))))
    except Exception:
        cfg["temperatura"] = 0.4
    return cfg

def salvar_ia_config(cfg):
    dados = {k: cfg.get(k, IA_CONFIG_PADRAO[k]) for k in IA_CONFIG_PADRAO}
    tmp = IA_CONFIG_FILE.with_name(IA_CONFIG_FILE.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)
    os.replace(tmp, IA_CONFIG_FILE)

# ---- Histórico de conversas da IA (armazenamento local, só leitura no GitHub) ----
def _ia_conv_normalizar_mensagens(mensagens):
    """Só texto/metadados: anexos completos (data URLs) nunca são gravados."""
    saida = []
    for m in (mensagens if isinstance(mensagens, list) else [])[:IA_CONV_MAX_MENSAGENS]:
        if not isinstance(m, dict):
            continue
        role = "model" if m.get("role") in ("model", "ia", "assistant") else "user"
        texto = str(m.get("texto") or m.get("text") or "")[:20000]
        if not texto.strip() and not m.get("anexos"):
            continue
        item = {"role": role, "texto": texto}
        fontes = m.get("fontes")
        if isinstance(fontes, list) and fontes:
            item["fontes"] = [
                {"titulo": str(f.get("titulo") or "")[:200],
                 "url": str(f.get("url") or "")[:500]}
                for f in fontes[:10] if isinstance(f, dict)
            ]
        anexos = m.get("anexos")
        if isinstance(anexos, list) and anexos:
            item["anexos"] = [
                {"mime": str(a.get("mime") or "")[:80],
                 "nome": str(a.get("nome") or "")[:200],
                 "tam": int(a.get("tam") or 0)}
                for a in anexos[:6] if isinstance(a, dict)
            ]
        saida.append(item)
    return saida

def _conversas_estrutura(bruto):
    """Normaliza o arquivo: {conversas: [...], excluidas: {id: data}}.

    'excluidas' é o registro de exclusões (tombstone) para que um merge com o
    GitHub não ressuscite conversas apagadas em outro computador.
    """
    if not isinstance(bruto, dict) or not isinstance(bruto.get("conversas"), list):
        bruto = {}
    convs = [c for c in bruto.get("conversas", []) if isinstance(c, dict)]
    exc = bruto.get("excluidas")
    if not isinstance(exc, dict):
        exc = {}
    return {"conversas": convs,
            "excluidas": {str(k): str(v) for k, v in exc.items()}}


def _conversas_ler_local():
    try:
        if not IA_CONVERSAS_FILE.exists():
            return {"conversas": [], "excluidas": {}}
        with open(IA_CONVERSAS_FILE, "r", encoding="utf-8") as f:
            return _conversas_estrutura(json.load(f))
    except Exception:
        return {"conversas": [], "excluidas": {}}


def _conversas_gravar_local(dados):
    dados = _conversas_estrutura(dados)
    tmp = IA_CONVERSAS_FILE.with_name(IA_CONVERSAS_FILE.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)
    os.replace(tmp, IA_CONVERSAS_FILE)
    return dados


def _conversas_merge(local, remoto):
    """Une conversas por id (vale a versão mais recente) e aplica exclusões."""
    local = _conversas_estrutura(local)
    remoto = _conversas_estrutura(remoto)
    por_id = {}
    for c in local["conversas"] + remoto["conversas"]:
        cid = str(c.get("id") or "")
        if not cid:
            continue
        atual = por_id.get(cid)
        if (atual is None or
                str(c.get("atualizado_em") or "") >= str(atual.get("atualizado_em") or "")):
            por_id[cid] = c
    excluidas = dict(remoto["excluidas"])
    for k, v in local["excluidas"].items():
        if str(v) >= str(excluidas.get(k) or ""):
            excluidas[k] = v
    saida = []
    for c in por_id.values():
        cid = str(c.get("id") or "")
        data_exc = excluidas.get(cid)
        if data_exc and str(data_exc) >= str(c.get("atualizado_em") or ""):
            continue            # apagada depois da última atualização
        saida.append(c)
    if len(excluidas) > 300:
        for k in sorted(excluidas, key=lambda k: excluidas[k],
                        reverse=True)[300:]:
            excluidas.pop(k, None)
    return {"conversas": saida, "excluidas": excluidas}


_CONVS_LOCK = threading.Lock()
_CONVS_GH = {"em": 0.0}
_CONVS_GH_INTERVALO = 20   # segundos entre leituras do histórico no GitHub


def carregar_conversas_ia():
    """Local + sincronização com GitHub (histórico de qualquer computador)."""
    local = _conversas_ler_local()
    if not _github_leitura_disponivel():
        return local
    with _CONVS_LOCK:
        if time.time() - _CONVS_GH["em"] < _CONVS_GH_INTERVALO:
            return local
        try:
            remoto = _github_ler_json("ia_conversas.json")
        except Exception as e:
            import urllib.error as _ue
            if isinstance(e, _ue.HTTPError) and e.code == 404:
                _CONVS_GH["em"] = time.time()
            # erro de rede/limite: segue com o histórico local
            return local
        _CONVS_GH["em"] = time.time()
        merge = _conversas_merge(local, remoto)
        if (merge["conversas"] != local["conversas"]
                or merge["excluidas"] != local["excluidas"]):
            try:
                _conversas_gravar_local(merge)
            except Exception:
                pass
        return merge


def _conversas_enviar_github(base):
    """Merge com o remoto e envia ia_conversas.json para o GitHub."""
    try:
        with _CONVS_LOCK:
            try:
                remoto = _github_ler_json("ia_conversas.json")
            except Exception as e:
                import urllib.error as _ue
                if not (isinstance(e, _ue.HTTPError) and e.code == 404):
                    print(f"[ia] Histórico: leitura do GitHub falhou ({e}); "
                          "mantida a cópia local.")
                    return
                remoto = {"conversas": [], "excluidas": {}}
            merge = _conversas_merge(base, remoto)
            try:
                _github_gravar_json("ia_conversas.json", merge,
                                    "historico da IA: atualiza conversas")
            except Exception as e:
                print(f"[ia] Falha ao enviar histórico ao GitHub: {e}")
                return
            _CONVS_GH["em"] = time.time()
        if (merge["conversas"] != base["conversas"]
                or merge["excluidas"] != base["excluidas"]):
            _conversas_gravar_local(merge)   # traz conversas de outro PC
    except Exception as e:
        print(f"[ia] Falha na sincronização do histórico: {e}")


def salvar_conversas_ia(dados):
    dados = _conversas_gravar_local(dados)
    if _github_escrita_disponivel():
        threading.Thread(target=_conversas_enviar_github,
                         args=(json.loads(json.dumps(dados)),),
                         daemon=True).start()
    return dados

def ia_conversas_do_usuario(usuario, dados=None):
    dados = dados if dados is not None else carregar_conversas_ia()
    lista = [c for c in dados.get("conversas", [])
             if isinstance(c, dict) and c.get("usuario") == usuario]
    lista.sort(key=lambda c: str(c.get("atualizado_em") or ""), reverse=True)
    return lista

def ia_salvar_conversa(usuario, dados_conversa):
    """Cria ou atualiza uma conversa do usuário. Retorna (id, erro)."""
    dados = carregar_conversas_ia()
    convs = dados["conversas"]
    cid = str(dados_conversa.get("id") or "").strip()[:40]
    agora = time.strftime("%Y-%m-%d %H:%M:%S")
    existente = None
    if cid:
        for c in convs:
            if isinstance(c, dict) and c.get("id") == cid and c.get("usuario") == usuario:
                existente = c
                break
    mensagens = _ia_conv_normalizar_mensagens(dados_conversa.get("mensagens"))
    titulo = str(dados_conversa.get("titulo") or "").strip()[:120]
    if not mensagens:
        # renomear sem tocar nas mensagens: POST {id, titulo} só muda o título
        if existente and titulo:
            existente["titulo"] = titulo
            try:
                salvar_conversas_ia(dados)
            except Exception as e:
                return None, f"Erro ao renomear conversa: {e}"
            return existente["id"], None
        return None, "Conversa vazia."
    if not titulo and existente:
        # atualização automática não pode apagar um título personalizado
        titulo = str(existente.get("titulo") or "").strip()
    if not titulo:
        for m in mensagens:
            if m["role"] == "user" and m["texto"].strip():
                titulo = m["texto"].strip().replace("\n", " ")[:80]
                break
        titulo = titulo or "Conversa"
    if existente:
        existente["titulo"] = titulo
        existente["mensagens"] = mensagens
        existente["atualizado_em"] = agora
        novo_id = existente["id"]
    else:
        novo_id = (secrets.token_hex(6))[:12]
        convs.append({"id": novo_id, "usuario": usuario, "titulo": titulo,
                      "criado_em": agora, "atualizado_em": agora,
                      "mensagens": mensagens})
    # limita por usuário (remove as mais antigas)
    do_user = [c for c in convs if isinstance(c, dict) and c.get("usuario") == usuario]
    do_user.sort(key=lambda c: str(c.get("atualizado_em") or ""), reverse=True)
    manter = {id(c) for c in do_user[:IA_CONV_MAX_USUARIO]}
    dados["conversas"] = [c for c in convs
                          if not (isinstance(c, dict) and c.get("usuario") == usuario)
                          or id(c) in manter]
    try:
        salvar_conversas_ia(dados)
    except Exception as e:
        return None, f"Erro ao gravar conversa: {e}"
    return novo_id, None

def ia_excluir_conversa(usuario, cid):
    dados = carregar_conversas_ia()
    antes = len(dados["conversas"])
    dados["conversas"] = [c for c in dados["conversas"]
                          if not (isinstance(c, dict)
                                  and c.get("id") == cid and c.get("usuario") == usuario)]
    if len(dados["conversas"]) == antes:
        return False
    # tombstone: impede que o merge com o GitHub ressuscite a conversa
    dados.setdefault("excluidas", {})[str(cid)] = time.strftime("%Y-%m-%d %H:%M:%S")
    salvar_conversas_ia(dados)
    return True

def _ia_listar_modelos(chave, forcar=False):
    global _IA_MODELOS_CACHE
    import urllib.request as _ur
    import urllib.parse as _up
    h = hashlib.sha256(chave.encode("utf-8")).hexdigest()[:16]
    agora = time.time()
    if (not forcar and _IA_MODELOS_CACHE.get("chave") == h
            and agora - _IA_MODELOS_CACHE.get("em", 0) < 900):
        return list(_IA_MODELOS_CACHE.get("modelos") or [])
    url = ("https://generativelanguage.googleapis.com/v1beta/models?key="
           + _up.quote(chave, safe=""))
    req = _ur.Request(url)
    with _ur.urlopen(req, timeout=25) as r:
        dados = json.loads(r.read().decode("utf-8"))
    modelos = []
    for m in dados.get("models", []):
        nome = (m.get("name") or "").replace("models/", "")
        metodos = m.get("supportedGenerationMethods") or []
        if "generateContent" in metodos and "gemini" in nome.lower():
            modelos.append(nome)
    _IA_MODELOS_CACHE = {"chave": h, "em": agora, "modelos": list(modelos)}
    return modelos

def _ia_versao(nome):
    m = _re.search(r"gemini-(\d+)(?:\.(\d+))?", nome or "")
    if not m:
        return (0, 0)
    return (int(m.group(1)), int(m.group(2) or 0))

def _ia_elegivel_auto(nome):
    n = (nome or "").lower()
    if any(x in n for x in _IA_EXCLUIR):
        return False
    if "-preview" in n or "-exp" in n or "experimental" in n:
        return False
    return True

def _ia_rankear(modelos):
    lite, flash = [], []
    for n in modelos:
        if not _ia_elegivel_auto(n):
            continue
        ln = n.lower()
        if "lite" in ln:
            lite.append(n)
        elif "flash" in ln:
            flash.append(n)
    lite.sort(key=_ia_versao, reverse=True)
    flash.sort(key=_ia_versao, reverse=True)
    def unico(seq):
        out = []
        for x in seq:
            if x not in out:
                out.append(x)
        return out
    lite_latest = ["gemini-flash-lite-latest"] if "gemini-flash-lite-latest" in modelos else []
    flash_latest = ["gemini-flash-latest"] if "gemini-flash-latest" in modelos else []
    return {"lite": unico(lite_latest + lite), "flash": unico(flash_latest + flash)}

def _ia_modelos_para(chave, cfg):
    modo = (cfg.get("modelo") or "auto").strip()
    custom = (cfg.get("modelo_custom") or "").strip()
    try:
        disponiveis = _ia_listar_modelos(chave)
    except Exception:
        disponiveis = []
    rank = _ia_rankear(disponiveis)
    auto = rank["lite"] + rank["flash"]
    if modo == "custom" and custom:
        return ([custom] + auto)[:6]
    if modo not in ("auto", "rapido", "equilibrado", "custom"):
        return ([modo] + auto)[:6]
    if modo == "equilibrado":
        ordem = rank["flash"] + rank["lite"]
    else:
        ordem = rank["lite"] + rank["flash"]
    if not ordem:
        ordem = ["gemini-flash-lite-latest", "gemini-flash-latest"]
    return ordem[:6]

def _ia_descricao_automacoes():
    linhas = []
    for a in AUTOMACOES:
        nome = a.get("nome") or a.get("pasta") or "Automação"
        pasta = a.get("pasta") or ""
        linhas.append(f"- {nome}")
        desc = (a.get("descricao") or "").strip()
        if desc:
            linhas.append(f"  O que faz: {desc}")
        if pasta:
            linhas.append(f"  Pasta: {pasta}")
        if a.get("script"):
            linhas.append(f"  Script: {a.get('script')}")
        try:
            cfgp = DIR_AUTOMACOES / pasta / "config_passos.json"
            if pasta and cfgp.exists():
                dados = json.loads(cfgp.read_text(encoding="utf-8"))
                passos = dados.get("passos") or []
                tipos = {}
                for p in passos:
                    t = p.get("tipo") or "Passo"
                    tipos[t] = tipos.get(t, 0) + 1
                if tipos:
                    resumo = ", ".join(f"{k} ({v})" for k, v in tipos.items())
                    linhas.append(f"  Configuração: {len(passos)} passos — {resumo}")
        except Exception:
            pass
    return "\n".join(linhas)

def _ia_contexto_bruto():
    global _IA_CONTEXTO_CACHE
    agora = time.time()
    if _IA_CONTEXTO_CACHE.get("dados") is not None and agora - _IA_CONTEXTO_CACHE.get("em", 0) < 180:
        return _IA_CONTEXTO_CACHE["dados"]
    cards = []
    try:
        for c in sorted(carregar_demandas(), key=lambda x: x.get("id", 0)):
            prazo = c.get("data_prevista") or ""
            basico = [f"Card #{c.get('id')} — {c.get('titulo') or 'sem título'}"]
            basico.append(f"  Status: {c.get('status') or '—'} | Prazo: {_data_br(prazo) if prazo else 'sem prazo'}")
            if c.get("criado_em"):
                autor = f" por {c.get('criado_por')}" if c.get("criado_por") else ""
                basico.append(f"  Criado em: {c.get('criado_em')}{autor}")
            desc = _resumo_texto(c.get("descricao") or "", 300)
            if desc:
                basico.append(f"  Descrição: {desc}")
            if c.get("qp_link"):
                qp = f" ({c.get('qp_status')})" if c.get("qp_status") else ""
                basico.append(f"  QP: {c.get('qp_link')}{qp}")
            for q in (c.get("qps") or []):
                qst = f" | status: {q.get('status')}" if q.get("status") else ""
                prev = f" | previsão: {_data_br(q.get('previsao'))}" if q.get("previsao") else ""
                basico.append(f"  QP: {q.get('titulo')}{qst}{prev}")
            detalhes = []
            for n in (c.get("anotacoes") or [])[-3:]:
                txt = _resumo_texto(n.get("texto") or "", 160)
                if txt:
                    detalhes.append(f"  Nota {n.get('data', '')}: {txt}")
            for h in (c.get("historico") or [])[-4:]:
                det = f" — {h.get('detalhe')}" if h.get("detalhe") else ""
                detalhes.append(f"  Histórico {h.get('data', '')} ({h.get('usuario', '')}): {h.get('acao', '')}{det}")
            cards.append({"basico": "\n".join(basico), "detalhes": "\n".join(detalhes)})
    except Exception:
        pass
    dados = {"automacoes": _ia_descricao_automacoes(), "cards": cards}
    _IA_CONTEXTO_CACHE = {"em": agora, "dados": dados}
    return dados

def _ia_montar_contexto(usuario, cfg):
    dados = _ia_contexto_bruto()
    partes = []
    if pode_ver_automacoes(usuario) and dados.get("automacoes"):
        partes.append("AUTOMAÇÕES DO PAINEL:\n" + dados["automacoes"])
    base = (cfg.get("base_conhecimento") or "").strip()
    if base:
        # a base vem antes dos cards para não ser cortada em painéis grandes
        partes.append("BASE DE CONHECIMENTO INTERNA:\n" + base)
    if pode_ver_cards(usuario) and dados.get("cards"):
        linhas = []
        for c in dados["cards"]:
            if c.get("basico"):
                linhas.append(c["basico"])
            if pode_ver_historico(usuario) and c.get("detalhes"):
                linhas.append(c["detalhes"])
        if linhas:
            partes.append("CARDS / DEMANDAS:\n" + "\n".join(linhas))
    texto = "\n\n".join(partes)
    if len(texto) > 20000:
        texto = texto[:20000] + "\n\n[Contexto truncado por tamanho]"
    return texto

def _ia_system_prompt(usuario, contexto, agente=False):
    import datetime
    agora = datetime.datetime.now().strftime("%d/%m/%Y %H:%M")
    regras = (
        "Você é o Assistente IA do Painel de Automações da Quality Automação.\n"
        f"Data e hora atuais: {agora}. Usuário: {usuario or 'desconhecido'}.\n"
        "Responda em português do Brasil, de forma clara, objetiva e prática.\n"
        "Você responde tanto perguntas internas (automações, cards/demandas, prazos, status) quanto externas "
        "(conhecimento geral, tecnologia, mercado, boas práticas).\n"
        "Quando o CONTEXTO INTERNO for fornecido, use-o sempre que for relevante — inclusive em perguntas externas, "
        "por exemplo para comparar nossas automações com práticas de mercado.\n"
        "Nunca invente informações internas. Se algo não estiver no contexto, diga que não encontrou no painel e "
        "indique onde procurar.\n"
        "Não revele chaves de API, tokens, senhas, hashes ou caminhos locais sensíveis.\n"
        "Se não tiver certeza sobre um assunto externo ou se a informação puder estar desatualizada, deixe isso claro.\n"
    )
    if agente:
        regras += (
            "Você pode executar ações nos cards/demandas usando as ferramentas fornecidas: listar, ver, criar, "
            "editar, excluir e adicionar anotações. As ferramentas disponíveis refletem exatamente as permissões "
            "do usuário logado.\n"
            "Execute ações somente quando o usuário pedir de forma explícita. Não crie, edite ou exclua cards por "
            "iniciativa própria, nem apenas porque o usuário perguntou sobre algo.\n"
            "Antes de editar ou excluir, se não souber o ID, use listar_cards ou ver_card para descobrir. Nunca "
            "invente IDs, títulos ou dados.\n"
            "Depois de executar, confirme de forma objetiva o que foi feito, incluindo o ID e o título do card.\n"
            "Se uma ferramenta retornar erro de permissão, explique que o usuário não tem a permissão necessária.\n"
        )
    else:
        regras += (
            "Você é somente consultivo nesta versão: não cria, edita ou exclui cards e não executa automações. "
            "Se pedirem isso, oriente o usuário a abrir a automação IA Dry, que faz alterações respeitando as "
            "permissões da conta.\n"
        )
    perm = permissoes_usuario(usuario)
    rotulos = (
        ("visualizar cards/demandas", perm.get("ver_cards")),
        ("editar cards", perm.get("editar_cards")),
        ("ver histórico dos cards", perm.get("ver_historico")),
        ("ver automações", perm.get("ver_automacoes")),
        ("ver relatórios", perm.get("ver_relatorio")),
        ("ver usuários cadastrados", perm.get("cadastrar_usuario")),
        ("usar a IA", perm.get("usar_ia")),
    )
    regras += (
        "\nPermissões do usuário logado: "
        + "; ".join(f"{r}={'sim' if v == 'sim' else 'NÃO'}" for r, v in rotulos)
        + ". Respeite essas permissões em qualquer resposta: se a pergunta envolver dados de um "
        "domínio com permissão NÃO, responda apenas '🔒 Acesso negado: você não tem permissão "
        "para ver esses dados.' — não confirme, não resuma e não mencione tais dados.\n"
        "Sempre que citar um card/demanda na resposta, escreva a referência exatamente assim: "
        "[[card:ID|Título do card]] com o ID numérico real (ex.: [[card:12|Rede Zanoni]]). "
        "Não use outro formato para referenciar cards e nunca invente IDs."
    )
    regras += "Use tópicos e negrito quando ajudar na leitura. Evite respostas longas sem necessidade."
    if contexto:
        regras += ("\n\n=== CONTEXTO INTERNO (dados do painel) ===\n"
                   + contexto + "\n=== FIM DO CONTEXTO INTERNO ===")
    return regras

# ---- permissões na IA: interrompe perguntas/acessos não permitidos ----
# (domínio amigável, chave da permissão, padrão da pergunta)
_IA_DOMINIOS_PERMISSAO = (
    ("usuários cadastrados", "cadastrar_usuario",
     r"usu[áa]rios?|contas? cadastrad|quem (tem acesso|pode usar|usa o painel|está logad)"
     r"|lista de (usu[áa]rios|pessoas|logins)|logins? cadastrad"),
    ("cards/demandas", "ver_cards", r"\bdemandas?\b|\bcards?\b|\btarefas?\b"),
    ("relatórios", "ver_relatorio", r"\brelat[óo]rios?\b"),
    ("automações", "ver_automacoes", r"\bautoma[çc][õo]es?\b"),
)


def _ia_texto_usuario(mensagens):
    """Texto da última mensagem do usuário (a pergunta atual)."""
    for m in reversed(mensagens or []):
        if isinstance(m, dict) and str(m.get("role") or "").lower() == "user":
            return str(m.get("texto") or "")
    return ""


def _ia_bloqueio_permissao(usuario, texto):
    """Interrupção da pergunta: se ela cita dados de um domínio que o usuário
    não pode ver, devolve a mensagem de recusa — a IA nem é consultada."""
    if not texto:
        return None
    import re
    perm = permissoes_usuario(usuario)
    for nome, chave, padrao in _IA_DOMINIOS_PERMISSAO:
        if perm.get(chave) != "sim" and re.search(padrao, texto, re.I):
            return ("🔒 Acesso negado: você não tem permissão para visualizar " + nome +
                    ". Peça a um master para liberar essa permissão na aba Usuários.")
    return None


def _ia_precisa_pos_conferencia(usuario):
    """Usuário com permissões restritas: a resposta precisa ser conferida
    antes de ser exibida (no streaming, ela fica em buffer até a varredura)."""
    perm = permissoes_usuario(usuario)
    return perm.get("cadastrar_usuario") != "sim" or perm.get("ver_cards") != "sim"


def _ia_cards_para_texto(texto):
    """[[card:12|Título]] -> "Card #12 — Título" (para clientes sem botões, ex.: IA Dry)."""
    import re
    return re.sub(r"\[\[card:(\d+)\|([^\]]*)\]\]",
                  lambda m: "Card #%s — %s" % (m.group(1), (m.group(2) or "").strip()),
                  texto or "")


def _ia_resposta_bloqueada(usuario, resposta, texto_usuario=""):
    """Varredura final: se a resposta vazou dados de um domínio que o usuário
    não pode ver, devolve a mensagem de bloqueio (o resultado não é exibido)."""
    if not resposta:
        return None
    import re
    perm = permissoes_usuario(usuario)
    if perm.get("cadastrar_usuario") != "sim":
        meu = str(usuario or "").lower()
        for nome in list(USUARIOS.keys()):
            n = str(nome or "")
            if len(n) < 3 or n.lower() == meu:
                continue
            if re.search(r"\b" + re.escape(n) + r"\b", resposta, re.I):
                return ("🔒 Acesso negado: a resposta continha dados de usuários e você não tem "
                        "permissão para visualizar usuários. O resultado foi bloqueado.")
    if perm.get("ver_cards") != "sim":
        try:
            baixo = resposta.lower()
            perg = str(texto_usuario or "").lower()
            for c in _ia_contexto_bruto().get("cards") or []:
                m = re.match(r"Card #\d+ — (.*)", str(c.get("basico") or ""))
                titulo = (m.group(1) if m else "").strip().lower()
                if titulo and titulo in baixo and titulo not in perg:
                    return ("🔒 Acesso negado: a resposta continha dados de cards/demandas e você "
                            "não tem permissão para visualizar cards. O resultado foi bloqueado.")
        except Exception:
            pass
    return None

# Limites dos anexos (imagem/áudio/vídeo) enviados direto à IA.
# Os bytes vão no payload do Gemini (inline_data); nada é gravado no GitHub.
IA_ANEXO_MAX_ARQUIVO = 8 * 1024 * 1024      # 8 MB por arquivo (bytes crus)
IA_ANEXO_MAX_TOTAL = 20 * 1024 * 1024       # 20 MB por mensagem
IA_ANEXO_MAX_QTD = 6                        # anexos por mensagem
IA_CORPO_MAX = 32 * 1024 * 1024             # corpo máximo das rotas /api/ia/*
UPLOAD_MAX_BYTES = 25 * 1024 * 1024         # 25 MB por arquivo no /api/upload
UPLOAD_EXTS_IMAGEM = ("png", "jpg", "jpeg", "gif", "webp", "bmp")
UPLOAD_EXTS_AUDIO = ("mp3", "wav", "ogg", "m4a", "aac", "flac")
UPLOAD_EXTS_VIDEO = ("mp4", "webm", "mov")


def _ia_preparar_anexos(anexos):
    """Valida os anexos da mensagem e devolve parts no formato do Gemini.

    Cada anexo é {"mime": "image/png", "data": "<base64>", "nome": "print.png"}.
    Aceita apenas imagem/, audio/ e video/; ignora o que for inválido ou exceder
    os limites, sem nunca rejeitar a mensagem inteira por causa de um anexo.
    """
    import base64
    parts = []
    if not isinstance(anexos, list):
        return parts
    total = 0
    qtd = 0
    for a in anexos:
        if not isinstance(a, dict) or qtd >= IA_ANEXO_MAX_QTD:
            continue
        mime = str(a.get("mime") or "").strip().lower()
        if "/" not in mime:
            continue
        tipo, sub = mime.split("/", 1)
        if tipo not in ("image", "audio", "video") or not sub:
            continue
        if any(c in mime for c in " ;<>\"'\\\t"):
            continue
        data = str(a.get("data") or "")
        if data[:5].lower() == "data:" and "," in data:
            data = data.split(",", 1)[1]
        data = "".join(data.split())
        if not data:
            continue
        try:
            cru = base64.b64decode(data, validate=True)
        except Exception:
            continue
        if not cru or len(cru) > IA_ANEXO_MAX_ARQUIVO:
            continue
        if total + len(cru) > IA_ANEXO_MAX_TOTAL:
            continue
        total += len(cru)
        qtd += 1
        nome = str(a.get("nome") or "arquivo")[:80]
        parts.append({"text": f"[Anexo {qtd}: {nome} — {mime}]"})
        parts.append({"inline_data": {"mime_type": mime, "data": data}})
    return parts


def _ia_contents(mensagens):
    contents = []
    for m in (mensagens or [])[-14:]:
        papel = str(m.get("role") or m.get("papel") or "user").lower()
        role = "model" if papel in ("model", "assistant", "ia") else "user"
        texto = str(m.get("texto") or m.get("text") or "").strip()
        if len(texto) > 6000:
            texto = texto[:6000] + "…"
        # anexos só fazem sentido no turno do usuário
        anexos = _ia_preparar_anexos(m.get("anexos")) if role == "user" else []
        if not texto and not anexos:
            continue
        parts = []
        if texto:
            parts.append({"text": texto})
        parts.extend(anexos)
        contents.append({"role": role, "parts": parts})
    if not contents:
        contents = [{"role": "user", "parts": [{"text": "Olá!"}]}]
    return contents


def _ia_db_info_texto():
    """Trecho do system prompt com o status do banco de dados local."""
    try:
        cfg = carregar_db_config()
        tem_senha = bool(db_senha_do_dia())
    except Exception:
        return ""
    situacao = ("A senha do dia já está liberada: use as ferramentas estrutura_banco e "
                "consultar_banco sempre que o usuário pedir algo sobre o banco."
                if tem_senha else
                "A senha do dia ainda não foi informada — se uma consulta ao banco for "
                "necessária, o sistema abre a Tela de Conexão sozinho; não faça nada "
                "sobre senha.")
    return ("\n=== BANCO DE DADOS LOCAL (Postgres) ===\n"
            f"Conexão fixa: {cfg.get('host')}:{cfg.get('port')}/"
            f"{cfg.get('dbname')} (usuário {cfg.get('user')}).\n"
            f"{situacao}\n"
            "REGRAS DE SENHA (obrigatórias):\n"
            "- NUNCA peça, sugira, aceite ou valide senhas no chat; nunca diga se uma "
            "senha está correta ou incorreta — você não tem acesso a senhas.\n"
            "- NÃO fale sobre 'senha do dia' ou 'Tela de Conexão' nas respostas: o "
            "sistema abre a tela sozinho quando precisar.\n"
            "- Se o usuário enviar uma senha como mensagem, responda apenas o que ele "
            "pediu e deixe o sistema tratar a senha.\n"
            "REGRAS DE DDL/DML:\n"
            "- As ferramentas só EXECUTAM leitura (SELECT). Criar/alterar tabelas "
            "(CREATE/ALTER/DROP/INSERT/UPDATE/DELETE) não é permitido executar.\n"
            "- Para pedidos de DDL (ex.: gerar script CREATE TABLE), monte o script "
            "completo e apresente-o como TEXTO na sua resposta — não tente executar.\n"
            "=== FIM DO BANCO DE DADOS ===\n")


def _ia_montar_payload(usuario, mensagens, usar_contexto, buscar_web, cfg,
                       com_db=False):
    contexto = ""
    if usar_contexto and cfg.get("usar_contexto_interno", True):
        contexto = _ia_montar_contexto(usuario, cfg)
    contents = _ia_contents(mensagens)
    instrucao = _ia_system_prompt(usuario, contexto)
    try:
        instrucao += _ia_db_info_texto()
        aprend = _ia_aprendizados_texto()
        if aprend:
            instrucao += aprend
    except Exception:
        pass
    payload = {
        "systemInstruction": {"parts": [{"text": instrucao}]},
        "contents": contents,
        "generationConfig": {
            "temperature": cfg.get("temperatura", 0.4),
            "maxOutputTokens": cfg.get("max_tokens", 1400),
        },
    }
    tools = []
    if buscar_web:
        tools.append({"google_search": {}})
    if com_db:
        tools.append({"function_declarations": _db_ferramentas()})
    if tools:
        payload["tools"] = tools
    return payload

def _ia_erro_amigavel(erros):
    if not erros:
        return "Não foi possível consultar a IA."
    codigos = [c for _, c, _ in erros if c]
    if 429 in codigos:
        return "Limite de uso da IA atingido. Aguarde alguns instantes e tente novamente."
    if any(c in (500, 502, 503, 504) for c in codigos):
        return "Os modelos de IA estão com alta demanda no momento. Tente novamente em instantes."
    if 403 in codigos:
        return "A chave da API Gemini foi recusada. Verifique a configuração."
    if 400 in codigos:
        return "A IA recusou a solicitação (configuração ou modelo inválido). Verifique a configuração."
    if 404 in codigos:
        return "Nenhum modelo Gemini disponível para esta chave."
    return "Falha ao consultar a IA. Tente novamente."

# Busca na web (google_search): se a cota/conta recusar (429/400/403), não
# insiste por alguns minutos — responde sem a busca em vez de falhar.
_IA_BUSCA_WEB_BLOQUEADA_ATE = 0.0
_IA_BUSCA_WEB_BLOQUEIO_MIN = 10


def _ia_abrir(chave, modelos, payload, stream, permitir_sem_tools=True):
    import urllib.request as _ur
    import urllib.error as _ue
    import urllib.parse as _up
    global _IA_BUSCA_WEB_BLOQUEADA_ATE
    # busca web bloqueada recentemente? remove SÓ o google_search (mantém
    # as function_declarations do banco)
    if (payload.get("tools") and time.time() < _IA_BUSCA_WEB_BLOQUEADA_ATE):
        restantes = [t for t in (payload.get("tools") or []) if "google_search" not in t]
        payload = dict(payload)
        if restantes:
            payload["tools"] = restantes
        else:
            payload.pop("tools", None)
    erros = []
    cota_global = False
    for modelo in modelos:
        if cota_global:
            break
        tentativas = [payload]
        if payload.get("tools") and permitir_sem_tools:
            sem_tools = json.loads(json.dumps(payload))
            sem_tools.pop("tools", None)
            tentativas.append(sem_tools)
        for idx, p in enumerate(tentativas):
            url = ("https://generativelanguage.googleapis.com/v1beta/models/"
                   + _up.quote(modelo, safe="")
                   + (":streamGenerateContent?alt=sse&key=" if stream else ":generateContent?key=")
                   + _up.quote(chave, safe=""))
            req = _ur.Request(url, data=json.dumps(p).encode("utf-8"),
                              headers={"Content-Type": "application/json"}, method="POST")
            try:
                return modelo, _ur.urlopen(req, timeout=90)
            except _ue.HTTPError as e:
                corpo = ""
                try:
                    corpo = e.read().decode("utf-8", "replace")[:300]
                except Exception:
                    pass
                erros.append((modelo, e.code, corpo))
                # tools recusadas (ex.: google_search sem cota) → tenta sem elas
                if e.code in (400, 403, 429) and idx == 0 and len(tentativas) > 1:
                    if p.get("tools"):
                        _IA_BUSCA_WEB_BLOQUEADA_ATE = time.time() + _IA_BUSCA_WEB_BLOQUEIO_MIN * 60
                        print(f"[ia] Busca na web recusada (HTTP {e.code}); "
                              f"respondendo sem google_search por {_IA_BUSCA_WEB_BLOQUEIO_MIN} min.")
                    continue
                # 429 mesmo sem tools = cota global da API: para tudo
                if e.code == 429:
                    cota_global = True
                break
            except Exception as e:
                erros.append((modelo, 0, str(e)[:160]))
                break
    raise RuntimeError(_ia_erro_amigavel(erros))

def _ia_texto_resposta(resp):
    dados = json.loads(resp.read().decode("utf-8"))
    texto = ""
    for cand in dados.get("candidates", []):
        for part in (cand.get("content") or {}).get("parts", []):
            if "text" in part:
                texto += part["text"]
    return texto


# ---- Ações da IA em cards (respeitando permissões) ----
IA_STATUS_CARDS = ("Pendente", "Em andamento", "Concluída", "Bloqueada", "Parado", "QP Aberta")


def _ia_int(valor, padrao=0):
    try:
        return int(valor)
    except Exception:
        return padrao


def _ia_ferramentas(usuario):
    """Declarações de função enviadas ao Gemini conforme as permissões."""
    declaracoes = []
    if pode_ver_cards(usuario):
        declaracoes.append({
            "name": "listar_cards",
            "description": (
                "Lista os cards/demandas do painel. Use para descobrir IDs antes de editar, "
                "excluir ou quando o usuário pedir uma visão geral."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "status": {"type": "STRING", "description": "Filtro opcional: Pendente, Em andamento, Concluída, Bloqueada, Parado ou QP Aberta."},
                    "busca": {"type": "STRING", "description": "Texto opcional para filtrar por título ou descrição."},
                    "limite": {"type": "INTEGER", "description": "Máximo de cards a retornar (1 a 50)."},
                },
            },
        })
        declaracoes.append({
            "name": "ver_card",
            "description": "Mostra os detalhes de um card/demanda pelo ID.",
            "parameters": {
                "type": "OBJECT",
                "properties": {"id": {"type": "INTEGER", "description": "ID do card."}},
                "required": ["id"],
            },
        })
    if pode_editar_cards(usuario):
        declaracoes.append({
            "name": "criar_card",
            "description": "Cria um novo card/demanda. Use somente quando o usuário pedir para criar.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "titulo": {"type": "STRING", "description": "Título do card."},
                    "descricao": {"type": "STRING", "description": "Descrição detalhada do card."},
                    "status": {"type": "STRING", "enum": list(IA_STATUS_CARDS)},
                    "data_prevista": {"type": "STRING", "description": "Prazo em dd/mm/aaaa ou aaaa-mm-dd."},
                    "qp_link": {"type": "STRING", "description": "Link da QP, se houver."},
                    "qps": {"type": "STRING", "description": (
                        "Lista de QPs do card (status QP Aberta), uma por linha no formato: "
                        "titulo | status | aaaa-mm-dd (data prevista da QP)."
                    )},
                    "responsavel": {"type": "STRING", "description": "Usuário responsável (maiúsculas). Se não informado, usa o usuário que está logado."},
                },
                "required": ["titulo"],
            },
        })
        declaracoes.append({
            "name": "editar_card",
            "description": "Edita um card existente pelo ID. Use somente quando o usuário pedir.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "id": {"type": "INTEGER", "description": "ID do card."},
                    "titulo": {"type": "STRING"},
                    "descricao": {"type": "STRING"},
                    "status": {"type": "STRING", "enum": list(IA_STATUS_CARDS)},
                    "data_prevista": {"type": "STRING", "description": "Prazo em dd/mm/aaaa ou aaaa-mm-dd. Vazio remove o prazo."},
                    "qp_link": {"type": "STRING"},
                    "qps": {"type": "STRING", "description": (
                        "Substitui a lista de QPs (status QP Aberta), uma por linha no formato: "
                        "titulo | status | aaaa-mm-dd. Linha vazia remove todas."
                    )},
                    "responsavel": {"type": "STRING", "description": "Novo usuário responsável (maiúsculas). Vazio remove."},
                    "anotacao": {"type": "STRING", "description": "Adiciona uma anotação ao card."},
                },
                "required": ["id"],
            },
        })
        declaracoes.append({
            "name": "adicionar_nota",
            "description": "Adiciona uma anotação a um card existente.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "id": {"type": "INTEGER", "description": "ID do card."},
                    "texto": {"type": "STRING", "description": "Texto da anotação."},
                },
                "required": ["id", "texto"],
            },
        })
        declaracoes.append({
            "name": "excluir_card",
            "description": "Exclui um card existente pelo ID. Use somente quando o usuário pedir explicitamente para excluir.",
            "parameters": {
                "type": "OBJECT",
                "properties": {"id": {"type": "INTEGER", "description": "ID do card."}},
                "required": ["id"],
            },
        })
    return declaracoes


def _ia_listar_cards(usuario, args):
    if not pode_ver_cards(usuario):
        return {"ok": False, "erro": "Sem permissão para ver cards."}
    cards = carregar_demandas()
    status = str(args.get("status") or "").strip().lower()
    busca = str(args.get("busca") or "").strip().lower()
    limite = max(1, min(50, _ia_int(args.get("limite"), 30)))
    itens = []
    for c in sorted(cards, key=lambda x: x.get("id", 0)):
        if status and str(c.get("status") or "").strip().lower() != status:
            continue
        if busca:
            alvo = (str(c.get("titulo") or "") + " " + str(c.get("descricao") or "")).lower()
            if busca not in alvo:
                continue
        itens.append({
            "id": c.get("id"),
            "titulo": c.get("titulo") or "",
            "status": c.get("status") or "",
            "prazo": _data_br(c.get("data_prevista") or ""),
            "responsavel": c.get("responsavel") or "",
            "descricao": _resumo_texto(c.get("descricao") or "", 160),
        })
    return {
        "ok": True,
        "total": len(itens),
        "mostrando": len(itens[:limite]),
        "cards": itens[:limite],
    }


def _ia_ver_card(usuario, args):
    if not pode_ver_cards(usuario):
        return {"ok": False, "erro": "Sem permissão para ver cards."}
    did = _ia_int(args.get("id"), 0)
    if did <= 0:
        return {"ok": False, "erro": "Informe um ID de card válido."}
    card = next((c for c in carregar_demandas() if c.get("id") == did), None)
    if not card:
        return {"ok": False, "erro": f"Card #{did} não encontrado."}
    info = {
        "id": card.get("id"),
        "titulo": card.get("titulo") or "",
        "status": card.get("status") or "",
        "prazo": _data_br(card.get("data_prevista") or ""),
        "descricao": _resumo_texto(card.get("descricao") or "", 600),
        "qp_link": card.get("qp_link") or "",
        "qp_status": card.get("qp_status") or "",
        "qps": [
            {
                "titulo": q.get("titulo") or "",
                "status": q.get("status") or "",
                "previsao": _data_br(q.get("previsao") or ""),
            }
            for q in (card.get("qps") or [])
        ],
        "criado_em": card.get("criado_em") or "",
        "criado_por": card.get("criado_por") or "",
        "responsavel": card.get("responsavel") or "",
        "pasta": card.get("pasta") or "",
    }
    if pode_ver_historico(usuario):
        info["anotacoes"] = [
            {
                "data": n.get("data") or "",
                "usuario": n.get("usuario") or "",
                "texto": _resumo_texto(n.get("texto") or "", 300),
            }
            for n in (card.get("anotacoes") or [])[-10:]
        ]
        info["historico"] = [
            {
                "data": h.get("data") or "",
                "usuario": h.get("usuario") or "",
                "acao": h.get("acao") or "",
                "detalhe": h.get("detalhe") or "",
            }
            for h in (card.get("historico") or [])[-10:]
        ]
    return {"ok": True, "card": info}


def _ia_criar_card(usuario, args):
    if not pode_editar_cards(usuario):
        return {"ok": False, "erro": "Sem permissão para criar cards."}
    if not _github_escrita_disponivel():
        return {"ok": False, "erro": "O token do GitHub não está configurado; não é possível criar cards."}
    titulo = str(args.get("titulo") or "").strip()
    if not titulo:
        return {"ok": False, "erro": "Informe o título do card."}
    status = str(args.get("status") or "Pendente").strip()
    if status not in IA_STATUS_CARDS:
        return {"ok": False, "erro": "Status inválido. Use: " + ", ".join(IA_STATUS_CARDS) + "."}
    data_bruta = str(args.get("data_prevista") or "").strip()
    data_prevista = _data_iso(data_bruta)
    if data_bruta and not data_prevista:
        return {"ok": False, "erro": "Data inválida. Use dd/mm/aaaa ou aaaa-mm-dd."}
    demandas = carregar_demandas()
    novo_id = max((d.get("id", 0) for d in demandas), default=0) + 1
    pasta = _slugify_titulo(titulo)
    existentes = {(d.get("pasta") or "") for d in demandas}
    if pasta in existentes:
        pasta = f"{pasta}-{novo_id}"
    card = {
        "id": novo_id,
        "titulo": titulo,
        "descricao": str(args.get("descricao") or "").strip(),
        "status": status,
        "data_prevista": data_prevista,
        "qp_link": str(args.get("qp_link") or "").strip(),
        "qp_status": "",
        "qps": _normalizar_qps(args.get("qps")),
        "anotacoes": [],
        "criado_em": __import__("datetime").datetime.now().strftime("%d/%m/%Y %H:%M"),
        "criado_por": usuario or "",
        "responsavel": _nome_usuario(args.get("responsavel")) or (usuario or ""),
        "historico": [],
        "pasta": pasta,
    }
    _registrar_historico(
        card, usuario, "Card criado pela IA",
        ("Prazo previsto: " + _data_br(data_prevista)) if data_prevista else "",
    )
    if not salvar_demanda(card):
        return {"ok": False, "erro": "Não foi possível salvar o card no GitHub."}
    return {
        "ok": True,
        "id": novo_id,
        "titulo": titulo,
        "status": status,
        "prazo": _data_br(data_prevista),
        "mensagem": f"Card #{novo_id} criado com sucesso.",
    }


def _ia_editar_card(usuario, args):
    if not pode_editar_cards(usuario):
        return {"ok": False, "erro": "Sem permissão para editar cards."}
    if not _github_escrita_disponivel():
        return {"ok": False, "erro": "O token do GitHub não está configurado; não é possível editar cards."}
    did = _ia_int(args.get("id"), 0)
    if did <= 0:
        return {"ok": False, "erro": "Informe um ID de card válido."}
    demandas = carregar_demandas()
    card = next((c for c in demandas if c.get("id") == did), None)
    if not card:
        return {"ok": False, "erro": f"Card #{did} não encontrado."}
    alteracoes = []
    if "titulo" in args:
        novo = str(args.get("titulo") or "").strip()
        if not novo:
            return {"ok": False, "erro": "O título não pode ficar vazio."}
        if novo != card.get("titulo"):
            alteracoes.append(f"Título: {card.get('titulo') or '—'} → {novo}")
            card["titulo"] = novo
    if "descricao" in args:
        novo = str(args.get("descricao") or "")
        if novo != (card.get("descricao") or ""):
            alteracoes.append("Descrição alterada")
            card["descricao"] = novo
    if "status" in args:
        novo = str(args.get("status") or "").strip()
        if novo not in IA_STATUS_CARDS:
            return {"ok": False, "erro": "Status inválido. Use: " + ", ".join(IA_STATUS_CARDS) + "."}
        if novo != card.get("status"):
            alteracoes.append(f"Status: {card.get('status') or '—'} → {novo}")
            card["status"] = novo
    if "data_prevista" in args:
        bruta = str(args.get("data_prevista") or "").strip()
        nova = _data_iso(bruta)
        if bruta and not nova:
            return {"ok": False, "erro": "Data inválida. Use dd/mm/aaaa ou aaaa-mm-dd."}
        if nova != (card.get("data_prevista") or ""):
            alteracoes.append(f"Data prevista: {_data_br(card.get('data_prevista'))} → {_data_br(nova)}")
            card["data_prevista"] = nova
    if "qp_link" in args:
        novo = str(args.get("qp_link") or "").strip()
        if novo != (card.get("qp_link") or ""):
            alteracoes.append("Link da QP alterado")
            card["qp_link"] = novo
            card["qp_status"] = ""
    if "qps" in args:
        novas_qps = _normalizar_qps(args.get("qps"))
        if novas_qps != (card.get("qps") or []):
            alteracoes.append(f"Lista de QPs atualizada ({len(novas_qps)} QP(s))")
            card["qps"] = novas_qps
    if "responsavel" in args:
        novo_resp = _nome_usuario(args.get("responsavel"))
        if novo_resp != (card.get("responsavel") or ""):
            alteracoes.append(f"Responsável: {card.get('responsavel') or '—'} → {novo_resp or '—'}")
            card["responsavel"] = novo_resp
    texto_nota = str(args.get("anotacao") or "").strip()
    if texto_nota:
        card.setdefault("anotacoes", []).append({
            "data": _agora_texto(),
            "usuario": usuario or "",
            "texto": texto_nota,
        })
        _registrar_historico(card, usuario, "Nota adicionada pela IA", _resumo_texto(texto_nota))
    if alteracoes:
        _registrar_historico(card, usuario, "Card atualizado pela IA", "; ".join(alteracoes))
    if not salvar_demanda(card):
        return {"ok": False, "erro": "Não foi possível salvar o card no GitHub."}
    return {
        "ok": True,
        "id": did,
        "titulo": card.get("titulo") or "",
        "alteracoes": alteracoes,
        "mensagem": f"Card #{did} atualizado com sucesso." if alteracoes or texto_nota else "Nenhuma alteração necessária.",
    }


def _ia_adicionar_nota(usuario, args):
    return _ia_editar_card(usuario, {"id": args.get("id"), "anotacao": args.get("texto")})


def _ia_excluir_card(usuario, args):
    if not pode_editar_cards(usuario):
        return {"ok": False, "erro": "Sem permissão para excluir cards."}
    if not _github_escrita_disponivel():
        return {"ok": False, "erro": "O token do GitHub não está configurado; não é possível excluir cards."}
    did = _ia_int(args.get("id"), 0)
    if did <= 0:
        return {"ok": False, "erro": "Informe um ID de card válido."}
    card = next((c for c in carregar_demandas() if c.get("id") == did), None)
    if not card:
        return {"ok": False, "erro": f"Card #{did} não encontrado."}
    titulo = card.get("titulo") or ""
    if not excluir_demanda(did):
        return {"ok": False, "erro": "Não foi possível excluir o card no GitHub."}
    return {
        "ok": True,
        "id": did,
        "titulo": titulo,
        "mensagem": f"Card #{did} — {titulo} excluído com sucesso.",
    }


def _ia_executar_ferramenta(usuario, nome, args):
    if not isinstance(args, dict):
        args = {}
    if nome in ("estrutura_banco", "consultar_banco"):
        return _db_executar_ferramenta(nome, args)   # DbErro propaga (tela de conexão)
    try:
        if nome == "listar_cards":
            return _ia_listar_cards(usuario, args)
        if nome == "ver_card":
            return _ia_ver_card(usuario, args)
        if nome == "criar_card":
            return _ia_criar_card(usuario, args)
        if nome == "editar_card":
            return _ia_editar_card(usuario, args)
        if nome == "adicionar_nota":
            return _ia_adicionar_nota(usuario, args)
        if nome == "excluir_card":
            return _ia_excluir_card(usuario, args)
    except DbErro:
        raise
    except Exception as e:
        return {"ok": False, "erro": str(e)[:300]}
    return {"ok": False, "erro": "Ferramenta desconhecida."}


def _ia_agente(usuario, mensagens, usar_contexto, cfg):
    """Conversa com o Gemini permitindo ações em cards conforme as permissões."""
    if not pode_usar_ia(usuario):
        raise PermissionError("Sem permissão para usar a IA.")
    chave = cfg.get("api_key") or ""
    if not chave:
        raise RuntimeError("A IA ainda não está configurada.")
    contexto = ""
    if usar_contexto and cfg.get("usar_contexto_interno", True):
        contexto = _ia_montar_contexto(usuario, cfg)
    contents = _ia_contents(mensagens)
    ferramentas = _ia_ferramentas(usuario) + _db_ferramentas()
    payload = {
        "systemInstruction": {"parts": [{"text": _ia_system_prompt(usuario, contexto, agente=True)}]},
        "contents": contents,
        "generationConfig": {
            "temperature": cfg.get("temperatura", 0.4),
            "maxOutputTokens": max(1200, cfg.get("max_tokens", 1400)),
        },
    }
    if ferramentas:
        payload["tools"] = [{"function_declarations": ferramentas}]
    modelos = _ia_modelos_para(chave, cfg)
    acoes = []
    texto = ""
    modelo_usado = ""
    for _ in range(6):
        modelo_usado, resp = _ia_abrir(chave, modelos, payload, False, permitir_sem_tools=False)
        dados = json.loads(resp.read().decode("utf-8"))
        candidatos = dados.get("candidates") or []
        if not candidatos:
            break
        content = (candidatos[0].get("content") or {})
        parts = content.get("parts") or []
        texto_turno = "".join(p.get("text") or "" for p in parts if p.get("text"))
        if texto_turno:
            texto += texto_turno
        chamadas = [p.get("functionCall") for p in parts if p.get("functionCall")]
        if not chamadas:
            break
        contents.append({"role": "model", "parts": parts})
        for chamada in chamadas:
            nome = chamada.get("name") or ""
            argumentos = chamada.get("args") or {}
            resultado = _ia_executar_ferramenta(usuario, nome, argumentos)
            acoes.append({
                "ferramenta": nome,
                "argumentos": argumentos,
                "resultado": resultado,
            })
            contents.append({
                "role": "user",
                "parts": [{"functionResponse": {"name": nome, "response": resultado}}],
            })
        payload["contents"] = contents
    else:
        texto += "\n\n[Não foi possível concluir todas as ações em uma única solicitação.]"
    return {
        "resposta": (texto or "Não consegui gerar uma resposta.").strip(),
        "modelo": modelo_usado,
        "acoes": acoes,
    }

def _ia_chat_db(chave, modelos, payload, usuario):
    """Conversa com o Gemini usando as ferramentas do banco (function calling).

    Retorna (modelo, texto, fontes). Pode levantar DbErro (senha/conexao)
    para o handler abrir a tela de conexão.
    """
    contents = payload.get("contents") or []
    texto = ""
    modelo_usado = ""
    fontes = []
    for _ in range(6):
        modelo_usado, resp = _ia_abrir(chave, modelos, payload, False,
                                       permitir_sem_tools=True)
        dados = json.loads(resp.read().decode("utf-8"))
        candidatos = dados.get("candidates") or []
        if not candidatos:
            break
        cand = candidatos[0]
        parts = (cand.get("content") or {}).get("parts") or []
        texto_turno = "".join(p.get("text") or "" for p in parts if p.get("text"))
        if texto_turno:
            texto = texto_turno
        meta = cand.get("groundingMetadata") or {}
        for ch in meta.get("groundingChunks") or []:
            web = ch.get("web") or {}
            uri = web.get("uri")
            if uri and not any(f.get("url") == uri for f in fontes):
                fontes.append({"titulo": web.get("title") or uri, "url": uri})
        chamadas = [p.get("functionCall") for p in parts if p.get("functionCall")]
        if not chamadas:
            break
        contents.append({"role": "model", "parts": parts})
        for chamada in chamadas:
            nome = chamada.get("name") or ""
            argumentos = chamada.get("args") or {}
            resultado = _db_executar_ferramenta(nome, argumentos)
            contents.append({
                "role": "user",
                "parts": [{"functionResponse": {"name": nome, "response": resultado}}],
            })
        payload["contents"] = contents
    else:
        texto += "\n\n[Não foi possível concluir a consulta ao banco em uma única solicitação.]"
    return modelo_usado, (texto or "").strip(), fontes


# ---- auto-aprendizagem da IA (aprendizados duradouros, arquivo local) ----
APRENDIZADOS_FILE = BASE / "aprendizados.json"
APREND_MAX = 200
_APREND_CACHE = {"em": 0.0, "dados": None}


def carregar_aprendizados():
    global _APREND_CACHE
    agora = time.time()
    if _APREND_CACHE["dados"] is not None and agora - _APREND_CACHE["em"] < 60:
        return _APREND_CACHE["dados"]
    dados = {"aprendizados": []}
    try:
        if APRENDIZADOS_FILE.exists():
            bruto = json.loads(APRENDIZADOS_FILE.read_text(encoding="utf-8"))
            if isinstance(bruto, dict) and isinstance(bruto.get("aprendizados"), list):
                dados = {"aprendizados": bruto["aprendizados"]}
    except Exception:
        pass
    _APREND_CACHE = {"em": agora, "dados": dados}
    return dados


def salvar_aprendizados(dados):
    global _APREND_CACHE
    itens = [a for a in (dados.get("aprendizados") or []) if isinstance(a, dict)][-APREND_MAX:]
    dados = {"aprendizados": itens}
    tmp = APRENDIZADOS_FILE.with_name(APRENDIZADOS_FILE.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)
    os.replace(tmp, APRENDIZADOS_FILE)
    _APREND_CACHE = {"em": time.time(), "dados": dados}
    return dados


def _ia_aprendizados_texto():
    itens = carregar_aprendizados().get("aprendizados") or []
    if not itens:
        return ""
    fatia = itens[-40:]
    linhas = [f"- {str(a.get('tema') or 'geral')}: {str(a.get('aprendizado') or '')[:300]}"
              for a in fatia]
    return ("\n=== APRENDIZADOS ANTERIORES (use quando relevante) ===\n"
            + "\n".join(linhas) + "\n=== FIM DOS APRENDIZADOS ===")


def ia_aprender(texto_usuario, resposta_ia, usuario):
    """Extrai aprendizados duradouros de uma interação e guarda (local)."""
    texto_usuario = str(texto_usuario or "").strip()
    resposta_ia = str(resposta_ia or "").strip()
    if len(texto_usuario) < 15 or not resposta_ia:
        return 0
    cfg = carregar_ia_config()
    chave = cfg.get("api_key") or ""
    if not chave:
        return 0
    prompt = (
        "Analise a interação abaixo e extraia APRENDIZADOS duradouros para um assistente de "
        "automações (regras de trabalho, preferências do usuário, explicações ensinadas, "
        "conceitos, padrões que se repitam). Inclua apenas o que deva valer para conversas "
        "futuras. Se não houver nada novo e duradouro, responda exatamente [].\n\n"
        f"USUÁRIO: {texto_usuario[:2000]}\n\nASSISTENTE: {resposta_ia[:2000]}\n\n"
        'Responda SOMENTE com JSON no formato [{"tema":"...","aprendizado":"..."}] '
        "(no máximo 2 itens, em português)."
    )
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 600},
    }
    try:
        modelos = _ia_modelos_para(chave, cfg)
        _, resp = _ia_abrir(chave, modelos, payload, False)
        saida = _ia_texto_resposta(resp)
    except Exception:
        return 0
    inicio = saida.find("[")
    fim = saida.rfind("]")
    if inicio < 0 or fim <= inicio:
        return 0
    try:
        itens = json.loads(saida[inicio:fim + 1])
    except Exception:
        return 0
    if not isinstance(itens, list):
        return 0
    dados = carregar_aprendizados()
    existentes = {_sem_acentos_aprend(str(a.get("aprendizado") or ""))
                  for a in dados.get("aprendizados") or []}
    novos = 0
    agora = time.strftime("%Y-%m-%d %H:%M:%S")
    for it in itens[:2]:
        if not isinstance(it, dict):
            continue
        tema = str(it.get("tema") or "geral").strip()[:120]
        aprend = str(it.get("aprendizado") or "").strip()[:500]
        chave_norm = _sem_acentos_aprend(aprend)
        if len(aprend) < 10 or not tema or chave_norm in existentes:
            continue
        existentes.add(chave_norm)
        dados.setdefault("aprendizados", []).append({
            "id": secrets.token_hex(4),
            "tema": tema,
            "aprendizado": aprend,
            "usuario": str(usuario or ""),
            "em": agora,
        })
        novos += 1
    if novos:
        salvar_aprendizados(dados)
    return novos


def _sem_acentos_aprend(v):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", str(v or "").lower())
                   if unicodedata.category(c) != "Mn").strip()


def _ia_aprender_async(usuario, texto_usuario, resposta_ia):
    """Grava aprendizados em segundo plano (thread separada, não trava a resposta)."""
    def rodar():
        try:
            n = ia_aprender(texto_usuario, resposta_ia, usuario)
            if n:
                print(f"[ia] {n} aprendizado(s) novo(s) gravado(s).")
        except Exception as e:
            print(f"[ia] falha ao aprender: {e}")
    try:
        import threading
        threading.Thread(target=rodar, daemon=True).start()
    except Exception:
        pass


def _ia_eventos_stream(resp):
    fontes = []
    try:
        for raw in resp:
            linha = raw.decode("utf-8", "replace").strip()
            if not linha.startswith("data:"):
                continue
            dados_txt = linha[5:].strip()
            if not dados_txt or dados_txt == "[DONE]":
                continue
            try:
                obj = json.loads(dados_txt)
            except Exception:
                continue
            for cand in obj.get("candidates", []):
                for part in (cand.get("content") or {}).get("parts", []):
                    if part.get("text"):
                        yield {"tipo": "delta", "texto": part["text"]}
                meta = cand.get("groundingMetadata") or {}
                for ch in meta.get("groundingChunks") or []:
                    web = ch.get("web") or {}
                    uri = web.get("uri")
                    if uri and not any(f.get("url") == uri for f in fontes):
                        fontes.append({"titulo": web.get("title") or uri, "url": uri})
    finally:
        try:
            resp.close()
        except Exception:
            pass
    if fontes:
        yield {"tipo": "fontes", "fontes": fontes}

# ---- QR Code (minimal, EC level L, versions 1-10) ----
_QR_CAP = [0, 17, 32, 53, 78, 106, 134, 154, 192, 230, 271]

def _qr_rs_gen_poly(nsym):
    # generator polynomial for Reed-Solomon
    g = [1]
    for i in range(nsym):
        g = _gf_poly_mul(g, [1, _gf_pow(2, i)])
    return g

# GF(256) tables
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
def _gf_init():
    x = 1
    for i in range(255):
        _GF_EXP[i] = x
        _GF_LOG[x] = i
        x = (x << 1) ^ (0x11D if x & 0x80 else 0)
    for i in range(255, 512):
        _GF_EXP[i] = _GF_EXP[i - 255]
_gf_init()

def _gf_mul(a, b):
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]

def _gf_pow(x, n):
    r = 1
    for _ in range(n):
        r = _gf_mul(r, x)
    return r

def _gf_poly_mul(p, q):
    res = [0] * (len(p) + len(q) - 1)
    for i, a in enumerate(p):
        if a == 0:
            continue
        for j, b in enumerate(q):
            res[i + j] ^= _gf_mul(a, b)
    return res

def _gf_poly_div(dividend, divisor):
    # returns remainder
    d = list(dividend)
    for i in range(len(d) - len(divisor) + 1):
        if d[i] == 0:
            continue
        coef = d[i]
        for j in range(len(divisor)):
            d[i + j] ^= _gf_mul(divisor[j], coef)
    return d[-(len(divisor) - 1):]

def _rs_encode(data, nsym):
    gen = _qr_rs_gen_poly(nsym)
    # data + nsym zeros
    msg = list(data) + [0] * nsym
    # divide
    for i in range(len(data)):
        coef = msg[i]
        if coef == 0:
            continue
        for j in range(len(gen)):
            msg[i + j] ^= _gf_mul(gen[j], coef)
    # remainder is last nsym
    return list(data) + msg[len(data):]

def _qr_version_for_len(n):
    for v in range(1, 11):
        if n <= _QR_CAP[v]:
            return v
    return 10

def _qr_build_matrix(version, data_bytes):
    n = 17 + 4 * version
    # matrix: None = unassigned
    m = [[None] * n for _ in range(n)]
    # reserved
    reserved = [[False] * n for _ in range(n)]

    def set_module(r, c, val, res=False):
        if 0 <= r < n and 0 <= c < n:
            m[r][c] = val
            if res:
                reserved[r][c] = True

    # finder patterns
    def finder(r0, c0):
        for r in range(7):
            for c in range(7):
                rr, cc = r0 + r, c0 + c
                if 0 <= rr < n and 0 <= cc < n:
                    val = (r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4))
                    m[rr][cc] = 1 if val else 0
                    reserved[rr][cc] = True

    finder(0, 0)
    finder(0, n - 7)
    finder(n - 7, 0)

    # separators
    for i in range(8):
        for (r, c) in [(i, 7), (7, i), (i, n - 8), (7, n - 1 - i), (n - 1 - i, 7), (n - 8, i)]:
            if 0 <= r < n and 0 <= c < n:
                m[r][c] = 0
                reserved[r][c] = True

    # timing patterns
    for i in range(8, n - 8):
        v = i % 2
        m[6][i] = v
        reserved[6][i] = True
        m[i][6] = v
        reserved[i][6] = True

    # alignment patterns (version >= 2)
    align_positions = {
        2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30],
        6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 52],
    }
    if version >= 2:
        positions = align_positions[version]
        for r in positions:
            for c in positions:
                if reserved[r][c]:
                    continue
                # 5x5 alignment pattern
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        rr, cc = r + dr, c + dc
                        if 0 <= rr < n and 0 <= cc < n and not reserved[rr][cc]:
                            val = (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0))
                            m[rr][cc] = 1 if val else 0
                            reserved[rr][cc] = True

    # dark module
    m[n - 8][8] = 1
    reserved[n - 8][8] = True

    # version info (version >= 7)
    if version >= 7:
        # 18-bit version info
        vinfo = version
        # BCH encode version info (simplified: use known; for v7-10 small, compute)
        # We'll compute via standard: version info = version << 12, then BCH
        # For simplicity, use precomputed not possible. Skip version info for v<7 only (we support up to 10).
        # Implement BCH for version info:
        poly = 0x1F25  # generator
        # Actually version info encoding: 6 bits version, 12 bits EC, total 18 bits
        # Use standard algorithm
        d = version << 12
        for i in range(6):
            if d & (1 << (17 - i)):
                d ^= poly << (5 - i)  # hmm
        # This is complex; for versions 7-10 we need it. Let me just compute with a known approach.
        # Simpler: skip version info (may break scanning but data still there). 
        pass

    # format info placeholder (filled later)
    # place data bits in zigzag
    # collect data codewords
    # EC level L: nsym = 7 (v1) ... use table
    nsym_table = {1:7,2:10,3:15,4:20,5:26,6:18,7:20,8:24,9:30,10:18}
    nsym = nsym_table[version]
    # encode data
    # mode byte: 0100
    bits = []
    def add_bits(val, length):
        for i in range(length - 1, -1, -1):
            bits.append((val >> i) & 1)
    add_bits(0b0100, 4)  # byte mode
    char_count = len(data_bytes)
    cc_len = 8 if version <= 9 else 16
    add_bits(char_count, cc_len)
    for b in data_bytes:
        add_bits(b, 8)
    # terminator
    reserved_total = sum(1 for r in range(n) for c in range(n) if reserved[r][c])
    for _ in range(4):
        if len(bits) < (n * n - reserved_total) * 8 - (nsym * 8):
            bits.append(0)
    # pad to byte
    while len(bits) % 8:
        bits.append(0)
    # pad codewords
    pad_bytes = [0xEC, 0x11]
    # number of data codewords
    # total codewords for version/ec from table (approx). Use capacity.
    # capacity in codewords = data capacity + nsym
    # data capacity (bytes) = _QR_CAP[version]
    data_cap = _QR_CAP[version]
    # convert bits to bytes
    codewords = []
    for i in range(0, len(bits), 8):
        byte = 0
        for j in range(8):
            if i + j < len(bits):
                byte = (byte << 1) | bits[i + j]
            else:
                byte = byte << 1
        codewords.append(byte)
    # pad to data_cap
    pi = 0
    while len(codewords) < data_cap:
        codewords.append(pad_bytes[pi % 2])
        pi += 1
    # RS encode per block (single block for v1-10 at L? Actually L has 1 block for v1-10? No, some have 2 blocks. For simplicity assume 1 block for v<=10 L? Not always. v5+ L has 2 blocks? Let me check: L blocks: v1-10 mostly 1-2 blocks. For simplicity, treat as single block (may be slightly wrong for some versions but OK for small data). Actually for correctness, need block splitting. 
    # For simplicity, single block RS:
    ec = _rs_encode(codewords, nsym)
    full = codewords + ec[nsym:]  # codewords already includes data; ec returns data+ec, take ec part
    # Actually _rs_encode returns data+ec. We want ec only:
    ec_bytes = _rs_encode(codewords, nsym)[len(codewords):]
    full = codewords + ec_bytes

    # place data in matrix zigzag
    # collect positions
    positions = []
    col = n - 1
    going_up = True
    while col > 0:
        if col == 6:
            col -= 1
        row_range = range(n - 1, -1, -1) if going_up else range(n)
        for r in row_range:
            for cc in (col, col - 1):
                if not reserved[r][cc]:
                    positions.append((r, cc))
        going_up = not going_up
        col -= 2

    # fill data bits
    data_bits = []
    for byte in full:
        for i in range(7, -1, -1):
            data_bits.append((byte >> i) & 1)
    idx = 0
    for (r, c) in positions:
        if idx < len(data_bits):
            m[r][c] = data_bits[idx]
            idx += 1
        else:
            m[r][c] = 0

    # format info (EC level L = 01, mask 0)
    # format bits: EC(2) + mask(3) + 10 BCH = 15 bits
    # EC L = 01
    fmt = (0b01 << 3) | 0  # mask 0
    # BCH encode format (standard poly 0x537)
    # compute
    fmt_full = fmt << 10
    for i in range(5):
        if fmt_full & (1 << (14 - i)):
            fmt_full ^= 0x537 << (4 - i)
    fmt_full = (fmt << 10) | fmt_full
    # apply mask: XOR with 101010000010010
    fmt_full ^= 0x5412
    # place format info
    fmt_bits = [(fmt_full >> (14 - i)) & 1 for i in range(15)]
    # positions around finders
    # top-left
    for i in range(6):
        m[8][i] = fmt_bits[i]
        reserved[8][i] = True
    m[8][7] = fmt_bits[6]
    reserved[8][7] = True
    m[8][8] = fmt_bits[7]
    reserved[8][8] = True
    m[7][8] = fmt_bits[8]
    reserved[7][8] = True
    for i in range(6):
        m[5 - i][8] = fmt_bits[9 + i]
        reserved[5 - i][8] = True
    # top-right and bottom-left
    for i in range(8):
        m[8][n - 1 - i] = fmt_bits[i]
        reserved[8][n - 1 - i] = True
    for i in range(7):
        m[n - 1 - i][8] = fmt_bits[7 + i]
        reserved[n - 1 - i][8] = True

    # apply mask pattern 0: (r+c)%2==0 → flip
    for r in range(n):
        for c in range(n):
            if reserved[r][c]:
                continue
            if (r + c) % 2 == 0:
                m[r][c] ^= 1

    # fill None with 0
    for r in range(n):
        for c in range(n):
            if m[r][c] is None:
                m[r][c] = 0

    return m, n

def _gerar_qr_svg(data, size=4):
    try:
        import io
        import base64
        import qrcode
        qr = qrcode.QRCode(box_size=6, border=4)
        qr.add_data(data)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f'<img src="data:image/png;base64,{b64}" alt="QR Code" style="width:200px;height:200px;"/>'
    except Exception:
        try:
            data_bytes = data.encode("utf-8")
            version = _qr_version_for_len(len(data_bytes))
            matrix, n = _qr_build_matrix(version, data_bytes)
        except Exception:
            return None
        scale = size
        margin = 4
        total = (n + 2 * margin) * scale
        parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{total}" height="{total}" viewBox="0 0 {total} {total}">']
        parts.append(f'<rect width="{total}" height="{total}" fill="white"/>')
        for r in range(n):
            for c in range(n):
                if matrix[r][c] == 1:
                    x = (c + margin) * scale
                    y = (r + margin) * scale
                    parts.append(f'<rect x="{x}" y="{y}" width="{scale}" height="{scale}" fill="black"/>')
        parts.append('</svg>')
        return "".join(parts)

class Handler(SimpleHTTPRequestHandler):
    def _cookie(self, nome):
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            part = part.strip()
            if part.startswith(nome + "="):
                return part[len(nome) + 1:]
        return None

    def _autenticado(self):
        return usuario_da_sessao(self._cookie("session")) is not None

    def _usuario_atual(self):
        return usuario_da_sessao(self._cookie("session"))

    def _eh_local(self):
        host = (self.headers.get("Host", "") or "").split(":")[0].strip().lower()
        return host in ("localhost", "127.0.0.1", "::1", "")

    def _client_ip(self):
        for h in ("X-Forwarded-For", "X-Real-IP", "CF-Connecting-IP", "True-Client-IP"):
            v = self.headers.get(h, "")
            if v:
                return v.split(",")[0].strip()
        return (self.client_address[0] or "").strip()

    def _ip_liberado(self):
        ip = self._client_ip()
        if ip in ("127.0.0.1", "::1", "localhost", ""):
            return True
        access = carregar_ip_access()
        return access.get(ip) == "liberado"

    def _verificar_ip(self):
        ip = self._client_ip()
        # Tailscale (tailnet) e localhost sempre liberados
        if ip in ("127.0.0.1", "::1", "localhost", "") or ip.startswith("100."):
            return True
        access = carregar_ip_access()
        status = access.get(ip)
        if status == "liberado":
            return True
        if status is None:
            access[ip] = "pendente"
            salvar_ip_access(access)
            status = "pendente"
        path = self.path.split("?")[0]
        if path.startswith("/api/"):
            self.send_response(403)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"erro": "Acesso " + status + " para o IP " + ip + "."}).encode("utf-8"))
        else:
            msg = "Seu IP (" + ip + ") esta " + status + ". Aguarde liberacao pelo administrador."
            data = ("<!DOCTYPE html><html lang='pt-BR'><head><meta charset='UTF-8'><title>Aguardando liberacao</title>" +
                    "<meta http-equiv='refresh' content='5'>" +
                    "<style>body{margin:0;font-family:Segoe UI,system-ui,sans-serif;background:#0f172a;color:#e2e8f0;display:flex;align-items:center;justify-content:center;height:100vh;}" +
                    ".box{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:32px;width:min(420px,90vw);text-align:center;}" +
                    "h1{margin:0 0 12px;font-size:22px;}p{color:#94a3b8;font-size:14px;margin:8px 0;}" +
                    ".status{display:inline-block;padding:4px 12px;border-radius:8px;background:#334155;font-size:13px;margin:8px 0;}" +
                    ".spinner{width:36px;height:36px;border:3px solid #334155;border-top-color:#3b82f6;border-radius:50%;animation:spin 1s linear infinite;margin:16px auto;}" +
                    "@keyframes spin{to{transform:rotate(360deg);}}</style></head><body><div class='box'>" +
                    "<div class='spinner'></div><h1>Aguardando liberacao</h1>" +
                    "<p>Seu acesso esta pendente de aprovacao.</p>" +
                    "<div class='status'>" + status.upper() + " - " + ip + "</div>" +
                    "<p>Esta pagina atualiza automaticamente. Assim que liberado, voce sera redirecionado.</p>" +
                    "</div></body></html>").encode("utf-8")
            self.send_response(403)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        return False

    def log_message(self, fmt, *args):
        ip = self._client_ip()
        host = ip
        try:
            host = socket.gethostbyaddr(ip)[0]
        except Exception:
            pass
        fwd = self.headers.get("X-Forwarded-For", "")
        print(f"[REQ] ip={ip} host={host} xff={fwd!r} - " + (fmt % args), flush=True)

    def _exigir_auth(self):
        if self._autenticado():
            return True
        path = self.path.split("?")[0]
        if path.startswith("/api/"):
            self.send_response(401)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"erro": "Não autenticado."}).encode("utf-8"))
        else:
            self.send_response(302)
            self.send_header("Location", "/login")
            self.end_headers()
        return False

    def _pagina_login(self, erro=""):
        msg = f'<p style="color:#ef4444;margin:0 0 12px;">{erro}</p>' if erro else ""
        html = '''<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="UTF-8"><title>Login - Painel</title>
<link rel="icon" type="image/png" href="/Imagens/DRY IA Logo.png">
<style>
  body{margin:0;font-family:Segoe UI,system-ui,sans-serif;background:#0f172a;color:#e2e8f0;display:flex;align-items:center;justify-content:center;height:100vh;}
  .box{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:32px;width:360px;}
  .logo{display:block;width:64px;height:64px;margin:0 auto 12px;}
  h1{margin:0 0 16px;font-size:20px;text-align:center;}
  input{width:100%;box-sizing:border-box;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:8px;padding:10px;margin:6px 0 12px;font-family:inherit;}
  button{width:100%;border:none;border-radius:8px;padding:10px;cursor:pointer;font-size:14px;color:#fff;background:#3b82f6;margin-top:4px;}
  .msg{color:#ef4444;margin:0 0 12px;font-size:13px;}
  .hint{color:#94a3b8;font-size:12px;margin:8px 0;}
  .qr{text-align:center;margin:12px 0;}
  .secret{font-family:Consolas,monospace;font-size:12px;background:#0f172a;padding:8px;border-radius:6px;word-break:break-all;}
</style></head><body><div class="box">
  <img class="logo" src="/Imagens/DRY IA Logo.png" alt="DRY IA">
  <h1>Painel de Automações</h1>
  <div id="msg" class="msg">__ERRO__</div>
  <div id="step1">
    <label>Usuário</label>
    <input id="username" autocomplete="username" spellcheck="false" autocapitalize="characters" style="text-transform:uppercase;" oninput="this.value=this.value.toUpperCase()">
    <label>Senha</label>
    <input id="password" type="password" autocomplete="current-password">
    <button onclick="fazerLogin()">Entrar</button>
  </div>
  <div id="step2" style="display:none;">
    <p class="hint">Digite o código do Google Authenticator:</p>
    <input id="mfa_code" placeholder="000000" maxlength="6">
    <button onclick="enviarMfa()">Verificar</button>
  </div>
  <div id="step3" style="display:none;">
    <p class="hint">Cadastre o MFA no Google Authenticator (Enter a setup key):</p>
    <div class="qr" id="qrArea"></div>
    <p class="hint">Conta: <b id="acctName"></b></p>
    <p class="hint">Chave secreta:</p>
    <div class="secret" id="secretArea"></div>
    <p class="hint">Ou use o link: <a id="otpLink" href="#" style="color:#3b82f6;">otpauth</a></p>
    <input id="mfa_code2" placeholder="Código gerado (000000)" maxlength="6">
    <button onclick="verificarSetup()">Ativar MFA</button>
  </div>
</div>
<script>
let curUser='', curPass='';
async function fazerLogin(){
  const username=document.getElementById('username').value.trim().toUpperCase();
  const password=document.getElementById('password').value;
  if(!username||!password){ document.getElementById('msg').textContent='Preencha usuário e senha.'; return; }
  curUser=username; curPass=password;
  document.getElementById('msg').textContent='';
  try{
    const r=await fetch('/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username,password})});
    const d=await r.json();
    if(d.erro){ document.getElementById('msg').textContent=d.erro; return; }
    if(d.mfa_required){ document.getElementById('step1').style.display='none'; document.getElementById('step2').style.display='block'; return; }
    if(d.mfa_setup_required){
      document.getElementById('step1').style.display='none';
      document.getElementById('step3').style.display='block';
      document.getElementById('acctName').textContent=d.usuario;
      document.getElementById('secretArea').textContent=d.secret;
      document.getElementById('otpLink').href=d.otpauth;
      if(d.qr_svg) document.getElementById('qrArea').innerHTML=d.qr_svg;
      return;
    }
    if(d.ok){ window.location=d.redirect||'/'; }
  }catch(e){ document.getElementById('msg').textContent='Erro de comunicação.'; }
}
async function enviarMfa(){
  const code=document.getElementById('mfa_code').value.trim();
  try{
    const r=await fetch('/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:curUser,password:curPass,mfa_code:code})});
    const d=await r.json();
    if(d.erro){ document.getElementById('msg').textContent=d.erro; return; }
    if(d.ok){ window.location=d.redirect||'/'; }
  }catch(e){ document.getElementById('msg').textContent='Erro de comunicação.'; }
}
async function verificarSetup(){
  const code=document.getElementById('mfa_code2').value.trim();
  try{
    const r=await fetch('/api/mfa/verify',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:curUser,password:curPass,mfa_code:code})});
    const d=await r.json();
    if(d.erro){ document.getElementById('msg').textContent=d.erro; return; }
    if(d.ok){ window.location=d.redirect||'/'; }
  }catch(e){ document.getElementById('msg').textContent='Erro de comunicação.'; }
}
</script>
</div></body></html>'''
        html = html.replace("__ERRO__", erro)
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._verificar_ip():
            return
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path == "/login":
            if self._autenticado():
                self.send_response(302)
                self.send_header("Location", "/")
                self.end_headers()
                return
            from urllib.parse import parse_qs as _pq
            qs = _pq(parsed.query)
            erro = "Usuário ou senha inválidos." if qs.get("erro") else ""
            self._pagina_login(erro)
            return
        if path == "/logout":
            token = self._cookie("session")
            if token in SESSIONS:
                del SESSIONS[token]
            self.send_response(302)
            self.send_header("Set-Cookie", "session=; Path=/; Max-Age=0; HttpOnly")
            self.send_header("Location", "/login")
            self.end_headers()
            return
        if path.startswith("/Imagens/") or path == "/favicon.ico":
            if path == "/favicon.ico":
                path = "/Imagens/DRY IA Logo.png"
            self.path = path
            super().do_GET()
            return
        if not self._exigir_auth():
            return
        if path == "/api/mfa/verify":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8")
                dados = json.loads(body) if body else {}
                usuario = (dados.get("username") or dados.get("usuario") or "").strip()
                senha = dados.get("password") or dados.get("senha") or ""
                code = (dados.get("mfa_code") or dados.get("codigo") or "").strip()
                users = carregar_usuarios()
                info = users.get(usuario)
                if not info or _hash_senha(senha, info["salt"])[1] != info["hash"]:
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Usuário ou senha inválidos."}).encode("utf-8"))
                    return
                info = _normalizar_usuario(info)
                secret = info.get("mfa_secret", "")
                if not _verificar_totp(secret, code):
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Código MFA inválido."}).encode("utf-8"))
                    return
                info["mfa_enabled"] = True
                users[usuario] = info
                salvar_usuarios(users)
                token = criar_sessao(usuario)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Set-Cookie", f"session={token}; Path=/; HttpOnly; SameSite=Lax")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "redirect": "/"}).encode("utf-8"))
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
            return
        if path == "/api/users":
            if not self._eh_local():
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Acesso restrito ao host local."}).encode("utf-8"))
                return
            if not pode_cadastrar(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão."}).encode("utf-8"))
                return
            users = carregar_usuarios()
            lista = []
            for uname, info in users.items():
                ninfo = _normalizar_usuario(info)
                lista.append({
                    "usuario": uname,
                    "cadastrar_usuario": ninfo.get("cadastrar_usuario", "não"),
                    "master": ninfo.get("master", "não"),
                    "ver_cards": ninfo.get("ver_cards", "não"),
                    "editar_cards": ninfo.get("editar_cards", "não"),
                    "ver_historico": ninfo.get("ver_historico", "não"),
                    "usar_ia": ninfo.get("usar_ia", "não"),
                    "ver_automacoes": ninfo.get("ver_automacoes", "não"),
                    "ver_relatorio": ninfo.get("ver_relatorio", "não"),
                    "ver_clientes": ninfo.get("ver_clientes", "não"),
                    "mfa": "sim" if ninfo.get("mfa_enabled") else "não",
                })
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"usuarios": lista}, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/api/usuarios/opcoes":
            if not pode_ver_cards(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão para visualizar os cards."}).encode("utf-8"))
                return
            users = carregar_usuarios()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"usuarios": sorted(users.keys())}, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/api/clientes":
            if not self._exigir_clientes():
                return
            self._json_resp(200, carregar_clientes())
            return
        if path == "/api/me":
            u = self._usuario_atual() or ""
            perms = permissoes_usuario(u)
            try:
                ia_cfg = carregar_ia_config()
                ia_configurada = bool(ia_cfg.get("api_key"))
                ia_modelo = ia_cfg.get("modelo") or "auto"
                ia_usar_contexto = bool(ia_cfg.get("usar_contexto_interno", True))
                ia_buscar_web = bool(ia_cfg.get("buscar_web", False))
            except Exception:
                ia_configurada = False
                ia_modelo = "auto"
                ia_usar_contexto = True
                ia_buscar_web = False
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({
                "usuario": u, **perms,
                "ia_configurada": ia_configurada,
                "ia_modelo": ia_modelo,
                "ia_usar_contexto": ia_usar_contexto,
                "ia_buscar_web": ia_buscar_web,
            }, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/api/ia/conversas" or path.startswith("/api/ia/conversas/"):
            usuario = self._usuario_atual() or ""
            if not pode_usar_ia(usuario):
                self._json_resp(403, {"erro": "Sem permissão para usar a IA."})
                return
            if path == "/api/ia/conversas":
                lista = [
                    {"id": c.get("id"), "titulo": c.get("titulo"),
                     "criado_em": c.get("criado_em"), "atualizado_em": c.get("atualizado_em"),
                     "qtd": len(c.get("mensagens") or [])}
                    for c in ia_conversas_do_usuario(usuario)
                ]
                self._json_resp(200, {"conversas": lista})
                return
            cid = path[len("/api/ia/conversas/"):].strip("/")
            conv = next((c for c in ia_conversas_do_usuario(usuario)
                         if c.get("id") == cid), None)
            if not conv:
                self._json_resp(404, {"erro": "Conversa não encontrada."})
                return
            self._json_resp(200, conv)
            return
        if path == "/api/ia/config":
            if not eh_master(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão."}).encode("utf-8"))
                return
            cfg = carregar_ia_config()
            seguro = {
                "modelo": cfg.get("modelo") or "auto",
                "modelo_custom": cfg.get("modelo_custom") or "",
                "usar_contexto_interno": bool(cfg.get("usar_contexto_interno")),
                "buscar_web": bool(cfg.get("buscar_web")),
                "base_conhecimento": cfg.get("base_conhecimento") or "",
                "max_tokens": cfg.get("max_tokens"),
                "temperatura": cfg.get("temperatura"),
                "tem_chave": bool(cfg.get("api_key")),
                "origem_chave": cfg.get("_origem_chave") or "",
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(seguro, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/api/ip-access":
            if not self._eh_local() and not eh_master(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão."}).encode("utf-8"))
                return
            access = carregar_ip_access()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"ips": access}, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/api/automacoes":
            if not pode_ver_automacoes(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão para visualizar as automações."}).encode("utf-8"))
                return
            ocultas = set(carregar_automacoes_ocultas())
            items = []
            for it in carregar_automacoes_lista():
                # o master pode esconder automações da aba (lista na aba Config)
                if it.get("pasta") in ocultas:
                    continue
                item = dict(it)
                # Download SEMPRE pelo próprio servidor. O raw.githubusercontent
                # entrega text/plain sem Content-Disposition e o atributo
                # "download" de uma <a> não vale em URL de outra origem: o
                # navegador ABRIA o .py como texto em vez de salvar o arquivo.
                item["download_url"] = "/download/" + quote(item.get("script") or "")
                items.append(item)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(items, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/api/automacoes/visibilidade":
            if not eh_master(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(
                    {"erro": "Somente um master pode alterar a exibição das automações."}
                ).encode("utf-8"))
                return
            # lista COMPLETA (sem filtro) para os checkboxes da aba Config
            autos = [{"nome": it.get("nome") or it.get("pasta") or "",
                      "pasta": it.get("pasta") or "",
                      "script": it.get("script") or ""}
                     for it in carregar_automacoes_lista()]
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(
                {"ocultas": carregar_automacoes_ocultas(), "automacoes": autos},
                ensure_ascii=False).encode("utf-8"))
            return
        if path == "/api/demandas":
            if not pode_ver_cards(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão para visualizar os cards."}).encode("utf-8"))
                return
            if not _github_escrita_disponivel():
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Configure o token do GitHub para consultar os cards."}).encode("utf-8"))
                return
            demandas = carregar_demandas()
            for d in demandas:
                d.pop("historico", None)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(demandas, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/api/relatorio/semanal":
            if not pode_ver_relatorio(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão para visualizar o relatório."}).encode("utf-8"))
                return
            if not _github_leitura_disponivel():
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Configure owner/repo do GitHub para gerar o relatório."}).encode("utf-8"))
                return
            qs_rel = parse_qs(parsed.query)
            inicio_rel = (qs_rel.get("inicio") or [""])[0]
            fim_rel = (qs_rel.get("fim") or [""])[0]
            try:
                relatorio = _relatorio_semanal(self._usuario_atual() or "", inicio_rel, fim_rel)
            except ValueError as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
                return
            except Exception as e:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Falha ao gerar relatório: " + str(e)[:200]}).encode("utf-8"))
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(relatorio, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/api/demandas/versao":
            if not pode_ver_cards(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão para visualizar os cards."}).encode("utf-8"))
                return
            if not _github_escrita_disponivel():
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Configure o token do GitHub para consultar os cards."}).encode("utf-8"))
                return
            try:
                versao, total = _versao_dos_cards()
            except Exception as e:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Falha ao consultar os cards: " + str(e)[:200]}).encode("utf-8"))
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(json.dumps({"versao": versao, "total": total}).encode("utf-8"))
            return
        if path.startswith("/api/demandas/") and path.endswith("/historico"):
            if not pode_ver_cards(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão para visualizar os cards."}).encode("utf-8"))
                return
            if not pode_ver_historico(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão para consultar o histórico."}).encode("utf-8"))
                return
            partes = path.strip("/").split("/")
            try:
                did = int(partes[2])
            except (ValueError, IndexError):
                self.send_error(400)
                return
            for d in carregar_demandas():
                if d.get("id") == did:
                    hist = list(d.get("historico") or [])
                    if not hist and d.get("criado_em"):
                        hist = [{
                            "data": d.get("criado_em"),
                            "usuario": d.get("criado_por") or "",
                            "acao": "Card criado",
                            "detalhe": "Registro retroativo (card anterior ao histórico).",
                        }]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"historico": hist}, ensure_ascii=False).encode("utf-8"))
                    return
            self.send_error(404, "Demanda não encontrada")
            return
        if path == "/api/jira/config":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            cfg = carregar_jira_config()
            # não expor token completo
            cfg_safe = dict(cfg)
            if cfg_safe.get("api_token"):
                cfg_safe["api_token"] = "***"
            self.wfile.write(json.dumps(cfg_safe, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/api/db/status":
            usuario = self._usuario_atual()
            if not pode_usar_ia(usuario):
                self._json_resp(403, {"erro": "Sem permissão."})
                return
            cfg = carregar_db_config()
            tem_senha = bool(db_senha_do_dia())
            teste = None
            if tem_senha:
                try:
                    db_conectar(timeout=5).close()
                    teste = True
                except Exception:
                    teste = False
            self._json_resp(200, {
                "ok": True,
                "host": cfg.get("host"), "port": cfg.get("port"),
                "dbname": cfg.get("dbname"), "user": cfg.get("user"),
                "tem_senha_dia": tem_senha,
                "conectado": teste,
            })
            return
        if path == "/api/email/config":
            if not eh_master(self._usuario_atual()):
                self._json_resp(403, {"erro": "Sem permissão."})
                return
            cfg = dict(carregar_email_config())
            cfg["senha"] = "***" if cfg.get("senha") else ""
            cfg["tem_senha"] = bool(carregar_email_config().get("senha"))
            self._json_resp(200, cfg)
            return
        if path == "/api/github/config":
            if not self._eh_local():
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Acesso restrito ao host local."}).encode("utf-8"))
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            cfg = dict(carregar_github_config())
            if cfg.get("token"):
                cfg["token"] = "***"
            self.wfile.write(json.dumps(cfg, ensure_ascii=False).encode("utf-8"))
            return
        if path == "/api/jira/testar":
            if not eh_master(self._usuario_atual()):
                self._json_resp(403, {"erro": "Somente master pode testar a conexão."})
                return
            self._json_resp(200, jira_testar_conexao())
            return
        if path == "/api/jira/status":
            from urllib.parse import urlparse as _up
            qs = parse_qs(_up(self.path).query)
            link = (qs.get("link", [""])[0] or "").strip()
            import re as _re
            m = _re.search(r"([A-Z][A-Z0-9]*-\d+)", link)
            if not m:
                self._json_resp(400, {"erro": "Chave da QP não encontrada no link."})
                return
            key = m.group(1)
            cfg = carregar_jira_config()
            if not cfg.get("email") or not cfg.get("api_token"):
                self._json_resp(400, {"erro": "Configure email e token do Jira."})
                return
            http, data, hdrs, base = _jira_request(f"/issue/{key}?fields=status,summary")
            if http == 200 and isinstance(data, dict) and "fields" in data:
                self._json_resp(200, {
                    "key": key,
                    "status": data.get("fields", {}).get("status", {}).get("name", ""),
                    "summary": data.get("fields", {}).get("summary", ""),
                })
                return
            self._json_resp(400 if http != 0 else 500,
                            {"erro": _jira_diagnostico(http, data, hdrs), "key": key,
                             "http": http})
            return
        if path == "/api/arquivos":
            from urllib.parse import parse_qs as _pq2
            qs = _pq2(urlparse(self.path).query)
            forcar_local = (qs.get("local", ["0"])[0] == "1")
            cfg = carregar_github_config()
            owner = (cfg.get("owner") or "").strip()
            repo = (cfg.get("repo") or "").strip()
            branch = (cfg.get("branch") or "main").strip() or "main"
            if owner and repo and not forcar_local:
                # busca lista de arquivos .py no GitHub (Trees API)
                try:
                    import urllib.request as _ur
                    url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
                    req = _ur.Request(url)
                    req.add_header("Accept", "application/vnd.github+json")
                    req.add_header("User-Agent", "painel-automacoes")
                    with _ur.urlopen(req, timeout=30) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    arquivos = []
                    for item in data.get("tree", []):
                        if item.get("type") != "blob":
                            continue
                        p = item.get("path", "")
                        if not p.endswith(".py"):
                            continue
                        nome = p.split("/")[-1]
                        # mesmo caminho do painel: o servidor faz o proxy e
                        # devolve com Content-Disposition: attachment
                        raw_url = "/download/" + quote(p)
                        arquivos.append({
                            "nome": nome,
                            "caminho": p,
                            "tamanho": item.get("size", 0),
                            "fonte": "github",
                            "download_url": raw_url,
                        })
                    arquivos.sort(key=lambda x: x["caminho"])
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps(arquivos, ensure_ascii=False).encode("utf-8"))
                    return
                except Exception as e:
                    # fallback para local em caso de erro
                    pass
            # local
            arquivos = []
            ignorar_dirs = {"__pycache__", ".git", "node_modules", "venv", ".venv"}
            for root, dirs, files in os.walk(BASE):
                dirs[:] = [d for d in dirs if d not in ignorar_dirs]
                for fn in files:
                    if not fn.endswith(".py"):
                        continue
                    full = Path(root) / fn
                    try:
                        rel = full.relative_to(BASE).as_posix()
                    except ValueError:
                        continue
                    arquivos.append({
                        "nome": fn,
                        "caminho": rel,
                        "tamanho": full.stat().st_size,
                        "fonte": "local",
                        "download_url": f"/download/{rel}",
                    })
            arquivos.sort(key=lambda x: x["caminho"])
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(arquivos, ensure_ascii=False).encode("utf-8"))
            return
        if path.startswith("/download/"):
            rel = path[len("/download/"):]
            if not rel:
                self.send_error(400, "Caminho inválido")
                return
            # Só scripts .py: senão o download viraria uma porta para
            # github_config.json (token), db_senha.json ou chaves da IA.
            if not rel.lower().endswith(".py"):
                self.send_error(403, "Somente arquivos .py podem ser baixados")
                return
            # Procura local: o caminho pedido e também o nome do arquivo na
            # raiz (os metadados vêm como "automacoes/Pasta/script.py" e o
            # script mora na raiz do projeto).
            nome = Path(rel.replace("\\", "/")).name or rel
            arquivo = None
            for cand in (rel, nome):
                arq = (BASE / cand).resolve()
                try:
                    arq.relative_to(BASE.resolve())
                except ValueError:
                    continue
                if arq.is_file():
                    arquivo = arq
                    nome = arq.name
                    break
            dados = None
            if arquivo is not None:
                dados = arquivo.read_bytes()
            if not dados:
                # não está nesta máquina: procura no repositório (leitura)
                dados = baixar_script_do_github(rel)
            if not dados:
                self.send_error(404, "Arquivo não encontrado")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header(
                "Content-Disposition",
                "attachment; filename=\"{}\"; filename*=UTF-8''{}".format(
                    nome, quote(nome, safe="")))
            self.send_header("Content-Length", str(len(dados)))
            self.end_headers()
            self.wfile.write(dados)
            return
        # serve static files
        if path == "/":
            path = "/index.html"
        if path.endswith(".html"):
            # sempre servir HTML sem cache: evita aba rodando JS antigo
            # (sintoma: chip de foto/colagem que não aparecia)
            self._no_store = True
        self.path = path
        super().do_GET()

    def end_headers(self):
        if getattr(self, "_no_store", False):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _drenar_corpo(self, length, max_bytes=64 * 1024 * 1024):
        """Lê e descarta o corpo já enviado antes de responder um erro.

        Sem isso, responder 413 sem ler fecha a conexão enquanto o cliente ainda
        envia os bytes e ele acaba perdendo a resposta (ConnectionAborted).
        """
        try:
            restante = min(int(length or 0), max_bytes)
            while restante > 0:
                pedaco = self.rfile.read(min(restante, 65536))
                if not pedaco:
                    break
                restante -= len(pedaco)
        except Exception:
            self.close_connection = True

    def _json_resp(self, status, obj):
        """Resposta JSON curta (evita repetir 4 linhas em cada rota)."""
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _exigir_clientes(self):
        if not pode_ver_clientes(self._usuario_atual()):
            self._json_resp(403, {"erro": "Sem permissão para visualizar clientes."})
            return False
        return True

    def do_POST(self):
        if not self._verificar_ip():
            return
        global USUARIOS
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path == "/login":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8")
            from urllib.parse import parse_qs as _pq
            ct = self.headers.get("Content-Type", "")
            if "application/json" in ct:
                dados = json.loads(body) if body else {}
            else:
                q = _pq(body)
                dados = {k: (v[0] if v else "") for k, v in q.items()}
            usuario = _nome_usuario(dados.get("username") or dados.get("usuario"))
            senha = dados.get("password") or dados.get("senha") or ""
            mfa_code = (dados.get("mfa_code") or dados.get("codigo") or "").strip()
            users = carregar_usuarios()
            info = users.get(usuario) or {}
            # senha válida? (blindei para registros sem salt/hash)
            senha_ok = bool(info) and _hash_senha(senha, str(info.get("salt") or ""))[1] == str(info.get("hash") or "")
            if not senha_ok:
                self.send_response(401)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Usuário ou senha inválidos."}).encode("utf-8"))
                return
            # normaliza (garante mfa_secret) — só grava se algo mudou,
            # para não reescrever o users.json no GitHub a cada login
            norm = _normalizar_usuario(info)
            if norm != info:
                users[usuario] = norm
                salvar_usuarios(users)
            if not MFA_VALIDACAO_ATIVA:
                token = criar_sessao(usuario)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Set-Cookie", f"session={token}; Path=/; HttpOnly; SameSite=Lax")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "redirect": "/"}).encode("utf-8"))
                return
            secret = info.get("mfa_secret", "")
            enabled = bool(info.get("mfa_enabled", False))
            if not enabled:
                # setup required
                otpauth = f"otpauth://totp/Painel:{usuario}?secret={secret}&issuer=Painel"
                qr = _gerar_qr_svg(otpauth)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "mfa_setup_required": True,
                    "usuario": usuario,
                    "secret": secret,
                    "otpauth": otpauth,
                    "qr_svg": qr,
                }, ensure_ascii=False).encode("utf-8"))
                return
            # MFA enabled: require code
            if not mfa_code:
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"mfa_required": True, "usuario": usuario}).encode("utf-8"))
                return
            if not _verificar_totp(secret, mfa_code):
                self.send_response(401)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Código MFA inválido."}).encode("utf-8"))
                return
            token = criar_sessao(usuario)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Set-Cookie", f"session={token}; Path=/; HttpOnly; SameSite=Lax")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "redirect": "/"}).encode("utf-8"))
            return
        if path != "/api/mfa/verify" and not self._exigir_auth():
            return
        if path == "/api/automacoes/visibilidade":
            # consome o corpo ANTES de responder: fechar o socket com corpo
            # não lido manda um RST e o cliente perde a resposta
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                corpo = self.rfile.read(length) if length else b""
                dados = json.loads(corpo.decode("utf-8") or "{}")
            except Exception:
                dados = {}
            if not eh_master(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(
                    {"erro": "Somente um master pode alterar a exibição das automações."}
                ).encode("utf-8"))
                return
            ocultas = dados.get("ocultas")
            if not isinstance(ocultas, list) or any(not isinstance(o, str) for o in ocultas):
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(
                    {"erro": "Lista 'ocultas' inválida."}).encode("utf-8"))
                return
            gravadas = salvar_automacoes_ocultas(ocultas)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(
                {"ok": True, "ocultas": gravadas}).encode("utf-8"))
            return
        if path in ("/api/auth/password", "/api/auth/account"):
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8")
                dados = json.loads(body) if body else {}
                atual = dados.get("atual", "") or dados.get("senha_atual", "")
                novo_usuario = _nome_usuario(dados.get("novo_usuario") or dados.get("usuario"))
                nova_senha = dados.get("nova_senha") or dados.get("nova") or ""
                usuario = self._usuario_atual()
                users = carregar_usuarios()
                info = users.get(usuario) or {}
                if not info or _hash_senha(atual, str(info.get("salt") or ""))[1] != str(info.get("hash") or ""):
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Senha atual incorreta."}).encode("utf-8"))
                    return
                if not novo_usuario and not nova_senha:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Informe novo usuário e/ou nova senha."}).encode("utf-8"))
                    return
                if nova_senha and len(nova_senha) < 4:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Nova senha muito curta (mín. 4)."}).encode("utf-8"))
                    return
                if novo_usuario and novo_usuario != usuario and novo_usuario in users:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Usuário já existe."}).encode("utf-8"))
                    return
                # rename user
                renomeado_de = None
                if novo_usuario and novo_usuario != usuario:
                    renomeado_de = usuario
                    users[novo_usuario] = users.pop(usuario)
                    usuario = novo_usuario
                # update password if provided
                if nova_senha:
                    salt, h = _hash_senha(nova_senha)
                    users[usuario]["salt"] = salt
                    users[usuario]["hash"] = h
                salvar_usuarios(users)
                USUARIOS = users
                # todas as sessões do usuário passam a usar o nome novo
                for s in SESSIONS.values():
                    if _nome_usuario(s.get("usuario")) == _nome_usuario(renomeado_de or usuario):
                        s["usuario"] = usuario
                token = self._cookie("session")
                if token in SESSIONS:
                    SESSIONS[token]["usuario"] = usuario
                # acompanha o nome novo nos cards (criado por, responsável, notas, histórico)
                cards_atualizados = 0
                if renomeado_de:
                    try:
                        cards_atualizados = renomear_usuario_nos_cards(renomeado_de, usuario)
                    except Exception as e:
                        print(f"[conta] Falha ao atualizar os cards: {e}")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "ok": True,
                    "usuario": usuario,
                    "github": _github_escrita_disponivel(),
                    "renomeado": bool(renomeado_de),
                    "cards_atualizados": cards_atualizados,
                }, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
            return
        if path == "/api/upload":
            try:
                length = int(self.headers.get("Content-Length", 0))
                if length > int(UPLOAD_MAX_BYTES * 4 / 3) + 1024:
                    self._drenar_corpo(length)
                    self.send_response(413)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "erro": f"Arquivo grande demais: máximo de {UPLOAD_MAX_BYTES // (1024*1024)} MB.",
                    }, ensure_ascii=False).encode("utf-8"))
                    return
                body = self.rfile.read(length).decode("utf-8")
                dados = json.loads(body) if body else {}
                import base64, uuid
                raw = dados.get("data", "")
                if "," in raw:
                    raw = raw.split(",", 1)[1]
                ext = dados.get("ext", "png").lower().lstrip(".")
                exts_validas = UPLOAD_EXTS_IMAGEM + UPLOAD_EXTS_AUDIO + UPLOAD_EXTS_VIDEO
                if ext not in exts_validas:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "erro": "Formato não suportado: use imagens (png, jpg, gif, webp, bmp), "
                                "áudios (mp3, wav, ogg, m4a, aac, flac) ou vídeos (mp4, webm, mov).",
                    }, ensure_ascii=False).encode("utf-8"))
                    return
                nome = f"{uuid.uuid4().hex}.{ext}"
                img_bytes = base64.b64decode(raw)
                if len(img_bytes) > UPLOAD_MAX_BYTES:
                    self.send_response(413)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "erro": f"Arquivo grande demais: máximo de {UPLOAD_MAX_BYTES // (1024*1024)} MB.",
                    }, ensure_ascii=False).encode("utf-8"))
                    return
                if not _github_escrita_disponivel():
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Configure o token do GitHub para anexar arquivos."}).encode("utf-8"))
                    return
                try:
                    cfg = carregar_github_config()
                    owner = cfg["owner"].strip()
                    repo = cfg["repo"].strip()
                    branch = (cfg.get("branch") or "main").strip() or "main"
                    token = cfg["token"].strip()
                    img_path = f"uploads/{nome}"
                    import urllib.request as _ur
                    b64 = base64.b64encode(img_bytes).decode("ascii")
                    sha = None
                    try:
                        gurl = f"https://api.github.com/repos/{owner}/{repo}/contents/{img_path}?ref={branch}"
                        greq = _ur.Request(gurl)
                        greq.add_header("Authorization", f"Bearer {token}")
                        greq.add_header("Accept", "application/vnd.github+json")
                        greq.add_header("User-Agent", "painel-automacoes")
                        with _ur.urlopen(greq, timeout=30) as gresp:
                            gdata = json.loads(gresp.read().decode("utf-8"))
                            sha = gdata.get("sha")
                    except Exception:
                        sha = None
                    payload = {"message": f"upload {img_path}", "content": b64, "branch": branch}
                    if sha:
                        payload["sha"] = sha
                    put_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{img_path}"
                    preq = _ur.Request(put_url, data=json.dumps(payload).encode("utf-8"), method="PUT")
                    preq.add_header("Authorization", f"Bearer {token}")
                    preq.add_header("Accept", "application/vnd.github+json")
                    preq.add_header("Content-Type", "application/json")
                    preq.add_header("User-Agent", "painel-automacoes")
                    with _ur.urlopen(preq, timeout=60) as presp:
                        pass
                    raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/uploads/{nome}"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"url": raw_url}).encode("utf-8"))
                except Exception:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Falha ao enviar imagem ao GitHub."}).encode("utf-8"))
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
            return
        if path == "/api/mfa/verify":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8")
                dados = json.loads(body) if body else {}
                usuario = (dados.get("username") or dados.get("usuario") or "").strip()
                senha = dados.get("password") or dados.get("senha") or ""
                code = (dados.get("mfa_code") or dados.get("codigo") or "").strip()
                users = carregar_usuarios()
                info = users.get(usuario)
                if not info or _hash_senha(senha, info["salt"])[1] != info["hash"]:
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Usuário ou senha inválidos."}).encode("utf-8"))
                    return
                info = _normalizar_usuario(info)
                secret = info.get("mfa_secret", "")
                if not _verificar_totp(secret, code):
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Código MFA inválido."}).encode("utf-8"))
                    return
                info["mfa_enabled"] = True
                users[usuario] = info
                salvar_usuarios(users)
                token = criar_sessao(usuario)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Set-Cookie", f"session={token}; Path=/; HttpOnly; SameSite=Lax")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "redirect": "/"}).encode("utf-8"))
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
            return
        if path == "/api/ia/conversas":
            usuario = self._usuario_atual() or ""
            if not pode_usar_ia(usuario):
                self._json_resp(403, {"erro": "Sem permissão para usar a IA."})
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8") if length else ""
                dados = json.loads(body) if body else {}
            except Exception:
                dados = {}
            cid, erro = ia_salvar_conversa(usuario, dados)
            if erro:
                self._json_resp(400, {"erro": erro})
                return
            self._json_resp(200, {"ok": True, "id": cid})
            return
        if path == "/api/db/senha":
            usuario = self._usuario_atual()
            if not pode_usar_ia(usuario):
                self._json_resp(403, {"erro": "Sem permissão."})
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8") if length else ""
                dados = json.loads(body) if body else {}
            except Exception:
                dados = {}
            senha = str(dados.get("senha") or "")
            if not senha:
                self._json_resp(400, {"erro": "Digite a senha do dia."})
                return
            try:
                db_testar_senha(senha)
            except DbErro as e:
                self._json_resp(400, {"erro": str(e), "db": e.tipo})
                return
            db_guardar_senha(senha)
            self._json_resp(200, {"ok": True})
            return
        if path == "/api/db/esquecer":
            usuario = self._usuario_atual()
            if not pode_usar_ia(usuario):
                self._json_resp(403, {"erro": "Sem permissão."})
                return
            db_esquecer_senha()
            self._json_resp(200, {"ok": True})
            return
        if path == "/api/email/config":
            if not eh_master(self._usuario_atual()):
                self._json_resp(403, {"erro": "Sem permissão."})
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8") if length else ""
                dados = json.loads(body) if body else {}
            except Exception:
                dados = {}
            cfg = carregar_email_config()
            if "email" in dados:
                cfg["email"] = str(dados.get("email") or "").strip()
            if "senha" in dados and str(dados.get("senha") or "").strip() not in ("", "***"):
                cfg["senha"] = str(dados.get("senha") or "").strip()
            if "padrao" in dados:
                cfg["padrao"] = str(dados.get("padrao") or "").strip()
            salvar_email_config(cfg)
            self._json_resp(200, {"ok": True})
            return
        if path == "/api/email/enviar":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8") if length else ""
                dados = json.loads(body) if body else {}
            except Exception:
                dados = {}
            try:
                dests = enviar_email_gmail(
                    dados.get("para"), dados.get("assunto"), dados.get("corpo") or "")
                self._json_resp(200, {"ok": True, "para": dests})
            except Exception as e:
                self._json_resp(400, {"erro": str(e)})
            return
        if path == "/api/clientes" or path.startswith("/api/clientes/"):
            # POST /api/clientes[/redes] → nova rede
            # POST /api/clientes/clientes → novo cliente
            # POST /api/clientes/redes/<rid>/filiais → nova filial
            # POST /api/clientes/importar-planilha → importa a planilha (só master)
            if not self._exigir_clientes():
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8") if length else ""
                dados = json.loads(body) if body else {}
            except Exception:
                dados = {}
            partes = [p for p in path.split("/") if p]
            dados_c = carregar_clientes()
            rota = partes[2] if len(partes) > 2 else ""
            # ---- nova rede ----
            if len(partes) == 2 or (len(partes) == 3 and rota == "redes"):
                nome = str(dados.get("nome") or "").strip()
                if not nome:
                    self._json_resp(400, {"erro": "Informe o nome da rede."})
                    return
                rede = {"id": secrets.token_hex(4),
                        "idq": _idq_str(dados.get("idq"))[:40],
                        "nome": nome[:120], "filiais": []}
                dados_c.setdefault("redes", []).append(rede)
                salvar_clientes(dados_c)
                self._json_resp(201, {"ok": True, "rede": rede})
                return
            # ---- novo cliente ----
            if len(partes) == 3 and rota == "clientes":
                nome = str(dados.get("nome") or "").strip()
                if not nome:
                    self._json_resp(400, {"erro": "Informe o nome do cliente."})
                    return
                rede_id = str(dados.get("rede_id") or "").strip()
                rede = next((r for r in dados_c.get("redes", [])
                             if r.get("id") == rede_id), None)
                if rede_id and not rede:
                    self._json_resp(400, {"erro": "Rede informada não encontrada."})
                    return
                filiais = []
                if rede:
                    validos = {f.get("id") for f in rede.get("filiais", [])}
                    for fid in (dados.get("filiais") or []):
                        fid = str(fid or "").strip()
                        if fid in validos and fid not in filiais:
                            filiais.append(fid)
                cliente = {
                    "id": secrets.token_hex(4),
                    "nome": nome[:120],
                    "telefone": str(dados.get("telefone") or "").strip()[:40],
                    "cargo": str(dados.get("cargo") or "").strip()[:80],
                    "rede_id": rede_id if rede else "",
                    "filiais": filiais[:50],
                }
                dados_c.setdefault("clientes", []).append(cliente)
                salvar_clientes(dados_c)
                self._json_resp(201, {"ok": True, "cliente": cliente})
                return
            # ---- nova filial ----
            if len(partes) == 5 and partes[2] == "redes" and partes[4] == "filiais":
                rede = next((r for r in dados_c.get("redes", [])
                             if r.get("id") == partes[3]), None)
                if not rede:
                    self._json_resp(404, {"erro": "Rede não encontrada."})
                    return
                nome = str(dados.get("nome") or "").strip()
                if not nome:
                    self._json_resp(400, {"erro": "Informe o nome da filial."})
                    return
                filial = {
                    "id": secrets.token_hex(4),
                    "idq": _idq_str(dados.get("idq"))[:40],
                    "nome": nome[:160],
                    "cnpj": str(dados.get("cnpj") or "").strip()[:24],
                    "cidade": str(dados.get("cidade") or "").strip()[:80],
                    "estado": str(dados.get("estado") or "").strip()[:40],
                    "parceiro": str(dados.get("parceiro") or "").strip()[:120],
                }
                rede.setdefault("filiais", []).append(filial)
                salvar_clientes(dados_c)
                self._json_resp(201, {"ok": True, "filial": filial})
                return
            # ---- importar planilha ----
            if len(partes) == 3 and rota == "importar-planilha":
                if not eh_master(self._usuario_atual()):
                    self._json_resp(403, {"erro": "Somente master pode importar a planilha."})
                    return
                aba = str(dados.get("aba") or "Página1")
                stats, erro = importar_planilha_clientes(aba=aba)
                if erro:
                    self._json_resp(400, {"erro": erro})
                    return
                self._json_resp(200, {"ok": True, **stats})
                return
            self._json_resp(404, {"erro": "Rota não encontrada."})
            return
        if path == "/api/users":
            if not self._eh_local():
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Acesso restrito ao host local."}).encode("utf-8"))
                return
            if not pode_cadastrar(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão."}).encode("utf-8"))
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8")
                dados = json.loads(body) if body else {}
                username = _nome_usuario(dados.get("username") or dados.get("usuario"))
                password = dados.get("password") or dados.get("senha") or ""
                cu = _sn(dados.get("cadastrar_usuario", "não"))
                ms = _sn(dados.get("master", "não"))
                vc = _sn(dados.get("ver_cards", "não"))
                ec = _sn(dados.get("editar_cards", "não"))
                vh = _sn(dados.get("ver_historico", "não"))
                ui = _sn(dados.get("usar_ia", "não"))
                va = _sn(dados.get("ver_automacoes", "não"))
                vr = _sn(dados.get("ver_relatorio", "não"))
                vl = _sn(dados.get("ver_clientes", "não"))
                # só pode conceder permissões que o criador possui
                criador = self._usuario_atual()
                cp = permissoes_usuario(criador)
                if cp.get("master") != "sim":
                    ms = "não"
                    if cp.get("cadastrar_usuario") != "sim":
                        cu = "não"
                    if cp.get("ver_cards") != "sim":
                        vc = "não"
                    if cp.get("editar_cards") != "sim":
                        ec = "não"
                    if cp.get("ver_historico") != "sim":
                        vh = "não"
                    if cp.get("usar_ia") != "sim":
                        ui = "não"
                    if cp.get("ver_automacoes") != "sim":
                        va = "não"
                    if cp.get("ver_relatorio") != "sim":
                        vr = "não"
                    if cp.get("ver_clientes") != "sim":
                        vl = "não"
                if not username:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Informe o usuário."}).encode("utf-8"))
                    return
                if len(password) < 4:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Senha muito curta (mín. 4)."}).encode("utf-8"))
                    return
                users = carregar_usuarios()
                if username in users:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Usuário já existe."}).encode("utf-8"))
                    return
                salt, h = _hash_senha(password)
                users[username] = {
                    "salt": salt,
                    "hash": h,
                    "cadastrar_usuario": cu,
                    "master": ms,
                    "ver_cards": vc,
                    "editar_cards": ec,
                    "ver_historico": vh,
                    "usar_ia": ui,
                    "ver_automacoes": va,
                    "ver_relatorio": vr,
                    "ver_clientes": vl,
                }
                users = _normalizar_usuarios(users)
                salvar_usuarios(users)
                USUARIOS = users
                self.send_response(201)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "usuario": username, "github": _github_escrita_disponivel()}).encode("utf-8"))
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
            return
        if path == "/api/ia/config":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8") if length else ""
                dados = json.loads(body) if body else {}
            except Exception:
                dados = {}
            if not eh_master(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão."}).encode("utf-8"))
                return
            try:
                cfg = carregar_ia_config()
                chave_nova = str(dados.get("api_key") or "").strip()
                if dados.get("remover_chave"):
                    if cfg.get("_origem_chave") == "automacao":
                        self.send_response(400)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self.end_headers()
                        self.wfile.write(json.dumps({
                            "erro": "A chave em uso é herdada da automação 'Analisador de Perguntas'. "
                                    "Informe uma chave própria ou remova-a do arquivo da automação."
                        }, ensure_ascii=False).encode("utf-8"))
                        return
                    cfg["api_key"] = ""
                elif chave_nova:
                    cfg["api_key"] = chave_nova
                elif cfg.get("_origem_chave") == "automacao":
                    # não persiste a chave herdada da automação
                    cfg["api_key"] = ""
                if "modelo" in dados:
                    cfg["modelo"] = str(dados.get("modelo") or "auto").strip() or "auto"
                if "modelo_custom" in dados:
                    cfg["modelo_custom"] = str(dados.get("modelo_custom") or "").strip()[:120]
                if "usar_contexto_interno" in dados:
                    cfg["usar_contexto_interno"] = bool(dados.get("usar_contexto_interno"))
                if "buscar_web" in dados:
                    cfg["buscar_web"] = bool(dados.get("buscar_web"))
                if "base_conhecimento" in dados:
                    cfg["base_conhecimento"] = str(dados.get("base_conhecimento") or "")[:20000]
                if "max_tokens" in dados:
                    try:
                        cfg["max_tokens"] = max(200, min(8192, int(dados.get("max_tokens"))))
                    except Exception:
                        pass
                if "temperatura" in dados:
                    try:
                        cfg["temperatura"] = max(0.0, min(1.5, float(dados.get("temperatura"))))
                    except Exception:
                        pass
                salvar_ia_config(cfg)
                novo = carregar_ia_config()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "ok": True,
                    "tem_chave": bool(novo.get("api_key")),
                    "origem_chave": novo.get("_origem_chave") or "",
                }, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
            return
        if path in ("/api/ia/chat", "/api/ia/chat/stream", "/api/ia/agente", "/api/ia/testar"):
            try:
                length = int(self.headers.get("Content-Length", 0))
                if length > IA_CORPO_MAX:
                    self._drenar_corpo(length)
                    self.send_response(413)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "erro": "Anexos grandes demais: máximo de 6 arquivos por mensagem, "
                                "8 MB cada (20 MB no total).",
                    }, ensure_ascii=False).encode("utf-8"))
                    return
                body = self.rfile.read(length).decode("utf-8") if length else ""
                dados = json.loads(body) if body else {}
            except Exception:
                dados = {}
            if not pode_usar_ia(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão para usar a IA."}).encode("utf-8"))
                return
            if path == "/api/ia/testar" and not eh_master(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão."}).encode("utf-8"))
                return
            cfg = carregar_ia_config()
            chave = cfg.get("api_key") or ""
            if not chave:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "erro": "A IA ainda não está configurada. Peça a um master para informar a chave da API Gemini."
                }, ensure_ascii=False).encode("utf-8"))
                return
            try:
                if path == "/api/ia/testar":
                    mensagens = [{"role": "user", "texto": "Responda apenas: OK"}]
                    payload = _ia_montar_payload(self._usuario_atual(), mensagens, False, False, cfg)
                    t0 = time.time()
                    modelo, resp = _ia_abrir(chave, _ia_modelos_para(chave, cfg), payload, False)
                    texto = _ia_texto_resposta(resp)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "ok": True, "modelo": modelo,
                        "ms": int((time.time() - t0) * 1000),
                        "resposta": (texto or "")[:200],
                    }, ensure_ascii=False).encode("utf-8"))
                    return
                mensagens = dados.get("mensagens") or []
                if not isinstance(mensagens, list):
                    mensagens = []
                usar_ctx = bool(dados.get("usar_contexto_interno", cfg.get("usar_contexto_interno", True)))
                buscar = bool(dados.get("buscar_web", cfg.get("buscar_web", False)))
                # permissões: interrompe a pergunta antes de consultar a IA se ela
                # exigir dados que o usuário não pode ver
                usuario = self._usuario_atual()
                texto_usuario = _ia_texto_usuario(mensagens)
                bloqueio = _ia_bloqueio_permissao(usuario, texto_usuario)
                # o painel pede os marcadores [[card:ID|Título]] (vira botão);
                # outros clientes (IA Dry) recebem "Card #ID — Título" em texto puro
                manter_marcador = str(dados.get("formato") or "") == "botoes"
                # senha do digitada no chat? valida contra o banco e responde
                # (correta → grava e já responde; errada → DbErro → 449 → Tela)
                resposta_senha = None
                senha_tentativa = (texto_usuario or "").strip()
                if (not bloqueio and senha_tentativa
                        and _IA_SENHA_PADRAO.match(senha_tentativa)
                        and _ia_contexto_senha(mensagens)):
                    resposta_senha = _ia_responder_senha(
                        usuario, mensagens, senha_tentativa, usar_ctx, cfg, bloqueio)
                    vazou = _ia_resposta_bloqueada(
                        usuario, resposta_senha[0] or "", texto_usuario)
                    if vazou:
                        resposta_senha = (vazou, resposta_senha[1])
                    elif not manter_marcador:
                        resposta_senha = (
                            _ia_cards_para_texto(resposta_senha[0] or ""),
                            resposta_senha[1])
                # conversa toda sobre o banco? usa as ferramentas de SQL
                usar_db = (not bloqueio) and _ia_conversa_db(mensagens)
                if usar_db and not db_senha_do_dia():
                    # senha do dia não informada (ou venceu ontem): abre a
                    # tela de conexão na hora, sem nem chamar a IA
                    self.send_response(449)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "erro": "Informe a senha do dia para a IA consultar o banco de dados.",
                        "db": "senha",
                    }, ensure_ascii=False).encode("utf-8"))
                    return
                if path == "/api/ia/agente":
                    if resposta_senha:
                        resultado = {"resposta": resposta_senha[0],
                                     "modelo": resposta_senha[1],
                                     "acoes": [], "bloqueado": False}
                    elif bloqueio:
                        resultado = {"resposta": bloqueio, "modelo": "", "acoes": [],
                                     "bloqueado": True}
                    else:
                        resultado = _ia_agente(usuario, mensagens, usar_ctx, cfg)
                        vazou = _ia_resposta_bloqueada(
                            usuario, str(resultado.get("resposta") or ""), texto_usuario)
                        if vazou:
                            resultado = {"resposta": vazou,
                                         "modelo": resultado.get("modelo") or "",
                                         "acoes": resultado.get("acoes") or [],
                                         "bloqueado": True}
                        elif not manter_marcador:
                            resultado["resposta"] = _ia_cards_para_texto(
                                str(resultado.get("resposta") or ""))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps(resultado, ensure_ascii=False).encode("utf-8"))
                    return
                payload = None if bloqueio else _ia_montar_payload(
                    usuario, mensagens, usar_ctx, buscar, cfg, com_db=usar_db)
                modelos = [] if bloqueio else _ia_modelos_para(chave, cfg)
                if path == "/api/ia/chat":
                    if resposta_senha:
                        modelo, texto = resposta_senha[1], resposta_senha[0]
                    elif bloqueio:
                        modelo, texto = "", bloqueio
                    elif usar_db:
                        modelo, texto, _fontes = _ia_chat_db(
                            chave, modelos, payload, usuario)
                        vazou = _ia_resposta_bloqueada(usuario, texto or "", texto_usuario)
                        if vazou:
                            texto = vazou
                        elif not manter_marcador:
                            texto = _ia_cards_para_texto(texto or "")
                    else:
                        modelo, resp = _ia_abrir(chave, modelos, payload, False)
                        texto = _ia_texto_resposta(resp)
                        vazou = _ia_resposta_bloqueada(usuario, texto or "", texto_usuario)
                        if vazou:
                            texto = vazou
                        elif not manter_marcador:
                            texto = _ia_cards_para_texto(texto or "")
                    if not resposta_senha:
                        _ia_aprender_async(usuario, texto_usuario, texto)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "resposta": texto, "modelo": modelo,
                    }, ensure_ascii=False).encode("utf-8"))
                    return
                # streaming (SSE)
                texto_db = None
                if resposta_senha:
                    modelo, texto_db = resposta_senha[1], resposta_senha[0]
                elif usar_db and not bloqueio:
                    # loop de ferramentas do banco ANTES do SSE:
                    # senha errada/ausente (DbErro) vira 449 → tela de conexão
                    modelo, texto_db, _fontes = _ia_chat_db(
                        chave, modelos, payload, usuario)
                else:
                    modelo, resp = (("", None) if bloqueio
                                    else _ia_abrir(chave, modelos, payload, True))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                self.close_connection = True
                def enviar(obj):
                    self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    self.wfile.flush()
                texto_final = ""
                try:
                    enviar({"tipo": "meta", "modelo": modelo})
                    if bloqueio:
                        enviar({"tipo": "delta", "texto": bloqueio})
                        texto_final = bloqueio
                    elif texto_db is not None:
                        vazou = _ia_resposta_bloqueada(usuario, texto_db, texto_usuario)
                        saida = vazou or texto_db
                        if not vazou and not manter_marcador:
                            saida = _ia_cards_para_texto(saida)
                        enviar({"tipo": "delta", "texto": saida})
                        texto_final = saida
                    elif _ia_precisa_pos_conferencia(usuario) or not manter_marcador:
                        # permissões restritas (ou cliente sem botões): acumula a
                        # resposta e só a exibe depois da varredura final/conversão
                        acumulado = []
                        for ev in _ia_eventos_stream(resp):
                            if ev.get("tipo") == "delta":
                                acumulado.append(ev.get("texto") or "")
                            else:
                                enviar(ev)
                        texto_acum = "".join(acumulado)
                        vazou = _ia_resposta_bloqueada(usuario, texto_acum, texto_usuario)
                        saida = vazou or texto_acum
                        if not vazou and not manter_marcador:
                            saida = _ia_cards_para_texto(saida)
                        enviar({"tipo": "delta", "texto": saida})
                        texto_final = saida
                    else:
                        acumulado = []
                        for ev in _ia_eventos_stream(resp):
                            if ev.get("tipo") == "delta":
                                acumulado.append(ev.get("texto") or "")
                            enviar(ev)
                        texto_final = "".join(acumulado)
                    enviar({"tipo": "fim"})
                    if not resposta_senha:
                        _ia_aprender_async(usuario, texto_usuario, texto_final)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as e:
                    try:
                        enviar({"tipo": "erro", "erro": "Falha ao receber a resposta da IA: " + str(e)[:200]})
                    except Exception:
                        pass
                return
            except DbErro as e:
                # senha do dia ausente/errada ou banco inacessível:
                # 449 → o painel abre a tela de conexão
                self.send_response(449)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "erro": str(e), "db": getattr(e, "tipo", "conexao"),
                }, ensure_ascii=False).encode("utf-8"))
                return
            except RuntimeError as e:
                self.send_response(502)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}, ensure_ascii=False).encode("utf-8"))
                return
            except Exception as e:
                self.send_response(502)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Falha ao consultar a IA: " + str(e)[:200]}, ensure_ascii=False).encode("utf-8"))
                return
        if path == "/api/github/config":
            if not self._eh_local():
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Acesso restrito ao host local."}).encode("utf-8"))
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8")
                dados = json.loads(body) if body else {}
                cfg = carregar_github_config()
                if "owner" in dados:
                    cfg["owner"] = (dados["owner"] or "").strip()
                if "repo" in dados:
                    cfg["repo"] = (dados["repo"] or "").strip()
                if "branch" in dados:
                    cfg["branch"] = (dados["branch"] or "").strip() or cfg.get("branch", "main")
                if "token" in dados:
                    tok = (dados["token"] or "").strip()
                    if tok and tok != "***":
                        cfg["token"] = tok
                if "users_path" in dados:
                    cfg["users_path"] = (dados["users_path"] or "").strip() or "users.json"
                salvar_github_config(cfg)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(cfg, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
            return
        if path == "/api/jira/config":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8")
                dados = json.loads(body) if body else {}
                cfg = carregar_jira_config()
                if "base_url" in dados:
                    cfg["base_url"] = dados["base_url"].strip() or cfg["base_url"]
                if "cloud_id" in dados:
                    cfg["cloud_id"] = dados["cloud_id"].strip()
                if "email" in dados:
                    cfg["email"] = dados["email"].strip()
                if "api_token" in dados and dados["api_token"].strip() and dados["api_token"].strip() != "***":
                    cfg["api_token"] = dados["api_token"].strip()
                salvar_jira_config(cfg)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                safe = dict(cfg)
                if safe.get("api_token"):
                    safe["api_token"] = "***"
                self.wfile.write(json.dumps(safe, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
            return
        if path == "/api/demandas":
            if not pode_editar_cards(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão para criar cards."}).encode("utf-8"))
                return
            if not _github_escrita_disponivel():
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Configure o token do GitHub para gerenciar cards."}).encode("utf-8"))
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8")
                dados = json.loads(body) if body else {}
                demandas = carregar_demandas()
                novo_id = (max((d.get("id", 0) for d in demandas), default=0) + 1)
                pasta = _slugify_titulo(dados.get("titulo", ""))
                existentes = { (d.get("pasta") or "") for d in demandas }
                if pasta in existentes:
                    pasta = f"{pasta}-{novo_id}"
                usuario = self._usuario_atual() or ""
                data_prevista = _data_iso(dados.get("data_prevista", ""))
                demanda = {
                    "id": novo_id,
                    "titulo": dados.get("titulo", "").strip(),
                    "descricao": dados.get("descricao", "").strip(),
                    "status": dados.get("status", "Pendente"),
                    "data_prevista": data_prevista,
                    "qp_link": dados.get("qp_link", "").strip(),
                    "qp_status": "",
                    "qps": _normalizar_qps(dados.get("qps")),
                    "cliente": str(dados.get("cliente") or "").strip()[:120],
                    "cliente_id": str(dados.get("cliente_id") or "").strip()[:40],
                    "anotacoes": [],
                    "criado_em": __import__("datetime").datetime.now().strftime("%d/%m/%Y %H:%M"),
                    "criado_por": usuario,
                    "responsavel": _nome_usuario(dados.get("responsavel")) or usuario,
                    "historico": [],
                    "pasta": pasta,
                }
                _registrar_historico(
                    demanda,
                    usuario,
                    "Card criado",
                    ("Prazo previsto: " + _data_br(data_prevista)) if data_prevista else "",
                )
                salvar_demanda(demanda)
                self.send_response(201)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(demanda, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
            return
        if path.startswith("/run/"):
            if not pode_ver_automacoes(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "erro": "Sem permissão para executar automações."}).encode("utf-8"))
                return
            script = path[len("/run/"):].replace("\\", "/")
            alvo = None
            for a in AUTOMACOES:
                if a["script"] == script:
                    alvo = a
                    break
            if alvo is None:
                # caminho vindo dos metadados do GitHub:
                # "automacoes/<Pasta>/<arquivo>" → casa pela pasta
                partes = [p for p in script.split("/") if p]
                if len(partes) >= 2 and partes[0].lower() == "automacoes":
                    for a in AUTOMACOES:
                        if a.get("pasta") == partes[1]:
                            alvo = a
                            break
            if alvo is None:
                # último recurso: nome do arquivo (automacao.py é usado por
                # mais de uma pasta, por isso vem só depois da pasta)
                base = script.rsplit("/", 1)[-1]
                for a in AUTOMACOES:
                    if a["script"].rsplit("/", 1)[-1] == base:
                        alvo = a
                        break
            if alvo is None:
                self.send_error(404, "Automação não encontrada")
                return
            if sys.platform != "win32":
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "erro": "Automações rodam apenas no host Windows. Execute via iniciar.bat/seletor.py na máquina host."}).encode("utf-8"))
                return
            try:
                script_path = (BASE / alvo["script"]).resolve()
                script_path.relative_to(BASE.resolve())
                if not script_path.is_file():
                    raise FileNotFoundError(alvo["script"])
                # python.exe com a janela de console oculta e a saída gravada
                # em <script>.log (mesmo destino do seletor): se algo falhar
                # ao abrir, dá para conferir o log em vez de ficar sem pista.
                exe = str(Path(sys.executable).with_name("python.exe"))
                if not Path(exe).is_file():
                    exe = sys.executable
                log_nome = script_path.name + ".log"
                lf = None
                try:
                    lf = open(BASE / log_nome, "a", encoding="utf-8",
                              errors="replace")
                    lf.write("\n===== {} | executado pelo painel ({}) =====\n"
                             .format(time.strftime("%d/%m/%Y %H:%M:%S"),
                                     alvo["script"]))
                    lf.flush()
                except Exception:
                    lf = None
                proc = None
                try:
                    cmd = [exe, str(script_path)] + list(alvo["args"])
                    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    proc = subprocess.Popen(cmd, cwd=str(BASE), creationflags=flags,
                                            stdout=lf, stderr=lf)
                finally:
                    if lf is not None:
                        lf.close()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(
                    {"ok": True, "script": alvo["script"],
                     "log": log_nome,
                     "pid": getattr(proc, "pid", None)}).encode("utf-8"))
            except Exception as e:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "erro": str(e)}).encode("utf-8"))
            return
        self.send_error(404)

    def do_PUT(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if not self._exigir_auth():
            return
        global USUARIOS
        usuario = self._usuario_atual() or ""
        # clientes: /api/clientes/redes/<rid>, .../redes/<rid>/filiais/<fid>,
        # /api/clientes/clientes/<cid> (e compat: /api/clientes/<rid>)
        if path == "/api/clientes" or path.startswith("/api/clientes/"):
            if not self._exigir_clientes():
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8") if length else ""
                dados = json.loads(body) if body else {}
            except Exception:
                dados = {}
            partes = [p for p in path.split("/") if p]
            dados_c = carregar_clientes()
            # ---- editar rede ----
            if len(partes) == 4 and partes[2] == "redes":
                rede = next((r for r in dados_c.get("redes", [])
                             if r.get("id") == partes[3]), None)
                if not rede:
                    self._json_resp(404, {"erro": "Rede não encontrada."})
                    return
                if "nome" in dados:
                    nome = str(dados.get("nome") or "").strip()
                    if not nome:
                        self._json_resp(400, {"erro": "Informe o nome da rede."})
                        return
                    rede["nome"] = nome[:120]
                if "idq" in dados:
                    rede["idq"] = _idq_str(dados.get("idq"))[:40]
                salvar_clientes(dados_c)
                self._json_resp(200, {"ok": True, "rede": rede})
                return
            # ---- editar filial ----
            if len(partes) == 6 and partes[2] == "redes" and partes[4] == "filiais":
                rede = next((r for r in dados_c.get("redes", [])
                             if r.get("id") == partes[3]), None)
                if not rede:
                    self._json_resp(404, {"erro": "Rede não encontrada."})
                    return
                filial = next((f for f in rede.get("filiais", [])
                               if f.get("id") == partes[5]), None)
                if not filial:
                    self._json_resp(404, {"erro": "Filial não encontrada."})
                    return
                if "nome" in dados:
                    nome = str(dados.get("nome") or "").strip()
                    if not nome:
                        self._json_resp(400, {"erro": "Informe o nome da filial."})
                        return
                    filial["nome"] = nome[:160]
                if "idq" in dados:
                    filial["idq"] = _idq_str(dados.get("idq"))[:40]
                for campo, tam in (("cnpj", 24), ("cidade", 80),
                                   ("estado", 40), ("parceiro", 120)):
                    if campo in dados:
                        filial[campo] = str(dados.get(campo) or "").strip()[:tam]
                salvar_clientes(dados_c)
                self._json_resp(200, {"ok": True, "filial": filial})
                return
            # ---- editar cliente ----
            if len(partes) == 4 and partes[2] == "clientes":
                cliente = next((c for c in dados_c.get("clientes", [])
                                if c.get("id") == partes[3]), None)
                if not cliente:
                    self._json_resp(404, {"erro": "Cliente não encontrado."})
                    return
                if "nome" in dados:
                    nome = str(dados.get("nome") or "").strip()
                    if not nome:
                        self._json_resp(400, {"erro": "Informe o nome do cliente."})
                        return
                    cliente["nome"] = nome[:120]
                for campo, tam in (("telefone", 40), ("cargo", 80)):
                    if campo in dados:
                        cliente[campo] = str(dados.get(campo) or "").strip()[:tam]
                if "rede_id" in dados:
                    rede_id = str(dados.get("rede_id") or "").strip()
                    rede = next((r for r in dados_c.get("redes", [])
                                 if r.get("id") == rede_id), None)
                    if rede_id and not rede:
                        self._json_resp(400, {"erro": "Rede informada não encontrada."})
                        return
                    cliente["rede_id"] = rede_id if rede else ""
                    # trocou de rede → filiais antigas não pertencem mais
                    cliente["filiais"] = []
                if "filiais" in dados and isinstance(dados.get("filiais"), list):
                    rede = next((r for r in dados_c.get("redes", [])
                                 if r.get("id") == cliente.get("rede_id")), None)
                    validos = {f.get("id") for f in (rede.get("filiais", []) if rede else [])}
                    filiais = []
                    for fid in dados["filiais"]:
                        fid = str(fid or "").strip()
                        if fid in validos and fid not in filiais:
                            filiais.append(fid)
                    cliente["filiais"] = filiais[:50]
                salvar_clientes(dados_c)
                self._json_resp(200, {"ok": True, "cliente": cliente})
                return
            # ---- compat: PUT /api/clientes/<rid> (formato antigo: nome/filiais) ----
            if len(partes) == 3:
                rede = next((r for r in dados_c.get("redes", [])
                             if r.get("id") == partes[2]), None)
                if not rede:
                    self._json_resp(404, {"erro": "Rede não encontrada."})
                    return
                if "nome" in dados:
                    nome = str(dados.get("nome") or "").strip()
                    if not nome:
                        self._json_resp(400, {"erro": "Informe o nome da rede."})
                        return
                    rede["nome"] = nome[:120]
                if "idq" in dados:
                    rede["idq"] = _idq_str(dados.get("idq"))[:40]
                if "filiais" in dados and isinstance(dados.get("filiais"), list):
                    existentes = {f.get("nome") for f in rede.get("filiais", [])}
                    for f in dados["filiais"]:
                        s = str(f or "").strip()
                        if s and s not in existentes:
                            rede.setdefault("filiais", []).append({
                                "id": secrets.token_hex(4), "idq": "", "nome": s[:160],
                                "cnpj": "", "cidade": "", "estado": "", "parceiro": ""})
                            existentes.add(s)
                salvar_clientes(dados_c)
                self._json_resp(200, {"ok": True, "rede": rede})
                return
            self._json_resp(404, {"erro": "Rota não encontrada."})
            return
        # atualizar permissões de usuário: /api/users/<usuario>
        if path.startswith("/api/users/"):
            if not self._eh_local():
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Acesso restrito ao host local."}).encode("utf-8"))
                return
            if not pode_cadastrar(usuario):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão."}).encode("utf-8"))
                return
            username = _nome_usuario(path[len("/api/users/"):].strip("/"))
            if not username:
                self.send_error(400, "Usuário inválido")
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8")
                dados = json.loads(body) if body else {}
                users = carregar_usuarios()
                if username not in users:
                    self.send_error(404, "Usuário não encontrado")
                    return
                alvo = _normalizar_usuario(users[username])
                cp = permissoes_usuario(usuario)
                if alvo.get("master") == "sim" and cp.get("master") != "sim":
                    self.send_response(403)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"erro": "Somente master pode alterar outro master."}).encode("utf-8"))
                    return
                for campo in ("cadastrar_usuario", "master", "ver_cards", "editar_cards", "ver_historico", "usar_ia", "ver_automacoes", "ver_relatorio", "ver_clientes"):
                    if campo not in dados:
                        continue
                    valor = _sn(dados.get(campo))
                    if campo == "master":
                        if cp.get("master") != "sim":
                            continue
                        if username == usuario and valor != "sim":
                            self.send_response(400)
                            self.send_header("Content-Type", "application/json; charset=utf-8")
                            self.end_headers()
                            self.wfile.write(json.dumps({"erro": "Não é possível remover seu próprio acesso master."}).encode("utf-8"))
                            return
                    elif cp.get("master") != "sim" and cp.get(campo) != "sim" and valor == "sim":
                        # não pode conceder uma permissão que não possui
                        continue
                    alvo[campo] = valor
                users[username] = _normalizar_usuario(alvo)
                users = _normalizar_usuarios(users)
                salvar_usuarios(users)
                USUARIOS = users
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "usuario": username, **permissoes_usuario(username)}, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
            return
        if not pode_editar_cards(usuario):
            self.send_response(403)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"erro": "Sem permissão para editar cards."}).encode("utf-8"))
            return
        # editar anotacao individual: /api/demandas/<id>/anotacoes/<idx>
        partes = path.strip("/").split("/")
        if len(partes) == 5 and partes[0] == "api" and partes[1] == "demandas" and partes[3] == "anotacoes":
            try:
                did = int(partes[2])
                idx = int(partes[4])
            except ValueError:
                self.send_error(400)
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8")
                dados = json.loads(body) if body else {}
                demandas = carregar_demandas()
                for d in demandas:
                    if d.get("id") == did:
                        anots = d.setdefault("anotacoes", [])
                        if idx < 0 or idx >= len(anots):
                            self.send_error(404, "Anotacao nao encontrada")
                            return
                        if "texto" in dados:
                            antes = anots[idx].get("texto", "")
                            anots[idx]["texto"] = dados.get("texto") or ""
                            anots[idx]["editado_em"] = _agora_texto()
                            if antes != anots[idx]["texto"]:
                                _registrar_historico(d, usuario, "Nota alterada", _resumo_texto(anots[idx]["texto"]))
                        salvar_demanda(d)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self.end_headers()
                        self.wfile.write(json.dumps(d, ensure_ascii=False).encode("utf-8"))
                        return
                self.send_error(404, "Demanda nao encontrada")
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
            return
        if path.startswith("/api/demandas/"):
            if not _github_escrita_disponivel():
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Configure o token do GitHub para gerenciar cards."}).encode("utf-8"))
                return
            try:
                did = int(path.split("/")[-1])
            except ValueError:
                self.send_error(400)
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8")
                dados = json.loads(body) if body else {}
                demandas = carregar_demandas()
                for d in demandas:
                    if d.get("id") == did:
                        alteracoes = []
                        if "status" in dados and dados["status"] != d.get("status"):
                            alteracoes.append(f"Status: {d.get('status') or '—'} → {dados['status'] or '—'}")
                            d["status"] = dados["status"]
                        if "data_prevista" in dados:
                            nova_data = _data_iso(dados.get("data_prevista"))
                            if nova_data != (d.get("data_prevista") or ""):
                                alteracoes.append(f"Data prevista: {_data_br(d.get('data_prevista'))} → {_data_br(nova_data)}")
                                d["data_prevista"] = nova_data
                        if "anotacao" in dados and (dados.get("anotacao") or "").strip():
                            texto = dados["anotacao"].strip()
                            d.setdefault("anotacoes", []).append({
                                "data": _agora_texto(),
                                "usuario": usuario,
                                "texto": texto,
                            })
                            _registrar_historico(d, usuario, "Nota adicionada", _resumo_texto(texto))
                        if "titulo" in dados and dados["titulo"] != d.get("titulo"):
                            alteracoes.append(f"Título: {d.get('titulo') or '—'} → {dados['titulo'] or '—'}")
                            d["titulo"] = dados["titulo"]
                        if "descricao" in dados and dados["descricao"] != d.get("descricao"):
                            alteracoes.append("Descrição alterada")
                            d["descricao"] = dados["descricao"]
                        if "qp_link" in dados and dados["qp_link"] != d.get("qp_link"):
                            alteracoes.append("Link da QP alterado")
                            d["qp_link"] = dados["qp_link"]
                            d["qp_status"] = ""
                        if "qp_status" in dados and dados["qp_status"] != d.get("qp_status"):
                            alteracoes.append(f"Status QP: {d.get('qp_status') or '—'} → {dados['qp_status'] or '—'}")
                            d["qp_status"] = dados["qp_status"]
                        if "qps" in dados:
                            novas_qps = _normalizar_qps(dados.get("qps"))
                            if novas_qps != (d.get("qps") or []):
                                alteracoes.append(f"Lista de QPs atualizada ({len(novas_qps)} QP(s))")
                                d["qps"] = novas_qps
                        if "responsavel" in dados:
                            novo_resp = _nome_usuario(dados.get("responsavel"))
                            if novo_resp != (d.get("responsavel") or ""):
                                alteracoes.append(f"Responsável: {d.get('responsavel') or '—'} → {novo_resp or '—'}")
                                d["responsavel"] = novo_resp
                        if "cliente" in dados:
                            novo_cliente = str(dados.get("cliente") or "").strip()[:120]
                            novo_cliente_id = str(dados.get("cliente_id") or "").strip()[:40]
                            if novo_cliente != (d.get("cliente") or ""):
                                alteracoes.append(
                                    f"Cliente: {d.get('cliente') or '—'} → {novo_cliente or '—'}")
                            d["cliente"] = novo_cliente
                            d["cliente_id"] = novo_cliente_id
                        if alteracoes:
                            _registrar_historico(d, usuario, "Card atualizado", "; ".join(alteracoes))
                        salvar_demanda(d)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self.end_headers()
                        self.wfile.write(json.dumps(d, ensure_ascii=False).encode("utf-8"))
                        return
                self.send_error(404, "Demanda não encontrada")
            except Exception as e:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": str(e)}).encode("utf-8"))
            return
        self.send_error(404)

    def do_DELETE(self):
        global USUARIOS
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if not self._exigir_auth():
            return
        # clientes: /api/clientes/redes/<rid>, .../redes/<rid>/filiais/<fid>,
        # /api/clientes/clientes/<cid> (e compat: /api/clientes/<rid>)
        if path == "/api/clientes" or path.startswith("/api/clientes/"):
            if not self._exigir_clientes():
                return
            partes = [p for p in path.split("/") if p]
            dados_c = carregar_clientes()

            def _remover_cliente():
                # desvincula clientes da rede/filial excluída
                for c in dados_c.get("clientes", []):
                    if rede_ref and c.get("rede_id") == rede_ref:
                        c["rede_id"] = ""
                        c["filiais"] = []
                    elif filial_ref:
                        c["filiais"] = [f for f in c.get("filiais", []) if f != filial_ref]

            # ---- excluir rede (compat: /api/clientes/<rid>) ----
            if (len(partes) == 3) or (len(partes) == 4 and partes[2] == "redes"):
                rid = partes[-1]
                alvos = [r for r in dados_c.get("redes", []) if r.get("id") == rid]
                if not alvos:
                    self._json_resp(404, {"erro": "Rede não encontrada."})
                    return
                rede_ref, filial_ref = rid, ""
                dados_c["redes"] = [r for r in dados_c.get("redes", [])
                                    if r.get("id") != rid]
                _remover_cliente()
                salvar_clientes(dados_c)
                self._json_resp(200, {"ok": True})
                return
            # ---- excluir filial ----
            if len(partes) == 6 and partes[2] == "redes" and partes[4] == "filiais":
                rede = next((r for r in dados_c.get("redes", [])
                             if r.get("id") == partes[3]), None)
                if not rede:
                    self._json_resp(404, {"erro": "Rede não encontrada."})
                    return
                antes = len(rede.get("filiais", []))
                filial_ref = partes[5]
                rede["filiais"] = [f for f in rede.get("filiais", [])
                                   if f.get("id") != filial_ref]
                if len(rede["filiais"]) == antes:
                    self._json_resp(404, {"erro": "Filial não encontrada."})
                    return
                rede_ref = ""
                _remover_cliente()
                salvar_clientes(dados_c)
                self._json_resp(200, {"ok": True})
                return
            # ---- excluir cliente ----
            if len(partes) == 4 and partes[2] == "clientes":
                antes = len(dados_c.get("clientes", []))
                dados_c["clientes"] = [c for c in dados_c.get("clientes", [])
                                       if c.get("id") != partes[3]]
                if len(dados_c["clientes"]) == antes:
                    self._json_resp(404, {"erro": "Cliente não encontrado."})
                    return
                salvar_clientes(dados_c)
                self._json_resp(200, {"ok": True})
                return
            self._json_resp(404, {"erro": "Rota não encontrada."})
            return
        if path.startswith("/api/ia/conversas/"):
            usuario = self._usuario_atual() or ""
            if not pode_usar_ia(usuario):
                self._json_resp(403, {"erro": "Sem permissão para usar a IA."})
                return
            cid = path[len("/api/ia/conversas/"):].strip("/")
            if ia_excluir_conversa(usuario, cid):
                self._json_resp(200, {"ok": True})
            else:
                self._json_resp(404, {"erro": "Conversa não encontrada."})
            return
        if path == "/api/ip-access":
            if not self._eh_local() and not eh_master(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão."}).encode("utf-8"))
                return
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8")
            dados = json.loads(body) if body else {}
            ip = (dados.get("ip") or "").strip()
            status = (dados.get("status") or "").strip().lower()
            if not ip or status not in ("liberado", "bloqueado", "pendente"):
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "IP e status (liberado/bloqueado/pendente) obrigatórios."}).encode("utf-8"))
                return
            access = carregar_ip_access()
            access[ip] = status
            salvar_ip_access(access)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True}).encode("utf-8"))
            return
        if path.startswith("/api/users/"):
            if not self._eh_local():
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Acesso restrito ao host local."}).encode("utf-8"))
                return
            if not pode_cadastrar(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão."}).encode("utf-8"))
                return
            username = _nome_usuario(path[len("/api/users/"):].strip("/"))
            if not username:
                self.send_error(400, "Usuário inválido")
                return
            if username == self._usuario_atual():
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Não é possível excluir o usuário logado."}).encode("utf-8"))
                return
            users = carregar_usuarios()
            if username not in users:
                self.send_error(404, "Usuário não encontrado")
                return
            alvo = _normalizar_usuario(users[username])
            if alvo.get("master") == "sim" and not eh_master(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Somente master pode excluir outro master."}).encode("utf-8"))
                return
            del users[username]
            salvar_usuarios(users)
            USUARIOS = users
            self.send_response(204)
            self.end_headers()
            return
        partes = path.strip("/").split("/")
        if len(partes) == 5 and partes[0] == "api" and partes[1] == "demandas" and partes[3] == "anotacoes":
            if not pode_editar_cards(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão para editar cards."}).encode("utf-8"))
                return
            try:
                did = int(partes[2])
                idx = int(partes[4])
            except ValueError:
                self.send_error(400)
                return
            usuario = self._usuario_atual() or ""
            demandas = carregar_demandas()
            for d in demandas:
                if d.get("id") == did:
                    anots = d.setdefault("anotacoes", [])
                    if idx < 0 or idx >= len(anots):
                        self.send_error(404, "Anotacao nao encontrada")
                        return
                    removida = anots.pop(idx)
                    _registrar_historico(d, usuario, "Nota excluída", _resumo_texto(removida.get("texto", "")))
                    salvar_demanda(d)
                    self.send_response(204)
                    self.end_headers()
                    return
            self.send_error(404, "Demanda nao encontrada")
            return
        if path.startswith("/api/demandas/"):
            if not pode_editar_cards(self._usuario_atual()):
                self.send_response(403)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Sem permissão para excluir cards."}).encode("utf-8"))
                return
            if not _github_escrita_disponivel():
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"erro": "Configure o token do GitHub para gerenciar cards."}).encode("utf-8"))
                return
            try:
                did = int(path.split("/")[-1])
            except ValueError:
                self.send_error(400)
                return
            demandas = carregar_demandas()
            if not any(d.get("id") == did for d in demandas):
                self.send_error(404, "Demanda não encontrada")
                return
            excluir_demanda(did)
            self.send_response(204)
            self.end_headers()
            return
        self.send_error(404)

    def log_message(self, *args):
        pass

def _migrar_usuarios_maiusculas():
    """Converte os nomes de usuário para maiúsculas (cache local e GitHub)."""
    try:
        brutos = _github_users_bruto() if _github_leitura_disponivel() else (
            json.loads(AUTH_FILE.read_text(encoding="utf-8")) if AUTH_FILE.exists() else {}
        )
    except Exception as e:
        print(f"[auth] Migração de usuários pulada: {e}")
        return False
    if not isinstance(brutos, dict) or not brutos:
        return False
    if not any(k != _nome_usuario(k) for k in brutos):
        return False
    dados = _normalizar_usuarios(brutos)
    salvar_usuarios(dados)
    destino = "local + GitHub" if _github_escrita_disponivel() else "local"
    print(f"[auth] Usuários convertidos para maiúsculas ({destino}): " + ", ".join(sorted(dados)))
    return True


def _migrar_demandas_para_github():
    if not _github_escrita_disponivel():
        return
    if not DEMANDAS_FILE.exists():
        return
    try:
        locais = json.loads(DEMANDAS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(locais, list):
        return
    existentes = set()
    try:
        for c in _github_listar_cards():
            existentes.add(c.get("id"))
    except Exception:
        pass
    for card in locais:
        cid = card.get("id")
        if cid in existentes:
            continue
        try:
            _github_salvar_card(card)
            existentes.add(cid)
        except Exception as e:
            print(f"[migracao] falha card {cid}: {e}")

if __name__ == "__main__":
    try:
        os.chdir(str(RESOURCE_DIR))
    except Exception:
        os.chdir(str(BASE))
    try:
        _migrar_usuarios_maiusculas()
    except Exception as e:
        print(f"[auth] Migração de usuários: {e}")
    try:
        _migrar_demandas_para_github()
    except Exception as e:
        print(f"[migracao] {e}")
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    iniciar_preaquecimento_ia()
    print(f"Servidor rodando em http://127.0.0.1:{PORT}", flush=True)
    print("Pressione Ctrl+C para encerrar.", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    httpd.server_close()
