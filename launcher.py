"""Lançador do RPG Local: liga o Ollama se precisar, sobe o servidor do jogo e abre o navegador.

Vira o RPG-IA.exe (PyInstaller). Uma janelinha fica aberta enquanto o jogo roda; fechá-la encerra o servidor.
"""
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

import tkinter as tk
from tkinter import messagebox

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
PORT = int(os.environ.get("RPG_PORT", "8765"))
GAME_URL = f"http://127.0.0.1:{PORT}"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW


def open_game(url=GAME_URL):
    if not os.environ.get("RPG_NO_BROWSER"):
        webbrowser.open(url)


def up(url, timeout=1.5):
    try:
        with urllib.request.urlopen(url, timeout=timeout):
            return True
    except Exception:
        return False


def find_ollama():
    cands = [shutil.which("ollama"),
             os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Ollama", "ollama.exe"),
             os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Ollama", "ollama.exe")]
    return next((c for c in cands if c and os.path.isfile(c)), None)


def ensure_ollama(status):
    if up(OLLAMA_URL + "/api/tags"):
        return True
    exe = find_ollama()
    if not exe:
        if messagebox.askyesno(
                "RPG Local: falta o Ollama",
                "O RPG usa o Ollama para rodar a IA no seu PC, e ele não foi encontrado.\n\n"
                "1. Baixe e instale em https://ollama.com/download\n"
                "2. Abra um terminal e rode:  ollama pull llama3.1:8b\n"
                "3. Abra o RPG de novo.\n\nAbrir a página de download agora?"):
            webbrowser.open("https://ollama.com/download")
        return False
    status("Ligando o Ollama…")
    subprocess.Popen([exe, "serve"], creationflags=NO_WINDOW,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    for _ in range(40):
        if up(OLLAMA_URL + "/api/tags"):
            return True
        time.sleep(0.5)
    messagebox.showwarning("RPG Local", "O Ollama não respondeu. O jogo vai abrir, mas a IA pode falhar até ele ligar.")
    return True


DATA = os.environ.get("RPG_DATA") or os.path.join(os.path.expanduser("~"), "Documents", "RPG-IA")
LOG = os.path.join(DATA, "servidor.log")


def find_python():
    """Python do PC (o mesmo do iniciar.bat). Com ele o jogo roda igual ao modo .bat, com voz offline (Whisper)."""
    cands = []
    for n in ("pythonw", "python", "py"):
        w = shutil.which(n)
        if w and "WindowsApps" not in w:  # ignora o atalho da Microsoft Store, que não é um Python de verdade
            cands.append(w)
    for c in cands:
        try:
            r = subprocess.run([c, "-c", "import sys, ssl; print(sys.version_info[0])"], capture_output=True,
                               text=True, timeout=15, creationflags=NO_WINDOW)
            if r.returncode == 0 and r.stdout.strip() == "3":
                return c
        except Exception:
            pass
    return None


def has_whisper(py):
    try:
        return subprocess.run([py, "-c", "import faster_whisper"], capture_output=True, timeout=60,
                              creationflags=NO_WINDOW).returncode == 0
    except Exception:
        return False


def start_external(py):
    """Sobe o server.py (que vem dentro do .exe) com o Python do PC. Devolve o processo, ou None se não subiu."""
    here = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, RPG_DATA=DATA, RPG_NO_BROWSER="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    os.makedirs(DATA, exist_ok=True)
    log = open(LOG, "a", encoding="utf-8")
    p = subprocess.Popen([py, os.path.join(here, "server.py")], cwd=here, env=env, creationflags=NO_WINDOW,
                         stdout=log, stderr=log, stdin=subprocess.DEVNULL)
    for _ in range(60):
        if up(GAME_URL + "/api/models"):
            return p
        if p.poll() is not None:
            return None
        time.sleep(0.5)
    p.terminate()
    return None


def main():
    root = tk.Tk()
    root.title("RPG Local")
    root.geometry("360x150")
    root.resizable(False, False)
    try:
        root.iconbitmap(os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "rpg.ico"))
    except Exception:
        pass
    root.configure(bg="#17130f")
    msg = tk.StringVar(value="Preparando…")
    tk.Label(root, text="⚔ RPG Local", font=("Georgia", 16, "bold"), fg="#e0ad55", bg="#17130f").pack(pady=(14, 4))
    tk.Label(root, textvariable=msg, fg="#cbbfae", bg="#17130f", wraplength=330).pack()
    bar = tk.Frame(root, bg="#17130f")
    bar.pack(pady=10)
    tk.Button(bar, text="Abrir o jogo", command=lambda: open_game()).pack(side="left", padx=6)
    tk.Button(bar, text="Sair", command=root.destroy).pack(side="left", padx=6)
    state = {"srv": None, "proc": None}

    def status(t):
        root.after(0, msg.set, t)

    def boot():
        ensure_ollama(status)
        if up(GAME_URL + "/api/models"):
            status("O jogo já estava aberto. Pode fechar esta janela.")
            open_game()
            return
        status("Iniciando o servidor do jogo…")
        py = find_python()
        if py:
            proc = start_external(py)
            if proc:
                state["proc"] = proc
                voz = "ativa" if has_whisper(py) else "não instalada (rode instalar-voz.bat)"
                status(f"Jogo rodando em {GAME_URL}\nVoz offline (Whisper): {voz}\nFeche esta janela para encerrar.")
                open_game()
                return
        # sem Python no PC: roda o servidor embutido (tudo funciona, menos a voz offline/Whisper)
        try:
            os.makedirs(DATA, exist_ok=True)
            sys.stdout = sys.stderr = open(LOG, "a", encoding="utf-8", buffering=1)
        except Exception:
            pass
        import server  # noqa: E402  (importado aqui para a janela aparecer antes)
        try:
            srv = server.make_server()
        except OSError:
            root.after(0, lambda: messagebox.showerror("RPG Local", f"A porta {PORT} está ocupada por outro programa."))
            return
        state["srv"] = srv
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        status(f"Jogo rodando em {GAME_URL}\nSaves em {server.DATA}\nVoz offline (Whisper) precisa do Python no PC.\nFeche esta janela para encerrar.")
        open_game()

    threading.Thread(target=boot, daemon=True).start()
    root.mainloop()
    if state["srv"]:
        state["srv"].shutdown()
    if state["proc"] and state["proc"].poll() is None:
        state["proc"].terminate()


if __name__ == "__main__":
    main()
