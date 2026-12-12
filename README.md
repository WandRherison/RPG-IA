# RPG de IA local

RPG de texto em português que roda no seu PC: o código guarda as regras (ficha, dados, vida, inventário, missões, mapa) e uma IA local (Ollama) só interpreta o que você escreve e narra o resultado.

## Como rodar
1. Instale o [Ollama](https://ollama.com) e baixe um modelo: `ollama pull llama3.1:8b`
2. Instale o Python 3.10 ou mais novo.
3. Dê dois cliques em `iniciar.bat` (ou rode `python server.py`). O jogo abre em http://127.0.0.1:8765

Os saves ficam em `saves/` e as chaves (Fish Audio etc.) em `config.json`. Os dois ficam fora do repositório.
