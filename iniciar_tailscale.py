import subprocess, time, webbrowser, sys, os

BASE = os.path.dirname(os.path.abspath(__file__))
TAILSCALE = r"C:\Program Files\Tailscale\tailscale.exe"

# Inicia o servidor local em nova janela de console (logs de requisicao)
srv = subprocess.Popen([sys.executable, "servidor.py"], cwd=BASE, creationflags=subprocess.CREATE_NEW_CONSOLE)
time.sleep(3)

# Obtem IP da tailnet
ip = None
try:
    out = subprocess.check_output([TAILSCALE, "ip", "-4"], text=True, timeout=10).strip()
    ip = out.splitlines()[0].strip() if out else None
except Exception:
    ip = None

url = f"http://{ip}:8765" if ip else "http://127.0.0.1:8765"
print("URL Tailscale:", url)
webbrowser.open(url)

try:
    srv.wait()
except KeyboardInterrupt:
    pass
finally:
    try:
        srv.terminate()
    except Exception:
        pass
