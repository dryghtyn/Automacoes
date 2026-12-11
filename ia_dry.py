"""IA Dry - automação de perguntas à IA com login e permissões.

Roda na bandeja do Windows sem abrir janela. Pode rodar no mesmo computador do
painel ou em outro computador da rede: o endereço (IP e porta) do servidor do
painel é configurável na própria tela de login.

Ao iniciar:
- se existir uma sessão criptografada válida, fica oculta na bandeja;
- caso contrário, abre a tela local de servidor, usuário e senha.

Clique esquerdo no ícone abre o assistente. Botão direito permite configurar o
servidor, trocar de usuário (logout) ou sair. A IA pode criar, editar, excluir e
anotar cards, sempre respeitando as permissões do usuário logado no servidor.

A sessão fica em %APPDATA%\\IA Dry\\sessao.dat, criptografada com o Windows
(DPAPI) e vinculada ao usuário da máquina. O endereço do servidor fica em
%APPDATA%\\IA Dry\\config.json.
"""
import base64
import base64
import ctypes
import hashlib
import hmac
import json
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import tkinter as tk   # global: métodos da classe (diálogos, anexos, histórico)
                       # usam tk; em _loop() o import local continua valendo

BASE = Path(__file__).resolve().parent
APP_NAME = "IA Dry"
APPDATA = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
IA_DIR = APPDATA / APP_NAME
SESSAO_FILE = IA_DIR / "sessao.dat"
CONFIG_FILE = IA_DIR / "config.json"
LOG_FILE = BASE / "Log" / "ia_dry.log"
MUTEX_NAME = "Local\\IADryTray"
SERVIDOR_PADRAO = "http://127.0.0.1:8765"
# limites dos anexos (imagem/áudio/vídeo) enviados à IA
ANEXO_MAX_ARQUIVO = 8 * 1024 * 1024
ANEXO_MAX_TOTAL = 20 * 1024 * 1024
ANEXO_MAX_QTD = 6
ANEXO_EXTS = (
    "png", "jpg", "jpeg", "gif", "webp", "bmp",
    "mp3", "wav", "ogg", "m4a", "aac", "flac",
    "mp4", "webm", "mov",
)
ANEXO_MIMES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp",
    "mp3": "audio/mpeg", "wav": "audio/wav", "ogg": "audio/ogg",
    "m4a": "audio/mp4", "aac": "audio/aac", "flac": "audio/flac",
    "mp4": "video/mp4", "webm": "video/webm", "mov": "video/quicktime",
}
CAMPOS_PERMISSAO = (
    "cadastrar_usuario", "master", "ver_cards",
    "editar_cards", "ver_historico", "usar_ia",
    "ver_automacoes", "ver_relatorio",
)

BG = "#0f172a"
BG_CAIXA = "#0b1220"
BG_ENTRADA = "#1e293b"
FG = "#e2e8f0"
FG_SUAVE = "#94a3b8"
AZUL = "#3b82f6"
CINZA = "#334155"
VERDE = "#86efac"
VERMELHO = "#fca5a5"
ROXO = "#8b5cf6"

_mutex_handle = None


# ---------------------------------------------------------------------------
# Log e instância única
# ---------------------------------------------------------------------------
def _log(texto):
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("%d/%m/%Y %H:%M:%S") + " " + str(texto) + "\n")
    except Exception:
        pass


def _log_para_arquivo():
    global _log_handle
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        _log_handle = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        _log_handle.write(
            "\n===== IA Dry iniciado em "
            + time.strftime("%d/%m/%Y %H:%M:%S")
            + " =====\n"
        )
        sys.stdout = _log_handle
        sys.stderr = _log_handle
    except Exception:
        pass


def _instancia_ja_aberta():
    global _mutex_handle
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        _mutex_handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        return kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return False


def _mensagem(texto, titulo="IA Dry", erro=True):
    flags = 0x10 if erro else 0x40
    try:
        ctypes.windll.user32.MessageBoxW(None, texto, titulo, flags)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Configuração do servidor (IP/porta)
# ---------------------------------------------------------------------------
def _normalizar_servidor(texto):
    """Aceita 192.168.0.10, 192.168.0.10:8765 ou http://192.168.0.10:8765."""
    t = str(texto or "").strip()
    if not t:
        t = SERVIDOR_PADRAO
    if "://" not in t:
        t = "http://" + t
    partes = urllib.parse.urlsplit(t)
    if partes.scheme not in ("http", "https"):
        raise ValueError("Endereço inválido. Use http://IP:porta.")
    host = (partes.hostname or "").strip()
    if not host:
        raise ValueError("Informe o IP ou o nome do computador do painel.")
    try:
        porta = partes.port or 8765
    except ValueError:
        raise ValueError("Porta inválida. Use um número entre 1 e 65535.")
    if not (1 <= porta <= 65535):
        raise ValueError("Porta inválida. Use um número entre 1 e 65535.")
    if ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    return f"{partes.scheme}://{host}:{porta}"


def _carregar_config():
    cfg = {"servidor": SERVIDOR_PADRAO}
    if CONFIG_FILE.exists():
        try:
            dados = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(dados, dict) and dados.get("servidor"):
                cfg["servidor"] = _normalizar_servidor(dados["servidor"])
        except Exception:
            pass
    return cfg


def _salvar_config(servidor):
    try:
        IA_DIR.mkdir(parents=True, exist_ok=True)
        dados = {"servidor": _normalizar_servidor(servidor)}
        CONFIG_FILE.write_text(
            json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as e:
        _log("Falha ao salvar configuração: " + repr(e))


# ---------------------------------------------------------------------------
# Iniciar com o Windows (chave HKCU\...\Run)
# ---------------------------------------------------------------------------
_CHAVE_INICIO = r"Software\Microsoft\Windows\CurrentVersion\Run"
_VALOR_INICIO = "IA Dry"


def _executavel_inicio():
    """pythonw.exe (sem console) quando roda como script; o .exe quando empacotado."""
    exe = Path(sys.executable)
    if not getattr(sys, "frozen", False) and exe.name.lower() == "python.exe":
        sem_console = exe.with_name("pythonw.exe")
        if sem_console.exists():
            return sem_console
    return exe


def _comando_inicio():
    exe = f'"{_executavel_inicio()}"'
    if getattr(sys, "frozen", False):
        return exe
    return f'{exe} "{Path(__file__).resolve()}"'


def iniciar_com_windows_ativo():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _CHAVE_INICIO) as chave:
            valor, _tipo = winreg.QueryValueEx(chave, _VALOR_INICIO)
        return bool(valor)
    except Exception:
        return False


def definir_iniciar_com_windows(ativar):
    """Ativa/desliga o início automático da IA Dry com o Windows."""
    import winreg
    if ativar:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, _CHAVE_INICIO, 0, winreg.KEY_SET_VALUE
        ) as chave:
            winreg.SetValueEx(
                chave, _VALOR_INICIO, 0, winreg.REG_SZ, _comando_inicio()
            )
        _log("Início com o Windows ativado: " + _comando_inicio())
        return True
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _CHAVE_INICIO, 0, winreg.KEY_SET_VALUE
        ) as chave:
            winreg.DeleteValue(chave, _VALOR_INICIO)
        _log("Início com o Windows desativado.")
    except FileNotFoundError:
        pass
    return True


# ---------------------------------------------------------------------------
# Criptografia local da sessão
# ---------------------------------------------------------------------------
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_ulong),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi_transform(data, proteger):
    """Usa DPAPI do Windows. Retorna None se não estiver disponível."""
    if os.name != "nt":
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        entrada, _buf = _blob(data)
        saida = _DATA_BLOB()
        func = crypt32.CryptProtectData if proteger else crypt32.CryptUnprotectData
        func.restype = ctypes.c_int
        func.argtypes = [
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_wchar_p,
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(_DATA_BLOB),
        ]
        if not func(ctypes.byref(entrada), None, None, None, None, 0, ctypes.byref(saida)):
            return None
        try:
            return ctypes.string_at(saida.pbData, saida.cbData)
        finally:
            try:
                kernel32.LocalFree.argtypes = [ctypes.c_void_p]
                kernel32.LocalFree.restype = ctypes.c_void_p
                kernel32.LocalFree(saida.pbData)
            except Exception:
                pass
    except Exception:
        return None


def _chave_fallback():
    seed = "|".join([
        os.environ.get("COMPUTERNAME", ""),
        os.environ.get("USERNAME", ""),
        APP_NAME,
    ]).encode("utf-8")
    return hashlib.sha256(seed).digest()


def _fallback_criptografar(raw):
    chave = _chave_fallback()
    assinatura = hmac.new(chave, raw, hashlib.sha256).digest()
    fluxo = bytes(b ^ chave[i % len(chave)] for i, b in enumerate(raw))
    return b"IADRYF1\n" + base64.b64encode(assinatura + fluxo)


def _fallback_descriptografar(bruto):
    try:
        dados = base64.b64decode(bruto.split(b"\n", 1)[1])
        assinatura, fluxo = dados[:32], dados[32:]
        chave = _chave_fallback()
        raw = bytes(b ^ chave[i % len(chave)] for i, b in enumerate(fluxo))
        esperado = hmac.new(chave, raw, hashlib.sha256).digest()
        if not hmac.compare_digest(assinatura, esperado):
            return None
        return raw
    except Exception:
        return None


def _salvar_sessao(usuario, permissoes, cookie, servidor):
    dados = {
        "usuario": usuario,
        "permissoes": dict(permissoes or {}),
        "cookie": cookie or "",
        "servidor": _normalizar_servidor(servidor),
        "atualizado_em": time.strftime("%d/%m/%Y %H:%M:%S"),
    }
    raw = json.dumps(dados, ensure_ascii=False).encode("utf-8")
    blob = _dpapi_transform(raw, True)
    if blob:
        conteudo = b"IADRY1\n" + base64.b64encode(blob)
    else:
        conteudo = _fallback_criptografar(raw)
    IA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SESSAO_FILE.with_name(SESSAO_FILE.name + ".tmp")
    tmp.write_bytes(conteudo)
    os.replace(tmp, SESSAO_FILE)
    try:
        ctypes.windll.kernel32.SetFileAttributesW(str(SESSAO_FILE), 0x02)  # oculto
    except Exception:
        pass


def _carregar_sessao():
    if not SESSAO_FILE.exists():
        return None
    try:
        bruto = SESSAO_FILE.read_bytes()
        if bruto.startswith(b"IADRY1\n"):
            raw = _dpapi_transform(base64.b64decode(bruto.split(b"\n", 1)[1]), False)
        elif bruto.startswith(b"IADRYF1\n"):
            raw = _fallback_descriptografar(bruto)
        else:
            return None
        if not raw:
            return None
        dados = json.loads(raw.decode("utf-8"))
        if not isinstance(dados, dict) or not dados.get("usuario"):
            return None
        return dados
    except Exception:
        return None


def _apagar_sessao():
    try:
        if SESSAO_FILE.exists():
            try:
                ctypes.windll.kernel32.SetFileAttributesW(str(SESSAO_FILE), 0x80)
            except Exception:
                pass
            SESSAO_FILE.unlink()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Cliente HTTP do painel
# ---------------------------------------------------------------------------
class ErroServidor(Exception):
    def __init__(self, mensagem, status=0):
        super().__init__(mensagem)
        self.status = int(status or 0)


class MfaNecessario(Exception):
    def __init__(self, dados=None):
        super().__init__("Código MFA necessário.")
        self.dados = dados or {}


class MfaConfiguracao(Exception):
    def __init__(self, dados=None):
        super().__init__("Configuração de MFA necessária.")
        self.dados = dados or {}


def _status(resp):
    try:
        return int(getattr(resp, "status", None) or getattr(resp, "code", 0) or 0)
    except Exception:
        return 0


def _http(servidor, metodo, caminho, dados=None, cookie=None, timeout=60):
    url = str(servidor).rstrip("/") + caminho
    corpo = None
    cabecalhos = {
        "Accept": "application/json, text/event-stream",
        "User-Agent": "IA-Dry/1.0",
    }
    if dados is not None:
        corpo = json.dumps(dados, ensure_ascii=False).encode("utf-8")
        cabecalhos["Content-Type"] = "application/json; charset=utf-8"
    if cookie:
        cabecalhos["Cookie"] = "session=" + str(cookie)
    req = urllib.request.Request(url, data=corpo, headers=cabecalhos, method=metodo)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        return e
    except urllib.error.URLError as e:
        motivo = getattr(e, "reason", e)
        raise ConnectionError(
            "Não foi possível conectar em " + str(servidor) + ".\n"
            "Verifique se o painel está ligado, se o IP/porta estão corretos e "
            "se o firewall permite a conexão.\n\nDetalhe: " + str(motivo)[:200]
        )
    except (TimeoutError, OSError) as e:
        raise ConnectionError(
            "Tempo esgotado ao conectar em " + str(servidor) + ".\n"
            "Verifique a rede e o endereço configurado.\n\nDetalhe: " + str(e)[:200]
        )


def _corpo(resp):
    try:
        return resp.read().decode("utf-8", "replace")
    except Exception:
        return ""
    finally:
        try:
            resp.close()
        except Exception:
            pass


def _json_de(corpo):
    try:
        dados = json.loads(corpo) if str(corpo or "").strip() else {}
        return dados if isinstance(dados, dict) else {}
    except Exception:
        return {}


def _mensagem_erro(status, corpo):
    dados = _json_de(corpo)
    msg = str(dados.get("erro") or "").strip()
    if msg:
        if status == 403 and "acesso" in msg.lower() and "liber" not in msg.lower():
            msg += " Peça a liberação do IP ao administrador do painel."
        return msg
    if status == 401:
        return "Sessão expirada. Entre novamente."
    if status == 403:
        return "Acesso negado pelo servidor. Peça a liberação do IP ao administrador do painel."
    if status == 502:
        return "O servidor não conseguiu falar com a IA. Tente novamente em instantes."
    texto = str(corpo or "").strip()
    if texto and "<html" not in texto.lower():
        return texto[:300]
    return "O servidor respondeu com erro (HTTP " + str(status) + ")."


def _extrair_cookie(resp):
    try:
        valores = resp.headers.get_all("Set-Cookie") or []
    except Exception:
        valores = []
    for valor in valores:
        for parte in str(valor).split(";"):
            parte = parte.strip()
            if parte.lower().startswith("session="):
                return parte.split("=", 1)[1].strip()
    return ""


def _login_http(servidor, usuario, senha, mfa):
    resp = _http(
        servidor, "POST", "/login",
        {"usuario": usuario, "senha": senha, "mfa_code": mfa},
        timeout=45,
    )
    status = _status(resp)
    cookie = _extrair_cookie(resp)
    corpo = _corpo(resp)
    dados = _json_de(corpo)
    if dados.get("mfa_setup_required"):
        raise MfaConfiguracao(dados)
    if dados.get("mfa_required"):
        raise MfaNecessario(dados)
    if status != 200:
        raise ErroServidor(_mensagem_erro(status, corpo), status)
    if not cookie:
        raise ErroServidor("O servidor não retornou a sessão de login.", status)

    resp2 = _http(servidor, "GET", "/api/me", cookie=cookie, timeout=30)
    status2 = _status(resp2)
    corpo2 = _corpo(resp2)
    if status2 != 200:
        raise ErroServidor(_mensagem_erro(status2, corpo2), status2)
    info = _json_de(corpo2)
    usuario_final = str(info.get("usuario") or usuario)
    permissoes = {c: info.get(c, "não") for c in CAMPOS_PERMISSAO}
    return usuario_final, permissoes, cookie, info


def _validar_sessao(servidor, cookie):
    resp = _http(servidor, "GET", "/api/me", cookie=cookie, timeout=15)
    status = _status(resp)
    corpo = _corpo(resp)
    if status != 200:
        raise ErroServidor(_mensagem_erro(status, corpo), status)
    return _json_de(corpo)


def _logout_http(servidor, cookie):
    try:
        resp = _http(servidor, "GET", "/logout", cookie=cookie, timeout=10)
        _corpo(resp)
    except Exception:
        pass


def _testar_conexao(servidor):
    """Retorna (ok, mensagem)."""
    resp = _http(servidor, "GET", "/login", timeout=8)
    status = _status(resp)
    corpo = _corpo(resp)
    if status in (200, 302):
        return True, ""
    if status == 403:
        return False, _mensagem_erro(status, corpo)
    return False, "O servidor respondeu HTTP " + str(status) + ", mas não parece ser o painel."


def _iterar_sse(resp):
    try:
        for bruto in resp:
            linha = bruto.decode("utf-8", "replace").strip()
            if not linha.startswith("data:"):
                continue
            texto = linha[5:].strip()
            if not texto or texto == "[DONE]":
                continue
            try:
                evento = json.loads(texto)
            except Exception:
                continue
            if isinstance(evento, dict):
                yield evento
    finally:
        try:
            resp.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Interface Tk + bandeja
def _icone_anexo(mime):
    mime = str(mime or "").lower()
    if mime.startswith("image/"):
        return "🖼️"
    if mime.startswith("audio/"):
        return "🎵"
    if mime.startswith("video/"):
        return "🎬"
    return "📎"


def _fmt_tamanho(b):
    b = int(b or 0)
    if b < 1024:
        return "%d B" % b
    if b < 1024 * 1024:
        return "%d KB" % round(b / 1024)
    return "%.1f MB" % (b / (1024 * 1024))


# ---------------------------------------------------------------------------
class IADryApp:
    def __init__(self):
        self.fila = queue.Queue()
        self.config = _carregar_config()
        self.servidor = self.config.get("servidor") or SERVIDOR_PADRAO
        self.usuario = ""
        self.permissoes = {}
        self.cookie = ""
        self.ia_info = {}
        self.aviso_servidor = ""
        self.mensagens = []
        self.anexos = []
        # histórico de conversas (mesmo store do painel: /api/ia/conversas)
        self.conv_id = None          # id da conversa atual no servidor
        self.conv_sujo = False       # há mensagens novas ainda não salvas
        self.conv_retomada = False   # já tentou retomar a última conversa
        self.dlg_hist = None
        self.hist_corpo = None
        self.ocupado = False
        self.login_ocupado = False
        self.pronto = False
        self.pedido_mostrar = False
        self.saindo = False
        self.tray_icon = None
        self.root = None
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._inicializar, daemon=True).start()

    # -- API chamada pela bandeja ------------------------------------------
    def mostrar(self):
        self.fila.put(("mostrar", None))

    def ocultar(self):
        self.fila.put(("ocultar", None))

    def logout(self):
        self.fila.put(("logout", None))

    def configurar_servidor(self):
        self.fila.put(("configurar", None))

    def sair(self):
        self.saindo = True
        self.fila.put(("sair", None))

    # -- utilidades --------------------------------------------------------
    def tem(self, campo):
        return self.permissoes.get(campo) == "sim" or self.permissoes.get("master") == "sim"

    def _rotulo_servidor(self):
        return self.servidor.replace("http://", "").replace("https://", "").rstrip("/")

    def _atualizar_titulo(self):
        if self.tray_icon is None:
            return
        try:
            if self.usuario:
                texto = "IA Dry - " + self.usuario + " @ " + self._rotulo_servidor()
            else:
                texto = "IA Dry - clique para entrar"
            self.tray_icon.title = texto
        except Exception:
            pass

    # -- inicialização -----------------------------------------------------
    def _inicializar(self):
        sessao = _carregar_sessao()
        if not sessao:
            self.fila.put(("init_sem_sessao", ""))
            return
        try:
            servidor_sessao = _normalizar_servidor(sessao.get("servidor") or "")
        except Exception:
            servidor_sessao = ""
        if servidor_sessao != self.servidor:
            _apagar_sessao()
            self.fila.put((
                "init_sem_sessao",
                "O servidor configurado mudou. Entre novamente.",
            ))
            return
        usuario = str(sessao.get("usuario") or "").strip()
        cookie = str(sessao.get("cookie") or "").strip()
        if not usuario or not cookie:
            _apagar_sessao()
            self.fila.put(("init_sem_sessao", "Sessão local inválida. Entre novamente."))
            return
        permissoes = dict(sessao.get("permissoes") or {})
        try:
            info = _validar_sessao(self.servidor, cookie)
        except ErroServidor as e:
            if e.status == 401:
                _apagar_sessao()
                self.fila.put(("init_sem_sessao", "Sua sessão expirou. Entre novamente."))
            else:
                self.fila.put(("init_offline", {
                    "usuario": usuario, "permissoes": permissoes,
                    "cookie": cookie, "ia": {}, "aviso": str(e),
                }))
            return
        except ConnectionError as e:
            self.fila.put(("init_offline", {
                "usuario": usuario, "permissoes": permissoes,
                "cookie": cookie, "ia": {}, "aviso": str(e),
            }))
            return
        usuario = str(info.get("usuario") or usuario)
        permissoes = {c: info.get(c, permissoes.get(c, "não")) for c in CAMPOS_PERMISSAO}
        try:
            _salvar_sessao(usuario, permissoes, cookie, self.servidor)
        except Exception as e:
            _log("Falha ao renovar sessão local: " + repr(e))
        self.fila.put(("init_sessao", {
            "usuario": usuario, "permissoes": permissoes,
            "cookie": cookie, "ia": info, "aviso": "",
        }))

    # -- loop Tk -----------------------------------------------------------
    def _imagem_tk(self, tamanho):
        """Carrega o logo como imagem do Tk ( precisa rodar na thread da interface)."""
        try:
            from PIL import Image, ImageTk

            img = Image.open(LOGO_FILE).convert("RGBA")
            if img.size != (tamanho, tamanho):
                img = img.resize((tamanho, tamanho), Image.LANCZOS)
            return ImageTk.PhotoImage(img)
        except Exception as e:
            _log("Falha ao carregar logo da janela: " + repr(e))
            return None

    def _aplicar_icone(self, root):
        """Define o ícone da barra de tarefas e da janela."""
        # .ico nativo: é o que o Windows usa no botão da barra de tarefas.
        try:
            if ICO_FILE.exists():
                root.iconbitmap(default=str(ICO_FILE))
                root.iconbitmap(str(ICO_FILE))
        except Exception as e:
            _log("Falha ao aplicar iconbitmap: " + repr(e))
        icone = self._imagem_tk(64)
        if icone is not None:
            self._icone_janela = icone  # mantém a referência viva
            try:
                root.iconphoto(True, icone)
                root.iconphoto(False, icone)
            except Exception as e:
                _log("Falha ao aplicar ícone da janela: " + repr(e))
        self.root.after(60, lambda: self._aplicar_icone_win32(root))

    def _aplicar_icone_win32(self, root):
        """Reforça o ícone no HWND real, que é o usado pela barra de tarefas."""
        if os.name != "nt" or not ICO_FILE.exists():
            return
        try:
            user32 = ctypes.windll.user32
            user32.LoadImageW.restype = ctypes.c_void_p
            user32.LoadImageW.argtypes = [
                ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint,
                ctypes.c_int, ctypes.c_int, ctypes.c_uint,
            ]
            user32.SendMessageW.restype = ctypes.c_void_p
            user32.SendMessageW.argtypes = [
                ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p,
            ]
            user32.GetParent.restype = ctypes.c_void_p
            root.update_idletasks()
            hwnd = root.winfo_id()
            pai = user32.GetParent(hwnd)
            if pai:
                hwnd = pai
            LR_LOADFROMFILE = 0x00000010
            IMAGE_ICON = 1
            WM_SETICON = 0x0080
            for tamanho, tipo in ((32, 0), (64, 1), (256, 1)):
                hicon = user32.LoadImageW(
                    None, str(ICO_FILE), IMAGE_ICON, tamanho, tamanho,
                    LR_LOADFROMFILE,
                )
                if hicon:
                    user32.SendMessageW(hwnd, WM_SETICON, tipo, hicon)
        except Exception as e:
            _log("Falha ao aplicar ícone Win32: " + repr(e))

    def _loop(self):
        import tkinter as tk
        from tkinter.scrolledtext import ScrolledText

        root = tk.Tk()
        self.root = root
        root.withdraw()
        root.title("IA Dry - Assistente de Automações")
        root.geometry("760x600")
        root.minsize(580, 460)
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.ocultar)
        # minimizar (botão −) some a janela da barra de tarefas: fica na bandeja
        root.bind("<Unmap>", self._ao_minimizar)
        self._aplicar_icone(root)

        # ---------------- tela de login ---------------- #
        login = tk.Frame(root, bg=BG)
        self.frame_login = login
        logo_login = self._imagem_tk(88)
        if logo_login is not None:
            self._logo_login = logo_login
            tk.Label(login, image=logo_login, bg=BG).pack(pady=(26, 4))
            pad_titulo = (0, 2)
        else:
            pad_titulo = (38, 2)
        tk.Label(login, text="IA Dry", fg=FG, bg=BG,
                 font=("Segoe UI", 22, "bold")).pack(pady=pad_titulo)
        tk.Label(login, text="Assistente de IA com permissões do painel",
                 fg=FG_SUAVE, bg=BG, font=("Segoe UI", 10)).pack()
        tk.Label(login, text="Informe o servidor do painel e entre com seu usuário.",
                 fg=FG_SUAVE, bg=BG, font=("Segoe UI", 9)).pack(pady=(4, 16))

        form = tk.Frame(login, bg=BG)
        form.pack()
        tk.Label(form, text="Servidor (IP:porta do computador do painel)",
                 fg=FG, bg=BG, anchor="w", font=("Segoe UI", 9, "bold")
                 ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 3))
        self.ent_servidor = tk.Entry(form, width=34, bg=BG_ENTRADA, fg=FG,
                                     insertbackground=FG, relief="flat",
                                     font=("Segoe UI", 11))
        self.ent_servidor.grid(row=1, column=0, sticky="we", ipady=7, pady=(0, 4))
        self.btn_testar = tk.Button(form, text="Testar", command=self._testar_servidor,
                                    bg=CINZA, fg=FG, relief="flat", width=9,
                                    font=("Segoe UI", 9, "bold"), cursor="hand2")
        self.btn_testar.grid(row=1, column=1, sticky="we", padx=(8, 0), ipady=4)
        tk.Label(form, text="Ex.: 192.168.0.10:8765 ou http://192.168.0.10:8765",
                 fg="#64748b", bg=BG, anchor="w", font=("Segoe UI", 8)
                 ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(0, 10))

        tk.Label(form, text="Usuário", fg=FG, bg=BG, anchor="w",
                 font=("Segoe UI", 9, "bold")).grid(row=3, column=0, columnspan=2, sticky="w", pady=(0, 3))
        self.ent_usuario = tk.Entry(form, width=34, bg=BG_ENTRADA, fg=FG,
                                    insertbackground=FG, relief="flat",
                                    font=("Segoe UI", 11))
        self.ent_usuario.grid(row=4, column=0, columnspan=2, sticky="we", ipady=7, pady=(0, 10))
        self.ent_usuario.bind("<KeyRelease>", self._usuario_maiusculas)
        self.ent_usuario.bind("<FocusOut>", self._usuario_maiusculas)
        tk.Label(form, text="Senha", fg=FG, bg=BG, anchor="w",
                 font=("Segoe UI", 9, "bold")).grid(row=5, column=0, columnspan=2, sticky="w", pady=(0, 3))
        self.ent_senha = tk.Entry(form, width=34, show="*", bg=BG_ENTRADA, fg=FG,
                                  insertbackground=FG, relief="flat",
                                  font=("Segoe UI", 11))
        self.ent_senha.grid(row=6, column=0, columnspan=2, sticky="we", ipady=7)

        self.frame_mfa = tk.Frame(form, bg=BG)
        self.frame_mfa.grid(row=7, column=0, columnspan=2, sticky="we", pady=(10, 0))
        tk.Label(self.frame_mfa, text="Código MFA (autenticador)", fg=FG, bg=BG,
                 anchor="w", font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(0, 3))
        self.ent_mfa = tk.Entry(self.frame_mfa, width=12, bg=BG_ENTRADA, fg=FG,
                                insertbackground=FG, relief="flat",
                                font=("Segoe UI", 11))
        self.ent_mfa.pack(anchor="w", ipady=6)
        self.frame_mfa.grid_remove()

        self.btn_login = tk.Button(login, text="Entrar", command=self._login,
                                   bg=AZUL, fg="white", relief="flat", width=22,
                                   font=("Segoe UI", 11, "bold"), cursor="hand2")
        self.btn_login.pack(pady=(14, 6), ipady=4)
        self.lbl_login_status = tk.Label(login, text="", fg=FG_SUAVE, bg=BG,
                                         font=("Segoe UI", 9), wraplength=440,
                                         justify="center")
        self.lbl_login_status.pack(pady=(2, 0))

        self.var_inicio_windows = tk.BooleanVar(value=iniciar_com_windows_ativo())
        tk.Checkbutton(
            login, text="Iniciar automaticamente com o Windows",
            variable=self.var_inicio_windows,
            command=self._alternar_inicio_windows,
            bg=BG, fg=FG_SUAVE, selectcolor=BG_ENTRADA,
            activebackground=BG, activeforeground=FG,
            font=("Segoe UI", 9), cursor="hand2",
        ).pack(pady=(10, 0))

        self.ent_usuario.bind("<Return>", lambda e: self.ent_senha.focus_set())
        self.ent_servidor.bind("<Return>", lambda e: self.ent_usuario.focus_set())
        self.ent_senha.bind("<Return>", lambda e: self._login())
        self.ent_mfa.bind("<Return>", lambda e: self._login())

        # ---------------- janela de conversa ---------------- #
        chat = tk.Frame(root, bg=BG)
        self.frame_chat = chat
        topo = tk.Frame(chat, bg=BG)
        topo.pack(fill="x", padx=14, pady=(12, 4))
        logo_topo = self._imagem_tk(30)
        if logo_topo is not None:
            self._logo_topo = logo_topo
            tk.Label(topo, image=logo_topo, bg=BG).pack(side="left", padx=(0, 8))
        tk.Label(topo, text="Assistente IA", fg=FG, bg=BG,
                 font=("Segoe UI", 14, "bold")).pack(side="left")
        self.lbl_status = tk.Label(topo, text="Pronto", fg=FG_SUAVE, bg=BG,
                                   font=("Segoe UI", 9))
        self.lbl_status.pack(side="left", padx=10)
        tk.Button(topo, text="Trocar usuário", command=self.logout,
                  bg=CINZA, fg=FG, relief="flat", font=("Segoe UI", 9),
                  cursor="hand2").pack(side="right", padx=(6, 0))
        tk.Button(topo, text="Servidor", command=self.configurar_servidor,
                  bg=CINZA, fg=FG, relief="flat", font=("Segoe UI", 9),
                  cursor="hand2").pack(side="right", padx=(6, 0))
        tk.Button(topo, text="Nova conversa", command=self._nova_conversa,
                  bg=CINZA, fg=FG, relief="flat", font=("Segoe UI", 9),
                  cursor="hand2").pack(side="right")
        tk.Button(topo, text="Histórico", command=self._abrir_historico,
                  bg=CINZA, fg=FG, relief="flat", font=("Segoe UI", 9),
                  cursor="hand2").pack(side="right", padx=(0, 6))

        info = tk.Frame(chat, bg=BG)
        info.pack(fill="x", padx=14, pady=(0, 2))
        self.lbl_usuario = tk.Label(info, text="", fg="#c4b5fd", bg=BG,
                                    font=("Segoe UI", 9, "bold"))
        self.lbl_usuario.pack(side="left")
        self.lbl_permissoes = tk.Label(info, text="", fg=FG_SUAVE, bg=BG,
                                       font=("Segoe UI", 8))
        self.lbl_permissoes.pack(side="left", padx=10)

        opcoes = tk.Frame(chat, bg=BG)
        opcoes.pack(fill="x", padx=14, pady=(4, 4))
        self.var_ctx = tk.BooleanVar(value=True)
        self.var_web = tk.BooleanVar(value=False)
        self.var_acoes = tk.BooleanVar(value=True)
        tk.Checkbutton(opcoes, text="Usar informações internas", variable=self.var_ctx,
                       fg="#cbd5e1", bg=BG, selectcolor=BG_ENTRADA,
                       activebackground=BG, font=("Segoe UI", 9)).pack(side="left")
        tk.Checkbutton(opcoes, text="Buscar na web", variable=self.var_web,
                       fg="#cbd5e1", bg=BG, selectcolor=BG_ENTRADA,
                       activebackground=BG, font=("Segoe UI", 9)).pack(side="left", padx=(12, 0))
        self.chk_acoes = tk.Checkbutton(
            opcoes, text="Permitir ações em cards", variable=self.var_acoes,
            fg="#cbd5e1", bg=BG, selectcolor=BG_ENTRADA,
            activebackground=BG, font=("Segoe UI", 9),
        )
        self.chk_acoes.pack(side="left", padx=(12, 0))

        self.caixa = ScrolledText(chat, wrap="word", height=18, state="disabled",
                                  bg=BG_CAIXA, fg=FG, font=("Segoe UI", 10),
                                  padx=10, pady=10, insertbackground=FG,
                                  relief="flat")
        self.caixa.pack(fill="both", expand=True, padx=14, pady=4)
        self.caixa.tag_config("autor", foreground="#93c5fd",
                              font=("Segoe UI", 9, "bold"))
        self.caixa.tag_config("user", foreground=FG)
        self.caixa.tag_config("ia", foreground=FG)
        self.caixa.tag_config("erro", foreground=VERMELHO)
        self.caixa.tag_config("acao", foreground=VERDE)

        self.frame_anexos = tk.Frame(chat, bg=BG)
        self.frame_anexos.pack(fill="x", padx=14, pady=(2, 0))

        rodape = tk.Frame(chat, bg=BG)
        rodape.pack(fill="x", padx=14, pady=(6, 2))
        self.entrada = tk.Text(rodape, height=3, wrap="word", bg=BG_ENTRADA,
                               fg=FG, font=("Segoe UI", 10), padx=8, pady=6,
                               insertbackground=FG, relief="flat")
        self.entrada.pack(side="left", fill="both", expand=True)
        self.entrada.bind("<Return>", self._tecla_enter)
        self.entrada.bind("<Control-v>", self._colar_anexo)
        self.botao_anexo = tk.Button(
            rodape, text="📎", command=self._escolher_anexos,
            bg=BG_ENTRADA, fg=FG, relief="flat", width=3,
            font=("Segoe UI", 12), cursor="hand2",
        )
        self.botao_anexo.pack(side="left", padx=(8, 0), fill="y")
        self.botao = tk.Button(rodape, text="Enviar", command=self.enviar,
                               bg=AZUL, fg="white", relief="flat", width=10,
                               font=("Segoe UI", 10, "bold"), cursor="hand2")
        self.botao.pack(side="left", padx=(8, 0), fill="y")

        self.lbl_aviso = tk.Label(chat, text="", fg="#fbbf24", bg=BG,
                                  font=("Segoe UI", 8), wraplength=700,
                                  justify="left", anchor="w")
        self.lbl_aviso.pack(fill="x", padx=14, pady=(0, 0))
        tk.Label(chat, text="Enter envia · Shift+Enter quebra linha · 📎 ou Ctrl+V anexa imagem/áudio/vídeo · As ações respeitam suas permissões",
                 fg="#64748b", bg=BG, font=("Segoe UI", 8)).pack(anchor="w", padx=14, pady=(0, 8))

        self.ent_servidor.insert(0, self.servidor)
        root.after(80, self._processar_fila)
        root.mainloop()

    # -- fila de eventos ---------------------------------------------------
    def _processar_fila(self):
        # rede de segurança (roda a cada 80 ms): se a janela foi minimizada,
        # some da barra de tarefas e volta a ficar só na bandeja
        try:
            if self.root is not None and self.root.state() == "iconic":
                self.root.withdraw()
        except Exception:
            pass
        try:
            while True:
                tipo, dado = self.fila.get_nowait()
                if tipo == "mostrar":
                    if not self.pronto:
                        self.pedido_mostrar = True
                    else:
                        self._mostrar_tela()
                elif tipo == "ocultar":
                    self.root.withdraw()
                elif tipo == "init_sem_sessao":
                    self.pronto = True
                    self._mostrar_login(str(dado or ""))
                elif tipo == "init_sessao":
                    self.pronto = True
                    self._aplicar_dados(dado)
                    if self.pedido_mostrar:
                        self._mostrar_tela()
                elif tipo == "init_offline":
                    self.pronto = True
                    self._aplicar_dados(dado)
                    if self.pedido_mostrar:
                        self._mostrar_tela()
                elif tipo == "login_ok":
                    self._aplicar_login(dado)
                elif tipo == "login_erro":
                    self._login_erro(str(dado or "Falha ao entrar."))
                elif tipo == "login_mfa":
                    self._pedir_mfa(str(dado or ""))
                elif tipo == "configurar":
                    self._abrir_config_servidor()
                elif tipo == "teste_ok":
                    self._teste_ok(str(dado or ""))
                elif tipo == "teste_erro":
                    self._teste_erro(str(dado or "Falha no teste."))
                elif tipo == "logout":
                    self._fazer_logout()
                elif tipo == "sessao_expirada":
                    self._sessao_expirada()
                elif tipo == "senha_dia":
                    self._pedir_senha_dia(dado)
                elif tipo == "senha_dia_erro":
                    self._senha_dia_erro(str(dado or ""))
                elif tipo == "senha_dia_ok":
                    self._senha_dia_ok(dado)
                elif tipo == "abrir_conversa":
                    conv, forcar = (dado if isinstance(dado, tuple)
                                    else (dado, False))
                    self._retomar_conversa(conv, forcar)
                    if forcar:
                        self._fechar_historico()
                elif tipo == "historico_lista":
                    self._renderizar_historico(dado)
                elif tipo == "historico_erro":
                    self._historico_erro(str(dado or "Erro ao carregar."))
                elif tipo == "anexar":
                    self._anexar(dado[0], dado[1])
                elif tipo == "status":
                    self.lbl_status.configure(text=dado)
                elif tipo == "fim":
                    self._finalizar()
                elif tipo == "sair":
                    self.saindo = True
                    self.root.destroy()
                    return
        except queue.Empty:
            pass
        if not self.saindo:
            self.root.after(80, self._processar_fila)

    # -- minimizar vai para a bandeja --------------------------------------
    def _ao_minimizar(self, event):
        """Botão − : some da barra de tarefas e fica oculto na bandeja."""
        try:
            if event.widget is not self.root:
                return
            if self.root.state() != "iconic":
                return          # withdraw/destroy não interessam
            # espera o Tk terminar de iconificar para ocultar por completo
            self.root.after(10, self._ocultar_da_barra)
        except Exception:
            pass

    def _ocultar_da_barra(self):
        try:
            if self.root is None or not self.root.winfo_exists():
                return
            if self.root.state() == "iconic":
                self.root.withdraw()
        except Exception:
            pass

    # -- troca de telas ----------------------------------------------------
    def _mostrar_tela(self):
        if self.usuario and self.cookie:
            self._mostrar_chat()
        else:
            self._mostrar_login()

    def _mostrar_login(self, mensagem="", foco_servidor=False):
        self.frame_chat.pack_forget()
        self.frame_login.pack(fill="both", expand=True)
        if not self.ent_servidor.get().strip():
            self.ent_servidor.insert(0, self.servidor)
        self.root.deiconify()
        try:
            # volta da bandeja sempre em janela normal (nunca minimizada)
            self.root.state("normal")
        except Exception:
            pass
        self.root.lift()
        self._aplicar_icone_win32(self.root)
        try:
            self.root.attributes("-topmost", True)
            self.root.after(350, lambda: self.root.attributes("-topmost", False))
        except Exception:
            pass
        self.lbl_login_status.configure(text=mensagem or "", fg=FG_SUAVE)
        if foco_servidor:
            self.ent_servidor.focus_force()
        elif not self.ent_usuario.get().strip():
            self.ent_usuario.focus_force()
        else:
            self.ent_senha.focus_force()

    def _mostrar_chat(self):
        self.frame_login.pack_forget()
        self.frame_chat.pack(fill="both", expand=True)
        if not self.mensagens and not self.caixa.get("1.0", "end").strip():
            self._nova_conversa()
        self._atualizar_chat()
        # primeira entrada no chat: retoma a conversa mais recente salva
        if (self.tem("usar_ia") and not self.conv_retomada
                and not self.mensagens and self.cookie):
            self.conv_retomada = True
            threading.Thread(target=self._carregar_ultima_conversa,
                             daemon=True).start()
        self.root.deiconify()
        try:
            # volta da bandeja sempre em janela normal (nunca minimizada)
            self.root.state("normal")
        except Exception:
            pass
        self.root.lift()
        self._aplicar_icone_win32(self.root)
        try:
            self.root.attributes("-topmost", True)
            self.root.after(350, lambda: self.root.attributes("-topmost", False))
        except Exception:
            pass
        if self.tem("usar_ia"):
            self.entrada.focus_force()

    def _aplicar_dados(self, dado):
        dado = dado or {}
        self.usuario = str(dado.get("usuario") or "")
        self.permissoes = dict(dado.get("permissoes") or {})
        self.cookie = str(dado.get("cookie") or "")
        self.ia_info = dict(dado.get("ia") or {})
        self.aviso_servidor = str(dado.get("aviso") or "")
        if self.ia_info:
            self.var_ctx.set(bool(self.ia_info.get("ia_usar_contexto", True)))
            self.var_web.set(bool(self.ia_info.get("ia_buscar_web", False)))
        self._atualizar_titulo()

    def _aplicar_login(self, dado):
        self.login_ocupado = False
        self.btn_login.configure(state="normal", text="Entrar")
        self.btn_testar.configure(state="normal")
        self.ent_senha.delete(0, "end")
        self.ent_mfa.delete(0, "end")
        self.frame_mfa.grid_remove()
        self._aplicar_dados(dado)
        self.mensagens = []
        self._nova_conversa()
        self._mostrar_chat()

    def _sessao_expirada(self):
        _apagar_sessao()
        self.usuario = ""
        self.permissoes = {}
        self.cookie = ""
        self.ia_info = {}
        self.aviso_servidor = ""
        self.mensagens = []
        self.anexos = []
        self.conv_id = None
        self.conv_sujo = False
        self.conv_retomada = False
        self.ocupado = False
        self._renderizar_anexos()
        self._atualizar_titulo()
        self._mostrar_login("Sua sessão expirou. Entre novamente.")

    def _fazer_logout(self):
        base, cookie = self.servidor, self.cookie
        if cookie:
            threading.Thread(
                target=_logout_http, args=(base, cookie), daemon=True
            ).start()
        _apagar_sessao()
        self.usuario = ""
        self.permissoes = {}
        self.cookie = ""
        self.ia_info = {}
        self.aviso_servidor = ""
        self.mensagens = []
        self.anexos = []
        self.conv_id = None
        self.conv_sujo = False
        self.conv_retomada = False
        self.ocupado = False
        self._renderizar_anexos()
        self._limpar_caixa()
        self._atualizar_titulo()
        self.ent_usuario.delete(0, "end")
        self.ent_senha.delete(0, "end")
        self.ent_mfa.delete(0, "end")
        self.frame_mfa.grid_remove()
        self._mostrar_login("Sessão encerrada. Entre com outro usuário.")

    def _alternar_inicio_windows(self):
        ativar = bool(self.var_inicio_windows.get())
        try:
            definir_iniciar_com_windows(ativar)
            self.lbl_login_status.configure(
                text=("A IA Dry vai iniciar com o Windows." if ativar
                      else "Início automático com o Windows desativado."),
                fg=VERDE if ativar else FG_SUAVE,
            )
        except Exception as e:
            self.var_inicio_windows.set(iniciar_com_windows_ativo())
            self.lbl_login_status.configure(
                text="Não foi possível alterar o início com o Windows: " + str(e),
                fg=VERMELHO,
            )

    def _abrir_config_servidor(self):
        self._fazer_logout()
        self.lbl_login_status.configure(
            text="Altere o servidor (IP:porta) e entre novamente.", fg=FG_SUAVE
        )
        self.ent_servidor.focus_force()
        try:
            self.ent_servidor.selection_range(0, "end")
        except Exception:
            pass

    # -- teste de conexão --------------------------------------------------
    def _testar_servidor(self):
        if self.login_ocupado:
            return
        try:
            base = _normalizar_servidor(self.ent_servidor.get())
        except ValueError as e:
            self.lbl_login_status.configure(text=str(e), fg=VERMELHO)
            return
        self.ent_servidor.delete(0, "end")
        self.ent_servidor.insert(0, base)
        self.btn_testar.configure(state="disabled", text="...")
        self.lbl_login_status.configure(text="Testando " + base + "...", fg=FG_SUAVE)
        threading.Thread(target=self._rodar_teste, args=(base,), daemon=True).start()

    def _rodar_teste(self, base):
        try:
            ok, mensagem = _testar_conexao(base)
            if ok:
                _salvar_config(base)
                self.fila.put(("teste_ok", base))
            else:
                self.fila.put(("teste_erro", mensagem))
        except Exception as e:
            self.fila.put(("teste_erro", str(e)))

    def _teste_ok(self, base):
        self.btn_testar.configure(state="normal", text="Testar")
        self.lbl_login_status.configure(
            text="Conexão OK com " + base + ". Agora entre com usuário e senha.", fg=VERDE
        )
        self.ent_usuario.focus_force()

    def _teste_erro(self, mensagem):
        self.btn_testar.configure(state="normal", text="Testar")
        self.lbl_login_status.configure(text=mensagem, fg=VERMELHO)

    # -- login -------------------------------------------------------------
    def _usuario_maiusculas(self, _evento=None):
        """Mantém o campo de usuário sempre em maiúsculas (como no painel)."""
        ent = self.ent_usuario
        texto = ent.get()
        if texto == texto.upper():
            return
        pos = ent.index("insert")
        ent.delete(0, "end")
        ent.insert(0, texto.upper())
        try:
            ent.icursor(pos)
        except Exception:
            pass

    def _login(self):
        if self.login_ocupado:
            return
        usuario = self.ent_usuario.get().strip().upper()
        senha = self.ent_senha.get()
        mfa = self.ent_mfa.get().strip()
        try:
            base = _normalizar_servidor(self.ent_servidor.get())
        except ValueError as e:
            self.lbl_login_status.configure(text=str(e), fg=VERMELHO)
            return
        if not usuario or not senha:
            self.lbl_login_status.configure(text="Informe usuário e senha.", fg=VERMELHO)
            return
        self.servidor = base
        self.ent_servidor.delete(0, "end")
        self.ent_servidor.insert(0, base)
        self.login_ocupado = True
        self.btn_login.configure(state="disabled", text="Verificando...")
        self.btn_testar.configure(state="disabled")
        self.lbl_login_status.configure(
            text="Validando com o servidor " + base + "...", fg=FG_SUAVE
        )
        threading.Thread(
            target=self._verificar_login,
            args=(usuario, senha, mfa, base),
            daemon=True,
        ).start()

    def _verificar_login(self, usuario, senha, mfa, base):
        try:
            usuario_final, permissoes, cookie, info = _login_http(
                base, usuario, senha, mfa
            )
            try:
                _salvar_sessao(usuario_final, permissoes, cookie, base)
            except Exception as e:
                _log("Falha ao salvar sessão: " + repr(e))
            _salvar_config(base)
            self.fila.put(("login_ok", {
                "usuario": usuario_final, "permissoes": permissoes,
                "cookie": cookie, "ia": info, "aviso": "",
            }))
        except MfaNecessario:
            self.fila.put(("login_mfa", usuario))
        except MfaConfiguracao:
            self.fila.put((
                "login_erro",
                "Este servidor exige configurar o MFA. Abra o painel web e "
                "configure o autenticador antes de entrar.",
            ))
        except ErroServidor as e:
            self.fila.put(("login_erro", str(e)))
        except ConnectionError as e:
            self.fila.put(("login_erro", str(e)))
        except Exception as e:
            _log("Falha no login: " + repr(e))
            self.fila.put((
                "login_erro",
                "Falha inesperada ao entrar: " + str(e)[:200],
            ))

    def _login_erro(self, mensagem):
        self.login_ocupado = False
        self.btn_login.configure(state="normal", text="Entrar")
        self.btn_testar.configure(state="normal")
        self.lbl_login_status.configure(text=mensagem, fg=VERMELHO)
        if "senha" in mensagem.lower() or "usuário" in mensagem.lower():
            self.ent_senha.delete(0, "end")
            self.ent_senha.focus_force()

    def _pedir_mfa(self, usuario):
        self.login_ocupado = False
        self.btn_login.configure(state="normal", text="Entrar")
        self.btn_testar.configure(state="normal")
        self.frame_mfa.grid()
        self.lbl_login_status.configure(
            text="Digite o código do autenticador para " + usuario + ".", fg=FG_SUAVE
        )
        self.ent_mfa.focus_force()

    # -- conversa ----------------------------------------------------------
    def _limpar_caixa(self):
        self.caixa.configure(state="normal")
        self.caixa.delete("1.0", "end")
        self.caixa.configure(state="disabled")

    def _anexar(self, texto, tag="ia"):
        self.caixa.configure(state="normal")
        self.caixa.insert("end", texto, tag)
        self.caixa.configure(state="disabled")
        self.caixa.see("end")

    def _atualizar_botao(self):
        if self.ocupado:
            self.botao.configure(state="disabled", text="...")
            return
        if not self.tem("usar_ia"):
            self.botao.configure(state="disabled", text="Enviar")
            return
        self.botao.configure(state="normal", text="Enviar")

    def _atualizar_chat(self):
        self.lbl_usuario.configure(text="Usuário: " + (self.usuario or "—"))
        partes = []
        if self.tem("master"):
            partes.append("master")
        if self.tem("ver_cards"):
            partes.append("ver cards")
        if self.tem("editar_cards"):
            partes.append("editar cards")
        if self.tem("ver_historico"):
            partes.append("histórico")
        if self.tem("usar_ia"):
            partes.append("usar IA")
        self.lbl_permissoes.configure(
            text="Permissões: " + (" · ".join(partes) if partes else "nenhuma")
                 + "   |   Servidor: " + self._rotulo_servidor()
        )
        pode_editar = self.tem("editar_cards")
        self.chk_acoes.configure(
            state="normal" if pode_editar and self.tem("usar_ia") else "disabled"
        )
        if not pode_editar:
            self.var_acoes.set(False)
        avisos = []
        if self.aviso_servidor:
            avisos.append(self.aviso_servidor)
        if not self.tem("usar_ia"):
            avisos.append(
                "Sua conta não tem permissão para usar a IA. "
                "Peça a um master para liberar 'usar_ia'."
            )
        elif self.ia_info and self.ia_info.get("ia_configurada") is False:
            avisos.append(
                "A IA ainda não está configurada no servidor. "
                "Peça a um master para informar a chave Gemini."
            )
        elif not self.tem("ver_cards"):
            avisos.append(
                "Sua conta não tem permissão para ver cards; "
                "a IA não terá acesso aos cards."
            )
        if self.tem("usar_ia") and not pode_editar:
            avisos.append(
                "Sem permissão para alterar cards; as ações estão desativadas."
            )
        self.lbl_aviso.configure(text="  ".join(avisos))
        if self.ia_info.get("ia_modelo") and not self.ocupado:
            self.lbl_status.configure(text="Modelo: " + str(self.ia_info["ia_modelo"]))
        elif not self.ocupado:
            self.lbl_status.configure(text="Pronto")
        estado = "normal" if self.tem("usar_ia") and not self.ocupado else "disabled"
        self.entrada.configure(state=estado)
        self._atualizar_botao()

    def _nova_conversa(self):
        if self.ocupado:
            return
        self.mensagens = []
        self.anexos = []
        self.conv_id = None
        self.conv_sujo = False
        self._renderizar_anexos()
        self._limpar_caixa()
        self._anexar("Assistente IA\n", "autor")
        if self.tem("usar_ia"):
            self._anexar(
                "Pergunte sobre automações, cards ou qualquer assunto. "
                "Com 'Permitir ações em cards' marcado, posso criar, editar, "
                "excluir e anotar cards conforme suas permissões.\n"
                "Servidor: " + self._rotulo_servidor() + "\n\n",
                "ia",
            )
        else:
            self._anexar("Sua conta não tem permissão para usar a IA.\n\n", "erro")
        self.lbl_status.configure(text="Pronto")

    def _tecla_enter(self, event):
        if event.state & 0x0001:  # Shift+Enter
            return None
        self.enviar()
        return "break"

    # -- anexos (imagem/áudio/vídeo) ---------------------------------------
    def _renderizar_anexos(self):
        if not getattr(self, "frame_anexos", None):
            return
        try:
            for w in self.frame_anexos.winfo_children():
                w.destroy()
            if not self.anexos:
                return
            for i, a in enumerate(self.anexos):
                chip = tk.Frame(self.frame_anexos, bg=BG_ENTRADA,
                                highlightthickness=1, highlightbackground=CINZA)
                chip.pack(side="left", padx=(0, 6), pady=(0, 2))
                rot = "%s %s (%s)" % (
                    _icone_anexo(a.get("mime")),
                    a.get("nome") or "anexo",
                    _fmt_tamanho(a.get("tam")),
                )
                tk.Label(chip, text=rot, bg=BG_ENTRADA, fg=FG,
                         font=("Segoe UI", 9)).pack(side="left", padx=(8, 4), pady=3)
                tk.Button(chip, text="×", bg=BG_ENTRADA, fg=FG_SUAVE,
                          activebackground=BG_ENTRADA, relief="flat",
                          font=("Segoe UI", 10), cursor="hand2",
                          command=lambda idx=i: self._remover_anexo(idx)
                          ).pack(side="left", padx=(0, 6), pady=2)
        except Exception:
            pass

    def _remover_anexo(self, idx):
        try:
            del self.anexos[idx]
        except Exception:
            pass
        self._renderizar_anexos()

    def _escolher_anexos(self):
        if self.ocupado:
            return
        try:
            from tkinter import filedialog
            caminhos = filedialog.askopenfilenames(
                title="Selecionar anexos (imagem, áudio ou vídeo)",
                filetypes=[
                    ("Anexos", "*.png *.jpg *.jpeg *.gif *.webp *.bmp "
                              "*.mp3 *.wav *.ogg *.m4a *.aac *.flac "
                              "*.mp4 *.webm *.mov"),
                    ("Imagens", "*.png *.jpg *.jpeg *.gif *.webp *.bmp"),
                    ("Áudios", "*.mp3 *.wav *.ogg *.m4a *.aac *.flac"),
                    ("Vídeos", "*.mp4 *.webm *.mov"),
                    ("Todos os arquivos", "*.*"),
                ],
            )
        except Exception:
            return
        if caminhos:
            self._adicionar_anexos_caminhos(list(caminhos))

    def _aviso_anexo(self, texto):
        try:
            self.lbl_status.configure(text=texto[:120])
        except Exception:
            pass

    def _adicionar_anexos_caminhos(self, caminhos):
        for caminho in caminhos:
            if len(self.anexos) >= ANEXO_MAX_QTD:
                self._aviso_anexo("Máximo de %d anexos por mensagem." % ANEXO_MAX_QTD)
                break
            nome = os.path.basename(caminho)
            ext = os.path.splitext(nome)[1].lower().lstrip(".")
            mime = ANEXO_MIMES.get(ext, "")
            if not mime:
                self._aviso_anexo("Formato não suportado: " + nome)
                continue
            try:
                with open(caminho, "rb") as f:
                    dados = f.read()
            except Exception:
                self._aviso_anexo("Não foi possível ler: " + nome)
                continue
            self._anexo_guardar(nome, mime, dados)

    def _anexo_guardar(self, nome, mime, dados):
        if len(dados) > ANEXO_MAX_ARQUIVO:
            self._aviso_anexo("Arquivo grande demais (máx. 8 MB): " + str(nome))
            return False
        usado = sum(int(a.get("tam") or 0) for a in self.anexos)
        if usado + len(dados) > ANEXO_MAX_TOTAL:
            self._aviso_anexo("Total de anexos grande demais (máx. 20 MB por mensagem).")
            return False
        if len(self.anexos) >= ANEXO_MAX_QTD:
            self._aviso_anexo("Máximo de %d anexos por mensagem." % ANEXO_MAX_QTD)
            return False
        self.anexos.append({
            "nome": str(nome or "anexo")[:80],
            "mime": str(mime or "").lower(),
            "data": "data:%s;base64,%s" % (
                mime, base64.b64encode(dados).decode("ascii")),
            "tam": len(dados),
        })
        self._renderizar_anexos()
        return True

    def _colar_anexo(self, event):
        """Ctrl+V com imagem (print) ou arquivos na área de transferência."""
        try:
            from PIL import ImageGrab
            clip = ImageGrab.grabclipboard()
        except Exception:
            return None
        if clip is None:
            return None
        if isinstance(clip, list):
            caminhos = [p for p in clip if isinstance(p, str)]
            if caminhos:
                self._adicionar_anexos_caminhos(caminhos)
                return "break"
            return None
        try:
            import io
            buf = io.BytesIO()
            clip.save(buf, format="PNG")
            dados = buf.getvalue()
        except Exception:
            return None
        if self._anexo_guardar("colado.png", "image/png", dados):
            return "break"
        return None

    def _mensagens_para_ia(self):
        """Anexos completos só no último turno (evita reenviar imagens antigas)."""
        janela = self.mensagens[-12:]
        saida = []
        for i, m in enumerate(janela):
            copia = {"role": m.get("role"), "texto": m.get("texto") or ""}
            anexos = m.get("anexos") or []
            if anexos:
                cheios = [a for a in anexos if a.get("data")]
                if i == len(janela) - 1 and cheios:
                    copia["anexos"] = [
                        {"mime": a.get("mime"), "data": a.get("data"),
                         "nome": a.get("nome")}
                        for a in cheios
                    ]
                else:
                    nomes = ", ".join(str(a.get("nome") or "anexo") for a in anexos)
                    copia["texto"] = ((copia["texto"] + "\n\n")
                                      if copia["texto"] else "") + \
                        "[Anexos enviados: " + nomes + "]"
            saida.append(copia)
        return saida

    def enviar(self):
        if self.ocupado or not self.usuario or not self.cookie:
            return
        if not self.tem("usar_ia"):
            self._anexar("⚠️ Sua conta não tem permissão para usar a IA.\n", "erro")
            return
        texto = self.entrada.get("1.0", "end").strip()
        anexos_enviados = list(self.anexos)
        if not texto and not anexos_enviados:
            return
        self.entrada.delete("1.0", "end")
        msg = {"role": "user", "texto": texto}
        if anexos_enviados:
            msg["anexos"] = anexos_enviados
            self.anexos = []
            self._renderizar_anexos()
        self.mensagens.append(msg)
        self.conv_sujo = True
        self._anexar("Você\n", "autor")
        self._anexar((texto or "(somente anexo)") + "\n", "user")
        for a in anexos_enviados:
            self._anexar("📎 %s (%s)\n" % (
                a.get("nome") or "anexo", _fmt_tamanho(a.get("tam"))), "user")
        self._anexar("\nAssistente IA\n", "autor")
        self.ocupado = True
        self.aviso_servidor = ""
        self._atualizar_botao()
        self.lbl_status.configure(text="Pensando...")
        usar_ctx = bool(self.var_ctx.get())
        buscar = bool(self.var_web.get())
        usar_acoes = bool(self.var_acoes.get()) and self.tem("editar_cards") and not buscar
        dados = {
            "mensagens": self._mensagens_para_ia(),
            "usar_contexto_interno": usar_ctx,
            "buscar_web": buscar,
        }
        base, cookie = self.servidor, self.cookie
        alvo = self._consultar_agente if usar_acoes else self._consultar_stream
        threading.Thread(target=alvo, args=(dados, base, cookie), daemon=True).start()

    def _erro_texto(self, e):
        if isinstance(e, ErroServidor) and e.status == 401:
            return "Sua sessão expirou. Entre novamente."
        texto = str(e).strip()
        return texto[:400] if texto else "Erro ao consultar a IA."

    def _registrar_resposta(self, resposta):
        if resposta.strip():
            self.mensagens.append({"role": "model", "texto": resposta.strip()})
            self.mensagens = self.mensagens[-30:]
            self.conv_sujo = True

    def _consultar_stream(self, dados, base, cookie):
        resposta = ""
        try:
            resp = _http(
                base, "POST", "/api/ia/chat/stream", dados,
                cookie=cookie, timeout=300,
            )
            status = _status(resp)
            if status == 449:
                # senha do dia ausente/errada → Tela de Conexão (diálogo)
                self.fila.put(("senha_dia", ("stream", dados, base, cookie)))
                return
            if status != 200:
                corpo = _corpo(resp)
                raise ErroServidor(_mensagem_erro(status, corpo), status)
            for ev in _iterar_sse(resp):
                tipo = ev.get("tipo")
                if tipo == "meta":
                    modelo = ev.get("modelo")
                    if modelo:
                        self.fila.put(("status", "Modelo: " + str(modelo)))
                elif tipo == "delta":
                    parte = ev.get("texto") or ""
                    if parte:
                        resposta += parte
                        self.fila.put(("anexar", (parte, "ia")))
                elif tipo == "fontes":
                    fontes = ev.get("fontes") or []
                    if fontes:
                        linhas = "\n".join(
                            "- " + str(f.get("titulo") or f.get("url") or "")
                            for f in fontes[:5]
                        )
                        texto = "\n\nFontes:\n" + linhas + "\n"
                        resposta += texto
                        self.fila.put(("anexar", (texto, "autor")))
                elif tipo == "erro":
                    raise ErroServidor(
                        str(ev.get("erro") or "Falha ao consultar a IA."), 502
                    )
                elif tipo == "fim":
                    break
        except ErroServidor as e:
            if e.status == 401:
                self.fila.put(("sessao_expirada", None))
                return
            _log("Erro no chat: " + str(e))
            msg = "⚠️ " + self._erro_texto(e) + "\n"
            resposta += msg
            self.fila.put(("anexar", (msg, "erro")))
        except ConnectionError as e:
            _log("Erro de conexão no chat: " + str(e))
            msg = "⚠️ " + self._erro_texto(e) + "\n"
            resposta += msg
            self.fila.put(("anexar", (msg, "erro")))
        except Exception as e:
            _log("Erro no chat: " + repr(e))
            msg = "⚠️ " + self._erro_texto(e) + "\n"
            resposta += msg
            self.fila.put(("anexar", (msg, "erro")))
        finally:
            self._registrar_resposta(resposta)
            self.fila.put(("fim", None))

    def _consultar_agente(self, dados, base, cookie):
        resposta = ""
        try:
            self.fila.put(("status", "Executando com permissão de ações..."))
            resp = _http(
                base, "POST", "/api/ia/agente",
                {
                    "mensagens": dados.get("mensagens") or [],
                    "usar_contexto_interno": dados.get("usar_contexto_interno", True),
                },
                cookie=cookie, timeout=300,
            )
            status = _status(resp)
            corpo = _corpo(resp)
            if status == 401:
                self.fila.put(("sessao_expirada", None))
                return
            if status == 449:
                # senha do dia ausente/errada → Tela de Conexão (diálogo)
                self.fila.put(("senha_dia", ("agente", dados, base, cookie)))
                return
            if status != 200:
                raise ErroServidor(_mensagem_erro(status, corpo), status)
            resultado = _json_de(corpo)
            modelo = resultado.get("modelo")
            if modelo:
                self.fila.put(("status", "Modelo: " + str(modelo)))
            texto = resultado.get("resposta") or ""
            if texto:
                resposta += texto
                self.fila.put(("anexar", (texto + "\n", "ia")))
            acoes = resultado.get("acoes") or []
            if acoes:
                linhas = []
                for a in acoes:
                    ferramenta = a.get("ferramenta") or "ação"
                    res = a.get("resultado") or {}
                    if res.get("ok"):
                        detalhe = res.get("mensagem") or res.get("titulo") or "concluído"
                        linhas.append("• " + ferramenta + ": " + str(detalhe))
                    else:
                        linhas.append(
                            "• " + ferramenta + ": "
                            + str(res.get("erro") or "falhou")
                        )
                resumo = "\nAções executadas:\n" + "\n".join(linhas) + "\n"
                resposta += resumo
                self.fila.put(("anexar", (resumo, "acao")))
        except ErroServidor as e:
            if e.status == 401:
                self.fila.put(("sessao_expirada", None))
                return
            _log("Erro no agente: " + str(e))
            msg = "⚠️ " + self._erro_texto(e) + "\n"
            resposta += msg
            self.fila.put(("anexar", (msg, "erro")))
        except ConnectionError as e:
            _log("Erro de conexão no agente: " + str(e))
            msg = "⚠️ " + self._erro_texto(e) + "\n"
            resposta += msg
            self.fila.put(("anexar", (msg, "erro")))
        except Exception as e:
            _log("Erro no agente: " + repr(e))
            msg = "⚠️ " + self._erro_texto(e) + "\n"
            resposta += msg
            self.fila.put(("anexar", (msg, "erro")))
        finally:
            self._registrar_resposta(resposta)
            self.fila.put(("fim", None))

    # -- senha do dia do banco (Tela de Conexão) --------------------------
    def _pedir_senha_dia(self, retry=None):
        """Abre o diálogo modal da senha do dia (resposta do servidor449)."""
        import tkinter as tk   # import local: em _loop() o tk é escopo local
        try:
            dlg = getattr(self, "dlg_senha", None)
            if dlg is not None and dlg.winfo_exists():
                dlg.lift()
                dlg.focus_force()
                return
        except Exception:
            pass
        dlg = tk.Toplevel(self.root)
        self.dlg_senha = dlg
        dlg.title("Senha do dia — banco de dados")
        dlg.configure(bg=BG)
        dlg.resizable(False, False)
        dlg.transient(self.root)
        try:
            dlg.grab_set()
        except Exception:
            pass
        tk.Label(dlg, text="🔌 Tela de Conexão", bg=BG, fg=FG,
                 font=("Segoe UI", 12, "bold")).pack(padx=20, pady=(16, 2))
        tk.Label(dlg,
                 text=("A IA precisa consultar o banco de dados.\n"
                       "Digite a senha de hoje — ela vale só até o fim do dia:"),
                 bg=BG, fg=FG_SUAVE, justify="left",
                 font=("Segoe UI", 9)).pack(padx=20, pady=6, anchor="w")
        ent = tk.Entry(dlg, width=32, show="*", bg=BG_ENTRADA, fg=FG,
                       insertbackground=FG, relief="flat",
                       font=("Segoe UI", 11))
        ent.pack(padx=20, pady=6, ipady=7)
        lbl_erro = tk.Label(dlg, text="", bg=BG, fg=VERMELHO, wraplength=340,
                            justify="left", font=("Segoe UI", 9))
        lbl_erro.pack(padx=20, pady=(2, 0), anchor="w")
        self._senha_lbl_erro = lbl_erro
        barra = tk.Frame(dlg, bg=BG)
        barra.pack(padx=20, pady=14, fill="x")
        def cancelar():
            try:
                dlg.grab_release()
            except Exception:
                pass
            try:
                dlg.destroy()
            except Exception:
                pass
            self.dlg_senha = None
            self._senha_btn = None
            self._anexar("Consulta suspensa — a senha do dia não foi informada.\n",
                         "autor")
        btnCancelar = tk.Button(barra, text="Cancelar", command=cancelar,
                                bg=BG_ENTRADA, fg=FG_SUAVE, relief="flat",
                                font=("Segoe UI", 9), cursor="hand2")
        btnCancelar.pack(side="right", padx=(8, 0), ipadx=10, ipady=4)
        def salvar():
            senha = ent.get() or ""
            if not senha.strip():
                lbl_erro.configure(text="Digite a senha do dia.")
                return
            if getattr(self, "_senha_testando", False):
                return
            self._senha_testando = True
            btnSalvar.config(state="disabled")
            lbl_erro.configure(text="")
            threading.Thread(target=self._testar_senha_dia,
                             args=(senha.strip(), retry), daemon=True).start()
        btnSalvar = tk.Button(barra, text="Salvar e testar", command=salvar,
                              bg=AZUL, fg="white", relief="flat",
                              font=("Segoe UI", 10, "bold"), cursor="hand2")
        btnSalvar.pack(side="right", ipadx=12, ipady=4)
        self._senha_btn = btnSalvar
        ent.bind("<Return>", lambda e: salvar())
        dlg.protocol("WM_DELETE_WINDOW", cancelar)
        ent.focus_force()

    def _testar_senha_dia(self, senha, retry):
        """Testa a senha contra o banco real (thread separada)."""
        try:
            resp = _http(self.servidor, "POST", "/api/db/senha", {"senha": senha},
                         cookie=self.cookie, timeout=25)
            status = _status(resp)
            corpo = _corpo(resp)
            if status == 200:
                self.fila.put(("senha_dia_ok", (senha, retry)))
                return
            self.fila.put(("senha_dia_erro",
                           _mensagem_erro(status, corpo) or "Senha recusada."))
        except ConnectionError as e:
            self.fila.put(("senha_dia_erro", str(e)))
        except Exception as e:
            self.fila.put(("senha_dia_erro",
                           "Falha ao testar a senha: " + str(e)[:200]))

    def _senha_dia_erro(self, mensagem):
        self._senha_testando = False
        btn = getattr(self, "_senha_btn", None)
        try:
            if btn is not None:
                btn.config(state="normal")
        except Exception:
            pass
        lbl = getattr(self, "_senha_lbl_erro", None)
        try:
            if lbl is not None:
                lbl.configure(text=mensagem)
        except Exception:
            pass

    def _senha_dia_ok(self, dado):
        """Senha aceita: fecha o diálogo e retoma a consulta automaticamente."""
        self._senha_testando = False
        retry = None
        if isinstance(dado, tuple):
            retry = dado[1]
        try:
            dlg = getattr(self, "dlg_senha", None)
            if dlg is not None and dlg.winfo_exists():
                dlg.grab_release()
                dlg.destroy()
        except Exception:
            pass
        self.dlg_senha = None
        self._senha_btn = None
        self._senha_lbl_erro = None
        self._anexar("Senha do dia salva. Retomando a consulta ao banco...\n", "autor")
        if retry:
            tipo, dados, base, cookie = retry
            alvo = self._consultar_stream if tipo == "stream" else self._consultar_agente
            threading.Thread(target=alvo, args=(dados, base, cookie),
                             daemon=True).start()

    # -- histórico de conversas (compartilhado com o painel) ---------------
    def _salvar_conversa(self):
        """Grava a conversa atual no servidor (mesmo histórico do painel)."""
        try:
            if not (self.usuario and self.cookie and self.mensagens):
                return
            leve = []
            for m in self.mensagens[-30:]:
                if not isinstance(m, dict):
                    continue
                item = {"role": "model" if m.get("role") == "model" else "user",
                        "texto": str(m.get("texto") or "")}
                if not item["texto"].strip() and not m.get("anexos"):
                    continue
                fontes = m.get("fontes")
                if isinstance(fontes, list) and fontes:
                    item["fontes"] = fontes[:10]
                anexos = m.get("anexos")
                if isinstance(anexos, list) and anexos:
                    item["anexos"] = [{"mime": a.get("mime"),
                                       "nome": a.get("nome"),
                                       "tam": a.get("tam")}
                                      for a in anexos[:6]
                                      if isinstance(a, dict)]
                leve.append(item)
            if not leve:
                return
            resp = _http(self.servidor, "POST", "/api/ia/conversas",
                         {"id": self.conv_id, "mensagens": leve},
                         cookie=self.cookie, timeout=25)
            if _status(resp) == 200:
                dados = _json_de(_corpo(resp))
                if dados.get("id"):
                    self.conv_id = str(dados["id"])
        except Exception as e:
            _log("Falha ao salvar conversa: " + str(e)[:150])

    def _carregar_ultima_conversa(self):
        """Retoma automaticamente a conversa mais recente do usuário."""
        try:
            resp = _http(self.servidor, "GET", "/api/ia/conversas", None,
                         cookie=self.cookie, timeout=20)
            if _status(resp) != 200:
                return
            lista = _json_de(_corpo(resp)).get("conversas") or []
            if not lista:
                return
            cid = str(lista[0].get("id") or "")
            if not cid:
                return
            resp2 = _http(self.servidor, "GET",
                          "/api/ia/conversas/" + cid, None,
                          cookie=self.cookie, timeout=20)
            if _status(resp2) != 200:
                return
            conv = _json_de(_corpo(resp2))
            if conv.get("mensagens"):
                self.fila.put(("abrir_conversa", (conv, False)))
        except Exception as e:
            _log("Falha ao retomar conversa: " + str(e)[:150])

    def _retomar_conversa(self, conv, forcar=False):
        """Carrega uma conversa salva na caixa (continuar de onde parou)."""
        try:
            if self.ocupado or not isinstance(conv, dict):
                return
            mensagens = [m for m in (conv.get("mensagens") or [])
                         if isinstance(m, dict)]
            if not mensagens:
                return
            if not forcar and self.mensagens:
                return      # usuário já começou outra conversa nesta sessão
            self.mensagens = mensagens[-30:]
            self.conv_id = str(conv.get("id") or "") or None
            self.conv_sujo = False
            self._limpar_caixa()
            self._anexar("Assistente IA\n", "autor")
            self._anexar("Conversa retomada do histórico — "
                         "continue de onde parou.\n\n", "ia")
            for m in self.mensagens:
                texto = str(m.get("texto") or "")
                if m.get("role") == "user":
                    self._anexar("Você\n", "autor")
                    self._anexar((texto or "(anexo)") + "\n", "user")
                    for a in (m.get("anexos") or []):
                        if isinstance(a, dict):
                            self._anexar("📎 %s\n" %
                                         (a.get("nome") or "anexo"), "user")
                    self._anexar("\n", "user")
                    self._anexar("Assistente IA\n", "autor")
                else:
                    self._anexar((texto or "...") + "\n\n", "ia")
            self.lbl_status.configure(text="Conversa anterior carregada")
        except Exception as e:
            _log("Falha ao montar a conversa: " + str(e)[:150])

    def _abrir_historico(self):
        """Diálogo com a lista de conversas anteriores do usuário."""
        if self.ocupado or not self.cookie:
            return
        try:
            dlg = getattr(self, "dlg_hist", None)
            if dlg is not None and dlg.winfo_exists():
                dlg.lift()
                dlg.focus_force()
                return
        except Exception:
            pass
        dlg = tk.Toplevel(self.root)
        self.dlg_hist = dlg
        dlg.title("Histórico de conversas")
        dlg.configure(bg=BG)
        dlg.geometry("470x380")
        dlg.minsize(380, 260)
        dlg.transient(self.root)
        try:
            dlg.grab_set()
        except Exception:
            pass
        topo = tk.Frame(dlg, bg=BG)
        topo.pack(fill="x", padx=14, pady=(12, 6))
        tk.Label(topo, text="🕘 Conversas anteriores", bg=BG, fg=FG,
                 font=("Segoe UI", 12, "bold")).pack(side="left")
        tk.Button(topo, text="Fechar", command=self._fechar_historico,
                  bg=CINZA, fg=FG, relief="flat", font=("Segoe UI", 9),
                  cursor="hand2").pack(side="right", ipadx=8, ipady=3)
        corpo = tk.Frame(dlg, bg=BG)
        corpo.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        self.hist_corpo = corpo
        tk.Label(corpo, text="Carregando...", bg=BG, fg=FG_SUAVE,
                 font=("Segoe UI", 9)).pack(anchor="w")
        dlg.protocol("WM_DELETE_WINDOW", self._fechar_historico)
        threading.Thread(target=self._carregar_lista_historico,
                         daemon=True).start()

    def _fechar_historico(self):
        try:
            dlg = getattr(self, "dlg_hist", None)
            if dlg is not None and dlg.winfo_exists():
                dlg.grab_release()
                dlg.destroy()
        except Exception:
            pass
        self.dlg_hist = None
        self.hist_corpo = None

    def _hist_base(self):
        corpo = getattr(self, "hist_corpo", None)
        if corpo is None:
            return None
        try:
            if not corpo.winfo_exists():
                return None
            for w in corpo.winfo_children():
                w.destroy()
            return corpo
        except Exception:
            return None

    def _historico_erro(self, mensagem):
        corpo = self._hist_base()
        if corpo is None:
            return
        tk.Label(corpo, text="⚠ " + str(mensagem)[:200], bg=BG, fg=VERMELHO,
                 font=("Segoe UI", 9), wraplength=420,
                 justify="left").pack(anchor="w")

    def _carregar_lista_historico(self):
        try:
            resp = _http(self.servidor, "GET", "/api/ia/conversas", None,
                         cookie=self.cookie, timeout=20)
            status = _status(resp)
            if status != 200:
                self.fila.put(("historico_erro",
                               _mensagem_erro(status, _corpo(resp))
                               or "Erro ao carregar."))
                return
            dados = _json_de(_corpo(resp))
            self.fila.put(("historico_lista", dados.get("conversas") or []))
        except Exception as e:
            self.fila.put(("historico_erro",
                           "Falha ao carregar o histórico: " + str(e)[:150]))

    def _renderizar_historico(self, lista):
        corpo = self._hist_base()
        if corpo is None:
            return
        if not lista:
            tk.Label(corpo, text="Nenhuma conversa anterior salva.",
                     bg=BG, fg=FG_SUAVE, font=("Segoe UI", 9)).pack(anchor="w")
            return
        for c in lista[:40]:
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or "")
            titulo = str(c.get("titulo") or "Sem título")
            data = str(c.get("atualizado_em") or "")[:16]
            qtd = c.get("qtd") or 0
            row = tk.Frame(corpo, bg=BG_ENTRADA)
            row.pack(fill="x", pady=2)
            rot = "💬 %s\n   %s • %s msgs" % (titulo[:70], data, qtd)
            tk.Button(row, text=rot, anchor="w", justify="left",
                      bg=BG_ENTRADA, fg=FG, activebackground="#243447",
                      relief="flat", font=("Segoe UI", 9), cursor="hand2",
                      command=lambda cid=cid: self._abrir_conversa(cid)
                      ).pack(side="left", fill="x", expand=True,
                             padx=(6, 2), pady=5)
            tk.Button(row, text="✎", bg=BG_ENTRADA, fg=FG_SUAVE,
                      activebackground="#243447", relief="flat",
                      font=("Segoe UI", 10), cursor="hand2",
                      command=lambda cid=cid, t=titulo:
                          self._renomear_conversa(cid, t)
                      ).pack(side="right", padx=(0, 2), pady=5)
            tk.Button(row, text="×", bg=BG_ENTRADA, fg=VERMELHO,
                      activebackground="#243447", relief="flat",
                      font=("Segoe UI", 11), cursor="hand2",
                      command=lambda cid=cid: self._excluir_conversa(cid)
                      ).pack(side="right", padx=(0, 4), pady=5)

    def _renomear_conversa(self, cid, titulo_atual):
        """Pede um novo título e grava no servidor (histórico compartilhado)."""
        try:
            from tkinter import simpledialog as _sd
            novo = _sd.askstring("Renomear conversa", "Novo título:",
                                 initialvalue=str(titulo_atual or ""),
                                 parent=self.root)
        except Exception:
            novo = None
        if novo is None:
            return
        novo = novo.strip()[:120]
        if not novo:
            return
        threading.Thread(target=self._enviar_novo_titulo,
                         args=(cid, novo), daemon=True).start()

    def _enviar_novo_titulo(self, cid, novo):
        try:
            resp = _http(self.servidor, "POST", "/api/ia/conversas",
                         {"id": cid, "titulo": novo},
                         cookie=self.cookie, timeout=20)
            if _status(resp) == 200:
                threading.Thread(target=self._carregar_lista_historico,
                                 daemon=True).start()
            else:
                self.fila.put(("historico_erro",
                               _mensagem_erro(_status(resp), _corpo(resp))
                               or "Não foi possível renomear."))
        except Exception as e:
            self.fila.put(("historico_erro",
                           "Falha ao renomear: " + str(e)[:150]))

    def _abrir_conversa(self, cid):
        """Busca a conversa escolhida no Histórico (thread separada)."""
        threading.Thread(target=self._buscar_conversa, args=(cid,),
                         daemon=True).start()

    def _buscar_conversa(self, cid):
        try:
            resp = _http(self.servidor, "GET",
                         "/api/ia/conversas/" + str(cid), None,
                         cookie=self.cookie, timeout=20)
            status = _status(resp)
            if status != 200:
                self.fila.put(("historico_erro",
                               _mensagem_erro(status, _corpo(resp))
                               or "Conversa não encontrada."))
                return
            conv = _json_de(_corpo(resp))
            if conv.get("mensagens"):
                self.fila.put(("abrir_conversa", (conv, True)))
            else:
                self.fila.put(("historico_erro",
                               "Conversa vazia."))
        except Exception as e:
            self.fila.put(("historico_erro",
                           "Falha ao abrir a conversa: " + str(e)[:150]))

    def _excluir_conversa(self, cid):
        threading.Thread(target=self._apagar_conversa, args=(cid,),
                         daemon=True).start()

    def _apagar_conversa(self, cid):
        try:
            resp = _http(self.servidor, "DELETE",
                         "/api/ia/conversas/" + str(cid), None,
                         cookie=self.cookie, timeout=20)
            if _status(resp) == 200:
                if self.conv_id == cid:
                    self.conv_id = None
                threading.Thread(target=self._carregar_lista_historico,
                                 daemon=True).start()
            else:
                self.fila.put(("historico_erro",
                               "Não foi possível excluir a conversa."))
        except Exception as e:
            self.fila.put(("historico_erro",
                           "Falha ao excluir: " + str(e)[:150]))

    def _finalizar(self):
        self.ocupado = False
        self._atualizar_botao()
        # grava a conversa no servidor (histórico compartilhado com o painel)
        if getattr(self, "conv_sujo", False) and self.cookie and self.mensagens:
            self.conv_sujo = False
            threading.Thread(target=self._salvar_conversa, daemon=True).start()
        if self.ia_info.get("ia_modelo"):
            self.lbl_status.configure(text="Modelo: " + str(self.ia_info["ia_modelo"]))
        else:
            self.lbl_status.configure(text="Pronto")
        # não rouba o foco se a Tela de Conexão (senha do dia) estiver aberta
        dlg = getattr(self, "dlg_senha", None)
        try:
            dialogo_aberto = dlg is not None and dlg.winfo_exists()
        except Exception:
            dialogo_aberto = False
        if self.tem("usar_ia") and not dialogo_aberto:
            self.entrada.focus_force()
        self.caixa.see("end")


# ---------------------------------------------------------------------------
# Bandeja
# ---------------------------------------------------------------------------
LOGO_FILE = BASE / "Imagens" / "DRY IA Logo IA.png"
ICO_FILE = BASE / "Imagens" / "DRY IA Logo IA.ico"


def _carregar_logo(caminho, tamanho=64):
    """Carrega o logo em PNG. Retorna None se o arquivo não existir."""
    try:
        from PIL import Image

        img = Image.open(caminho).convert("RGBA")
        if img.size != (tamanho, tamanho):
            img = img.resize((tamanho, tamanho), Image.LANCZOS)
        return img
    except Exception:
        return None


def _criar_imagem():
    logo = _carregar_logo(LOGO_FILE)
    if logo is not None:
        return logo

    # Fallback: desenha o ícone caso o arquivo do logo não esteja disponível.
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle(
        [4, 4, 59, 59], radius=14, fill=(30, 41, 59, 255),
        outline=(139, 92, 246, 255), width=2,
    )
    try:
        font = ImageFont.truetype("segoeui.ttf", 22)
    except Exception:
        font = ImageFont.load_default()
    d.text((13, 19), "IA", fill=(196, 181, 253, 255), font=font)
    return img


def main():
    if _instancia_ja_aberta():
        _log("IA Dry já está em execução; nova instância ignorada.")
        return

    # Identidade própria na barra de tarefas (evita agrupar com o Python).
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Dry.IADry.App")
    except Exception:
        pass

    _log_para_arquivo()
    app = IADryApp()

    import pystray

    def _sair(icon, item):
        app.sair()
        try:
            icon.stop()
        except Exception:
            pass

    menu = pystray.Menu(
        pystray.MenuItem("Perguntar à IA", lambda icon, item: app.mostrar(), default=True),
        pystray.MenuItem("Configurar servidor...", lambda icon, item: app.configurar_servidor()),
        pystray.MenuItem("Trocar usuário (logout)", lambda icon, item: app.logout()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Sair", _sair),
    )
    icon = pystray.Icon(
        "ia-dry", _criar_imagem(),
        "IA Dry - clique para perguntar", menu,
    )
    app.tray_icon = icon
    try:
        icon.run()
    finally:
        try:
            app.ocultar()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        _log("Falha fatal: " + repr(e))
        _mensagem("Não foi possível iniciar o IA Dry:\n\n" + str(e)[:400])
