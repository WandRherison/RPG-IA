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
    state = {"srv": None}

    def status(t):
        root.after(0, msg.set, t)

    def boot():
        ensure_ollama(status)
        if up(GAME_URL + "/api/models"):
            status("O jogo já estava aberto. Pode fechar esta janela.")
            open_game()
            return
        status("Iniciando o servidor do jogo…")
        import server  # noqa: E402  (importado aqui para a janela aparecer antes)
        try:
            srv = server.make_server()
        except OSError:
            root.after(0, lambda: messagebox.showerror("RPG Local", f"A porta {PORT} está ocupada por outro programa."))
            return
        state["srv"] = srv
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        status(f"Jogo rodando em {GAME_URL}\nSaves em {server.DATA}\nFeche esta janela para encerrar.")
        open_game()

    threading.Thread(target=boot, daemon=True).start()
    root.mainloop()
    if state["srv"]:
        state["srv"].shutdown()


if __name__ == "__main__":
    main()
