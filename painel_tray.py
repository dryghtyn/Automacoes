"""Inicia o servidor do painel e mantém um ícone na bandeja do Windows.

Executado por iniciar_painel.bat através do pythonw.exe, portanto sem janela
de console. Clique esquerdo abre o painel no navegador; o botão direito abre
o menu com pasta do servidor, reinício e saída.

A automação de perguntas à IA fica separada, em automacoes/IA Dry (ia_dry.py),
com bandeja, login e permissões próprias.
"""
import ctypes
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

BASE = Path(__file__).resolve().parent
os.chdir(str(BASE))
URL = "http://127.0.0.1:8765"
LOG_FILE = BASE / "Log" / "painel_servidor.log"
MUTEX_NAME = "Local\\PainelAutomacoesTray"

_httpd = None
_log_handle = None
_mutex_handle = None
_servidor = None


def _log_para_arquivo():
    """pythonw não tem console: manda prints e tracebacks para um log."""
    global _log_handle
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        _log_handle = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        _log_handle.write(
            "\n===== Painel iniciado em "
            + time.strftime("%d/%m/%Y %H:%M:%S")
            + " =====\n"
        )
        sys.stdout = _log_handle
        sys.stderr = _log_handle
    except Exception:
        pass


def _mensagem(texto, titulo="Painel de Automações", erro=True):
    flags = 0x10 if erro else 0x40
    try:
        ctypes.windll.user32.MessageBoxW(None, texto, titulo, flags)
    except Exception:
        pass


def _instancia_ja_aberta():
    """Cria um mutex nomeado para impedir duas bandejas ao mesmo tempo."""
    global _mutex_handle
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        _mutex_handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        return kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return False


def _painel_respondendo(timeout=2):
    try:
        req = urllib.request.Request(URL + "/login", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status in (200, 302)
    except Exception:
        return False


def _porta_em_uso(port=8765):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def iniciar_servidor():
    global _httpd, _servidor
    import servidor  # importa depois de redirecionar o log

    try:
        # garante nomes de usuário em maiúsculas (cache local e GitHub)
        servidor._migrar_usuarios_maiusculas()
    except Exception as e:
        print(f"[auth] Migração de usuários: {e}")

    _servidor = servidor
    _httpd = servidor.ThreadingHTTPServer((servidor.HOST, servidor.PORT), servidor.Handler)
    threading.Thread(target=_httpd.serve_forever, daemon=True).start()
    try:
        servidor.iniciar_preaquecimento_ia()
    except Exception:
        pass


def parar_servidor():
    global _httpd
    if _httpd is not None:
        try:
            _httpd.shutdown()
        except Exception:
            pass
        try:
            _httpd.server_close()
        except Exception:
            pass
        _httpd = None


def _abrir_navegador():
    if os.environ.get("PANEL_NO_BROWSER") == "1":
        return
    webbrowser.open(URL)


def abrir_painel(icon=None, item=None):
    webbrowser.open(URL)


def abrir_pasta(icon=None, item=None):
    try:
        os.startfile(str(BASE))
    except Exception:
        pass


def reiniciar_servidor(icon=None, item=None):
    parar_servidor()
    time.sleep(0.3)
    try:
        iniciar_servidor()
    except Exception as e:
        _mensagem("Não foi possível reiniciar o servidor:\n\n" + str(e))


def sair(icon=None, item=None):
    parar_servidor()
    if icon is not None:
        icon.stop()


LOGO_FILE = BASE / "Imagens" / "DRY IA Logo.png"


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
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle(
        [4, 4, 59, 59], radius=14, fill=(15, 23, 42, 255), outline=(51, 65, 85, 255), width=2
    )
    # "play": painel/automações em execução
    d.polygon([(25, 19), (25, 45), (47, 32)], fill=(59, 130, 246, 255))
    return img


def main():
    if _instancia_ja_aberta():
        # Já existe uma bandeja rodando: só abre o painel no navegador.
        _abrir_navegador()
        return

    _log_para_arquivo()

    # Identidade própria na barra de tarefas: evita o Windows agrupar este
    # ícone da bandeja com o da IA Dry (que também é Python). Sem isso, ao
    # arrumar a ordem um ícone "levava" o outro junto.
    try:
        import ctypes
        _f = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        _f.argtypes = [ctypes.c_wchar_p]
        _f.restype = ctypes.HRESULT
        _f("Dry.Painel.App")
    except Exception:
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "Dry.Painel.App")
        except Exception:
            pass

    if _porta_em_uso(8765):
        if _painel_respondendo():
            webbrowser.open(URL)
            return
        _mensagem(
            "A porta 8765 já está em uso por outro programa.\n\n"
            "Se o painel estiver rodando no Docker, execute:\n"
            "    docker stop painel-automacoes\n\n"
            "Depois abra o iniciar_painel.bat novamente."
        )
        return

    try:
        iniciar_servidor()
    except Exception as e:
        _mensagem("Não foi possível iniciar o servidor:\n\n" + str(e))
        return

    import pystray

    menu = pystray.Menu(
        pystray.MenuItem("Abrir painel", abrir_painel, default=True),
        pystray.MenuItem("Abrir pasta do servidor", abrir_pasta),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Reiniciar servidor", reiniciar_servidor),
        pystray.MenuItem("Sair", sair),
    )
    icon = pystray.Icon(
        "painel-automacoes",
        _criar_imagem(),
        "Painel de Automações - clique: abrir painel | botão direito: menu",
        menu,
    )

    threading.Timer(0.8, _abrir_navegador).start()
    try:
        icon.run()
    finally:
        parar_servidor()


if __name__ == "__main__":
    main()
