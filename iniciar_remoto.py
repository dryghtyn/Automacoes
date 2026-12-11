import subprocess, time, webbrowser, urllib.request, json, sys, os, re

BASE = os.path.dirname(os.path.abspath(__file__))
CLOUDFLARED = r"C:\Program Files (x86)\cloudflared\cloudflared.exe"
if not os.path.exists(CLOUDFLARED):
    # fallback: tenta PATH
    CLOUDFLARED = "cloudflared"

# Inicia o servidor local em nova janela de console (logs de requisicao)
srv = subprocess.Popen([sys.executable, "servidor.py"], cwd=BASE, creationflags=subprocess.CREATE_NEW_CONSOLE)
time.sleep(3)

# Inicia o cloudflared quick tunnel, capturando a URL publica
cf = subprocess.Popen(
    [CLOUDFLARED, "tunnel", "--url", "http://localhost:8765"],
    cwd=BASE,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    bufsize=1,
)

url = None
deadline = time.time() + 30
for line in cf.stdout:
    m = re.search(r"https://[a-zA-Z0-9\-]+\.trycloudflare\.com", line)
    if m:
        url = m.group(0)
        break
    if time.time() > deadline:
        break

if url:
    print("URL publica (Cloudflare):", url)
    webbrowser.open(url)
else:
    print("Nao foi possivel obter a URL do Cloudflare Tunnel. Verifique a janela do servidor.")

try:
    srv.wait()
except KeyboardInterrupt:
    pass
finally:
    for p in (srv, cf):
        try:
            p.terminate()
        except Exception:
            pass
