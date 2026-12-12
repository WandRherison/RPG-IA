#!/usr/bin/env python3
"""RPG de texto com IA local (Ollama). Só biblioteca padrão do Python.

Ideia central: o MODELO só narra. O ESTADO do mundo (ficha, inventário, local,
NPCs, missões, fatos), os dados e a vida ficam no CÓDIGO e são injetados no
prompt de forma compacta a cada turno.
"""
import copy
import json
import os
import random
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# BASE: onde estão os arquivos do programa (index.html). DATA: onde ficam saves e config.json.
# Rodando pelo .exe instalado, o programa fica em Arquivos de Programas e os dados em Documentos\RPG-IA.
BASE = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("RPG_DATA") or (os.path.join(os.path.expanduser("~"), "Documents", "RPG-IA")
                                      if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__)))
os.makedirs(DATA, exist_ok=True)
SAVES = os.path.join(DATA, "saves")
os.makedirs(SAVES, exist_ok=True)

OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
NUM_CTX = int(os.environ.get("RPG_NUM_CTX", "4096"))
PORT = int(os.environ.get("RPG_PORT", "8765"))
KEEP_TURNS = 4  # turnos recentes enviados na íntegra; os anteriores viram resumo

ATTRS = {"forca": "Força", "agilidade": "Agilidade", "mente": "Mente", "carisma": "Carisma"}
DIFFS = {"facil": 6, "media": 8, "dificil": 10, "extrema": 12}
LOCK = threading.Lock()


# ----------------------------------------------------------------- utilitários
def norm(s):
    s = unicodedata.normalize("NFD", str(s)).encode("ascii", "ignore").decode()
    return s.lower().strip()


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def as_list(v):
    if isinstance(v, str):
        return [v] if v.strip() else []
    if isinstance(v, list):
        return [x.strip() for x in v if isinstance(x, str) and x.strip()]
    return []


def item_list(v):
    """Lista de itens; aceita lista ou texto 'a, b, c' (modelos pequenos misturam)."""
    out = []
    for x in as_list(v):
        out += [p.strip(" .;") for p in re.split(r"[,;\n]", x) if p.strip(" .;")]
    return out


def has_item(st, name):
    n = norm(name)
    nw = words(name, 4)
    return any(n in norm(x) or norm(x) in n or (nw & words(x, 4)) for x in st["inventory"])


def attr_key(s):
    n = norm(s)
    for k in ATTRS:
        if n.startswith(k[:4]):
            return k
    return None


def words(s, minlen=4):
    return {w for w in re.findall(r"\w+", norm(s)) if len(w) >= minlen}


# ----------------------------------------------------------------- Ollama
def llm_stream(model, messages, fmt=None, num_predict=700, temperature=0.8):
    body = {
        "model": model,
        "messages": messages,
        "stream": True,
        "keep_alive": "30m",
        "options": {
            "num_ctx": NUM_CTX,
            "temperature": temperature,
            "num_predict": num_predict,
            "repeat_penalty": 1.1,
        },
    }
    if fmt:
        body["format"] = fmt
    req = urllib.request.Request(
        OLLAMA + "/api/chat", json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=900) as r:
        for line in r:
            if not line.strip():
                continue
            d = json.loads(line)
            if d.get("error"):
                raise RuntimeError(d["error"])
            t = d.get("message", {}).get("content", "")
            if t:
                yield t
            if d.get("done"):
                break


def llm(model, messages, **kw):
    return "".join(llm_stream(model, messages, **kw))


SCHEMA_OK = [True]  # Ollama antigo (< 0.5) não aceita schema: cai para "json" simples


def llm_json(model, messages, retries=1, schema=None, **kw):
    for _ in range(retries + 1):
        fmt = schema if (schema and SCHEMA_OK[0]) else "json"
        try:
            txt = llm(model, messages, fmt=fmt, temperature=0.4, **kw)
        except urllib.error.HTTPError:
            if fmt == "json":
                raise
            SCHEMA_OK[0] = False
            txt = llm(model, messages, fmt="json", temperature=0.4, **kw)
        try:
            d = json.loads(txt)
            if isinstance(d, dict):
                return d
        except Exception:
            m = re.search(r"\{.*\}", txt, re.S)
            if m:
                try:
                    return json.loads(m.group(0))
                except Exception:
                    pass
    return None


def list_models():
    with urllib.request.urlopen(OLLAMA + "/api/tags", timeout=5) as r:
        return [m["name"] for m in json.load(r).get("models", [])]


# ----------------------------------------------------------------- persistência
def path_of(cid):
    if not re.fullmatch(r"[a-z0-9\-]+", cid or ""):
        raise ValueError("id inválido")
    return os.path.join(SAVES, cid + ".json")


def load(cid):
    with open(path_of(cid), encoding="utf-8") as f:
        return upgrade(json.load(f))


def upgrade(st):
    """Saves antigos continuam abrindo: campos novos ganham valores padrão."""
    c = st.setdefault("character", {})
    c.setdefault("level", 1)
    c.setdefault("xp", 0)
    c.setdefault("points", 0)
    eq = c.setdefault("equip", {})
    eq.setdefault("arma", None)
    eq.setdefault("armadura", None)
    for q in st.setdefault("quests", []):
        q.setdefault("status", "concluida" if q.get("done") else "ativa")
        q.setdefault("steps", [])
        q["done"] = q["status"] != "ativa"
    st.setdefault("faccoes", {})
    st.setdefault("inimigos", {})
    if not isinstance(st.get("combate"), dict):
        st["combate"] = {"ativo": False}
    if not isinstance(st.get("journal"), dict):
        caps = [{"n": 1, "titulo": "Até aqui", "texto": st["summary"], "de": 0, "ate": st.get("summarized", 0),
                 "local": ""}] if st.get("summary") else []
        st["journal"] = {"capitulos": caps, "relacoes": [], "promessas": [], "pistas": [],
                         "upto": st.get("summarized", 0) if caps else 0}
    return st


def save(st):
    p = path_of(st["id"])
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(p + ".tmp", p)


def public(st):
    d = {k: v for k, v in st.items() if k != "_undo"}
    d["can_undo"] = bool(st.get("_undo"))
    d["scene"] = (cached_scene(st) or auto_scene(st, provisional=True)) if st.get("id") else None
    d["present"] = present_npcs(st)
    return d


def plain(st):
    return {k: copy.deepcopy(v) for k, v in st.items() if k != "_undo"}


# ----------------------------------------------------------------- criação
DRAFT_SCHEMA = {  # formato travado: o modelo não se perde gerando JSON quebrado (e não precisa repetir)
    "type": "object",
    "properties": {
        "titulo": {"type": "string"},
        "biblia": {"type": "array", "minItems": 6, "maxItems": 8, "items": {"type": "string"}},
        "local_inicial": {"type": "object", "properties": {"nome": {"type": "string"}, "descricao": {"type": "string"}},
                          "required": ["nome", "descricao"]},
        "cena_inicial": {"type": "string"},
        "npcs": {"type": "array", "maxItems": 4, "items": {
            "type": "object",
            "properties": {"nome": {"type": "string"}, "descricao": {"type": "string"},
                           "atitude": {"type": "string", "enum": ["amistoso", "neutro", "hostil"]},
                           "genero": {"type": "string", "enum": ["feminino", "masculino"]}},
            "required": ["nome", "descricao", "atitude", "genero"]}},
        "inventario": {"type": "array", "maxItems": 8, "items": {"type": "string"}},
    },
    "required": ["titulo", "biblia", "local_inicial", "cena_inicial", "npcs", "inventario"],
}


def make_draft(ctx, char, model):
    sys_msg = (
        "Você cria mundos para RPG de texto em português do Brasil. "
        "Responda APENAS com um objeto JSON válido, sem comentários."
    )
    user = f"""CONTEXTO DO MUNDO (onde a aventura acontece): {ctx}

PERSONAGEM DO JOGADOR: {char['name']} — {char['concept']}
PASSADO SECRETO DO PERSONAGEM (SÓ o jogador sabe; NINGUÉM neste mundo sabe): {char.get('secret') or 'nenhum'}
PODER ESPECIAL: {char.get('power') or 'nenhum'}
PONTO DE PARTIDA PEDIDO PELO JOGADOR: {char.get('start') or 'o personagem acaba de chegar ao mundo'}

REGRAS DA CRIAÇÃO:
- A bíblia e os NPCs descrevem SÓ o mundo. NUNCA mencione o passado secreto do jogador na bíblia, nos NPCs ou na cena inicial como algo conhecido.
- Nenhum NPC conhece o jogador nem sabe de onde ele veio. Para o mundo, ele é um completo desconhecido.
- A cena inicial é só o ponto exato de partida (ambiente, o que o jogador vê e sente), sem diálogos e sem NPCs que o conheçam.
- Não crie missão: a história começa com o jogador livre para explorar.
- O inventário é o que o personagem realmente carrega no momento da partida, coerente com o conceito e o passado dele.

Formato JSON:
{{
 "titulo": "título curto da campanha",
 "biblia": ["de 6 a 8 regras curtas e ESTRITAS do MUNDO, uma por item (tom, tecnologia, como a magia funciona, o que é impossível, perigos, facções)"],
 "local_inicial": {{"nome": "nome do local", "descricao": "duas frases"}},
 "cena_inicial": "2 a 3 frases: o ponto exato de partida e o que o jogador percebe ao redor",
 "npcs": [{{"nome": "", "descricao": "uma frase", "atitude": "amistoso|neutro|hostil", "genero": "feminino|masculino"}}],
 "inventario": ["itens que o personagem carrega ao chegar"]
}}
Inclua exatamente 3 NPCs, habitantes do mundo que o jogador ainda NÃO conhece."""
    d = llm_json(model, [{"role": "system", "content": sys_msg}, {"role": "user", "content": user}],
                 retries=1, num_predict=900, schema=DRAFT_SCHEMA)
    if not d:
        raise RuntimeError("O modelo não devolveu um mundo válido. Tente novamente.")
    bib = d.get("biblia", "")
    if isinstance(bib, list):
        bib = "\n".join("- " + str(x).lstrip("- ") for x in bib)
    loc = d.get("local_inicial") if isinstance(d.get("local_inicial"), dict) else {}
    npcs = []
    for n in d.get("npcs", []) if isinstance(d.get("npcs"), list) else []:
        if isinstance(n, dict) and n.get("nome"):
            npcs.append({"nome": str(n["nome"])[:40], "descricao": str(n.get("descricao", ""))[:200],
                         "atitude": n.get("atitude") if n.get("atitude") in ("amistoso", "neutro", "hostil") else "neutro",
                         "genero": n.get("genero") if n.get("genero") in ("feminino", "masculino")
                         else guess_gender(n["nome"], n.get("descricao", ""))})
    return {
        "title": str(d.get("titulo") or "Nova campanha")[:60],
        "bible": str(bib).strip(),
        "location": {"name": str(loc.get("nome", "Local desconhecido"))[:60],
                     "desc": str(loc.get("descricao", ""))[:300]},
        "npcs": npcs[:5],
        "inventory": item_list(d.get("inventario"))[:8],
        "opening": str(d.get("cena_inicial", ""))[:500],
        "quest": "",
    }


def build_state(body):
    ch = body["character"]
    attrs = {k: int(clamp(int(ch.get("attrs", {}).get(k, 1)), 0, 3)) for k in ATTRS}
    dr = body["draft"]
    cid = re.sub(r"[^a-z0-9]+", "-", norm(dr.get("title", "campanha"))).strip("-")[:30] or "campanha"
    cid += "-" + time.strftime("%y%m%d%H%M%S")
    st = {
        "id": cid,
        "title": dr.get("title", "Campanha"),
        "context": body.get("context", ""),
        "bible": dr.get("bible", ""),
        "character": {"name": ch["name"], "concept": ch.get("concept", ""), "attrs": attrs,
                      "power": ch.get("power", ""), "hp": 10, "hp_max": 10,
                      "aparencia": str(ch.get("aparencia", ""))[:400],
                      "genero": ch.get("genero") if ch.get("genero") in ("feminino", "masculino") else ""},
        "secret": ch.get("secret", ""),
        "opening": dr.get("opening", ""),
        "gold": 10,
        "inventory": item_list(dr.get("inventory")),
        "location": dr.get("location") or {"name": "Início", "desc": ""},
        "places": {},
        "npcs": {},
        "quests": [{"text": dr["quest"], "done": False}] if dr.get("quest") else [],
        "facts": [],
        "summary": "",
        "summarized": 0,
        "over": False,
        "turn": 0,
        "log": [],
        "_undo": [],
    }
    upgrade(st)
    for n in dr.get("npcs", []):
        st["npcs"][n["nome"]] = {"desc": n.get("descricao", ""), "attitude": n.get("atitude", "neutro"),
                                 "genero": n.get("genero") if n.get("genero") in ("feminino", "masculino")
                                 else guess_gender(n["nome"], n.get("descricao", "")),
                                 "location": "", "met": False}
    return st


# ----------------------------------------------------------------- prompt
NARRATOR = """Você é o Mestre de Jogo de um RPG de texto solo, em português do Brasil.
REGRAS INVIOLÁVEIS:
- Narre em segunda pessoa ("você"), de 1 a 3 parágrafos curtos, com cenas vivas e concretas.
- NUNCA decida ações, falas, pensamentos ou sentimentos do personagem do jogador.
- Respeite o RESULTADO MECÂNICO fornecido: sucesso é sucesso, falha é falha, parcial é sucesso com um custo ou complicação. Nunca contradiga os dados nem altere a vida do jogador por conta própria.
- Respeite a BÍBLIA DO MUNDO e os FATOS: nada que as regras do mundo proíbem pode acontecer.
- O jogador só possui o que está no INVENTÁRIO. Se tentar usar algo que não tem, narre que não tem.
- O PASSADO SECRETO do jogador (se houver) é conhecido só por ele. NENHUM NPC sabe de onde ele veio nem o que ele fez, a menos que o jogador conte em cena. Trate-o como um desconhecido.
- O PODER ESPECIAL só funciona como descrito e conforme o RESULTADO MECÂNICO: em falha ou sucesso parcial o efeito sai defeituoso, instável ou custa algo ao jogador.
- Não repita cenas anteriores. Mantenha NPCs consistentes com sua descrição e atitude.
- Quando um NPC falar, ponha a fala numa linha própria, no formato: Nome: “fala”. Use o nome do NPC (ou uma descrição curta, como Guarda, se o nome não for conhecido). O jogador não fala pelo narrador.
- Termine deixando a situação aberta para a próxima ação do jogador, sem listar opções numeradas."""


def brief(st):
    c = st["character"]
    quests = []
    for q in st["quests"]:
        if q.get("status", "ativa") == "ativa":
            nxt = next((x["text"] for x in q.get("steps", []) if not x.get("done")), "")
            quests.append(q["text"] + (f" (próxima etapa: {nxt})" if nxt else ""))
    eq = c.get("equip") or {}
    gear = ", ".join(f"{lbl}: {eq[k]['nome']}" for k, lbl in (("arma", "arma"), ("armadura", "proteção")) if eq.get(k))
    return (
        f"PERSONAGEM: {c['name']} — {c['concept']} (nível {c.get('level', 1)})\n"
        "Atributos: " + ", ".join(f"{ATTRS[k]} {v}" for k, v in c["attrs"].items()) + "\n"
        + (f"Poder especial: {c['power']}\n" if c.get("power") else "")
        + f"Vida: {c['hp']}/{c['hp_max']} | Ouro: {st['gold']}\n"
        "Inventário: " + (", ".join(st["inventory"]) or "vazio") + "\n"
        + (f"Equipado: {gear}\n" if gear else "")
        + f"Local atual: {st['location']['name']} — {st['location']['desc']}\n"
        "Missões ativas: " + ("; ".join(quests) or "nenhuma")
        + "".join(f"\nEm combate: {n} (vida {f['hp']}/{f['hp_max']}, ameaça {f.get('ameaca', 'medio')})"
                  for n, f in (st.get("inimigos") or {}).items() if not f.get("derrotado"))
    )


def scene_block(st, text):
    t = norm(text)
    full, others = [], []
    for name, n in st["npcs"].items():
        here = n.get("met") and norm(n.get("location", "")) == norm(st["location"]["name"])
        hit = any(w in t for w in words(name, 3)) or here
        (full if hit else others).append((name, n))
    out = []
    if full:
        out.append("NPCs relevantes agora:\n" + "\n".join(
            f"- {n}: {d.get('desc','')} (atitude: {d.get('attitude','neutro')})" for n, d in full))
    if others:
        met = [n for n, d in others if d.get("met", True)]
        unmet = [n for n, d in others if not d.get("met", True)]
        if met:
            out.append("Outros NPCs que o jogador já conhece: " + ", ".join(met))
        if unmet:
            out.append("Habitantes do mundo que o jogador AINDA NÃO CONHECE (não os faça aparecer sem motivo, "
                       "e eles não conhecem o jogador): " + ", ".join(unmet))
    places = [(p, d) for p, d in st["places"].items() if any(w in t for w in words(p, 3))]
    if places:
        out.append("Lugares mencionados:\n" + "\n".join(f"- {p}: {d}" for p, d in places))
    facts = st["facts"][-8:]
    tw = words(text, 5)
    facts += [f for f in st["facts"][:-8] if words(f, 5) & tw][:6]
    if facts:
        out.append("FATOS ESTABELECIDOS:\n" + "\n".join("- " + f for f in facts))
    return "\n".join(out)


def narrator_messages(st, action, mech, opening):
    last = st["log"][-1]["gm"] if st["log"] else ""
    sysmsg = (
        NARRATOR
        + "\n\n=== BÍBLIA DO MUNDO ===\n" + st["bible"]
        + (("\n\n=== PASSADO SECRETO DO JOGADOR (só ele sabe; nenhum NPC sabe) ===\n" + st["secret"]) if st.get("secret") else "")
        + "\n\n=== ESTADO ATUAL (verdade absoluta) ===\n" + brief(st)
        + ("\n\n" + scene_block(st, action + " " + last + " " + st["location"]["name"]))
        + ("\n\n=== RESUMO DO QUE JÁ ACONTECEU ===\n" + st["summary"] if st["summary"] else "")
        + (("\n\n=== MEMÓRIA DA CAMPANHA (diário) ===\n" + memory_block(st)) if memory_block(st) else "")
    )
    msgs = [{"role": "system", "content": sysmsg}]
    for t in st["log"][st["summarized"]:]:
        msgs.append({"role": "user", "content": "Ação do jogador: " + t["action"] + (("\n" + t["mech"]) if t.get("mech") else "")})
        msgs.append({"role": "assistant", "content": t["gm"]})
    if opening:
        final = ("Comece a aventura EXATAMENTE neste ponto: " + (st.get("opening") or "o jogador acaba de chegar ao local") +
                 "\nO jogador acabou de chegar; ninguém o conhece nem sabe de onde veio. Descreva apenas o ambiente, "
                 "as sensações e o que ele percebe, em 2 a 3 parágrafos curtos. NÃO coloque NPCs que o conheçam, "
                 "NÃO revele nem mencione o passado dele, NÃO dê missões. Termine no momento em que o jogador pode agir.")
    else:
        final = "Ação do jogador: " + action + (("\n" + mech) if mech else "")
    msgs.append({"role": "user", "content": final})
    return msgs


# ----------------------------------------------------------------- regras
# Testes pedidos pelo jogador ("Faço um teste de Percepção…"): perícia → atributo
SKILLS = {"percepcao": "mente", "investigacao": "mente", "conhecimento": "mente", "magia": "mente", "intuicao": "mente",
          "sabedoria": "mente", "mente": "mente", "inteligencia": "mente", "vontade": "mente",
          "furtividade": "agilidade", "acrobacia": "agilidade", "esquiva": "agilidade", "reflexos": "agilidade",
          "pontaria": "agilidade", "agilidade": "agilidade", "destreza": "agilidade", "prestidigitacao": "agilidade",
          "atletismo": "forca", "forca": "forca", "resistencia": "forca", "vigor": "forca", "constituicao": "forca",
          "luta": "forca", "persuasao": "carisma", "intimidacao": "carisma", "enganacao": "carisma",
          "carisma": "carisma", "diplomacia": "carisma", "atuacao": "carisma", "seducao": "carisma"}
# Rede de segurança: verbos que quase sempre pedem dado, caso o modelo diga "sem teste"
RISKY = [(r"\b(ataco|golpeio|acerto|esfaqueio|disparo|atiro|corto|chuto|soco|investo contra|avanco contra|luto)\b", "forca", True),
         (r"\b(escalo|salto|pulo|me escondo|esgueiro|furto|roubo|arrombo|desarmo|desvio|esquivo|fujo|corro)\b", "agilidade", True),
         (r"\b(persuado|convenco|intimido|minto|engano|seduzo|barganho|negocio)\b", "carisma", False),
         (r"\b(decifro|investigo|procuro armadilhas|examino|identifico)\b", "mente", False)]
THREAT_HP = {"fraco": 4, "medio": 8, "forte": 14, "chefe": 24}


XP_THREAT = {"fraco": 2, "medio": 4, "forte": 8, "chefe": 20}
XP_QUEST = 10
ATTR_MAX = 5
HEAVY = ("espada longa", "montante", "machado", "martelo", "alabarda", "lanca", "arco longo", "besta", "katana",
         "rifle", "fuzil", "pistola", "mangual", "maca")
MAGIC = ("encantad", "magic", "runic", "rúnic", "lendari", "sagrad", "elfic", "abencoad", "amaldicoad", "mitic")
ARMOR = [(("placa", "armadura completa", "couraca", "armadura pesada"), 3),
         (("malha", "cota", "escamas", "brigantina", "armadura"), 2),
         (("couro", "gibao", "acolchoad", "escudo", "manto", "capa", "elmo"), 1)]


def gear_bonus(slot, name):
    """O código decide o bônus pelo nome do item: arma soma no dano, armadura reduz o dano recebido."""
    n = norm(name)
    magic = 1 if any(norm(w) in n for w in MAGIC) else 0
    if slot == "arma":
        return min(3, (2 if any(w in n for w in HEAVY) else 1) + magic)
    base = next((b for ws, b in ARMOR if any(w in n for w in ws)), 1)
    return min(4, base + magic)


def xp_next(level):
    return 10 * level


def gain_xp(st, n, why):
    c = st["character"]
    if n <= 0:
        return []
    c["xp"] = c.get("xp", 0) + n
    out = [f"✨ +{n} XP ({why})"]
    while c["xp"] >= xp_next(c.get("level", 1)):
        c["xp"] -= xp_next(c["level"])
        c["level"] += 1
        c["points"] = c.get("points", 0) + 1
        c["hp_max"] += 2
        c["hp"] = min(c["hp_max"], c["hp"] + 2)
        out.append(f"⭐ Nível {c['level']}! +1 ponto de atributo e +2 de vida máxima")
    return out


def rep_label(v):
    return ("odiado" if v <= -60 else "hostil" if v <= -20 else "neutro" if v < 20 else "amigo" if v < 60 else "aliado")


def memory_block(st):
    """Versão curta do diário para o narrador (o contexto do modelo é pequeno: 4096 tokens)."""
    j = st.get("journal") or {}
    out = []
    if j.get("promessas"):
        out.append("Promessas e dívidas: " + "; ".join(j["promessas"][:4]))
    if j.get("pistas"):
        out.append("Pistas e segredos em aberto: " + "; ".join(j["pistas"][:4]))
    if j.get("relacoes"):
        out.append("Relações: " + "; ".join(f"{r['nome']} ({r['relacao']})" for r in j["relacoes"][:5]))
    fac = st.get("faccoes") or {}
    if fac:
        top = sorted(fac.items(), key=lambda kv: -abs(kv[1].get("rep", 0)))[:5]
        out.append("Reputação do jogador com facções: " + "; ".join(f"{n} {rep_label(f.get('rep', 0))} ({f.get('rep', 0):+d})"
                                                                      for n, f in top))
    return "\n".join(out)


def forced_test(action):
    """'teste de percepção' (ou o botão 🎲) obriga o dado, mesmo que a IA ache desnecessário."""
    m = re.search(r"\bteste de ([a-zà-ú]+)", norm(action))
    if not m:
        return None
    w = m.group(1)
    return next((a for k, a in SKILLS.items() if w.startswith(k[:6])), "mente"), w


def adjudicate(st, action, model):
    sysmsg = (
        "Você é o árbitro de regras de um RPG. Decida se a ação do jogador exige um teste de dados. "
        "Se a ação usa o PODER ESPECIAL do personagem, exija teste de Mente (dificuldade pela complexidade do que "
        "será criado/feito: simples=facil, útil=media, poderoso=dificil, absurdo=extrema) com risco_de_dano true (esgotamento). "
        "Só exija teste se houver risco real, incerteza ou oposição (lutar, escalar, furtar, persuadir alguém relutante, "
        "decifrar algo difícil). Conversar, olhar, andar, perguntar ou agir sem risco NÃO exige teste.\n"
        'Responda só JSON: {"teste": true|false, "atributo": "forca|agilidade|mente|carisma", '
        '"dificuldade": "facil|media|dificil|extrema", "risco_de_dano": true|false, "motivo": "curto", '
        '"ataque": true|false, "alvo": null ou "nome de quem o jogador ataca", '
        '"ameaca": "fraco|medio|forte|chefe", '
        '"item_usado": null ou "nome do objeto/arma/equipamento que o jogador diz JÁ ESTAR carregando e usar"}\n'
        '"ataque" é true quando o jogador tenta ferir alguém (golpe, tiro, magia ofensiva); "ameaca" é o quão '
        'perigoso esse alvo é (um bandido comum=fraco, um guerreiro treinado=medio, uma fera grande=forte, '
        'o vilão ou um monstro lendário=chefe).\n'
        'Em item_usado, só coloque objetos que o jogador afirma possuir (ex.: "uso minha espada"); '
        'não coloque objetos que ele apenas encontra na cena.\n\n'
        + brief(st)
    )
    d = llm_json(model, [{"role": "system", "content": sysmsg}, {"role": "user", "content": action}],
                 retries=0, num_predict=160) or {}
    yes = lambda v: v in (True, "true", "sim")
    item = d.get("item_usado")
    item = item.strip() if isinstance(item, str) and norm(item) not in ("", "null", "nenhum", "none") else None
    a = attr_key(d.get("atributo", ""))
    dc = DIFFS.get(norm(d.get("dificuldade", "media")), 8)
    harm, why = yes(d.get("risco_de_dano")), str(d.get("motivo", ""))[:80]
    forced = forced_test(action)
    if forced:  # o jogador pediu o teste: o código manda, a IA só sugere a dificuldade
        a, why = forced[0], why or f"teste de {forced[1]} pedido pelo jogador"
    elif not yes(d.get("teste")) or not a:
        n = norm(action)
        hit = next(((at, h) for rx, at, h in RISKY if re.search(rx, n)), None)
        if not hit:
            return None, item
        a, harm, dc, why = a or hit[0], hit[1], 8, why or "ação arriscada"
    chk = {"attr": a, "dc": dc, "harm": harm, "why": why}
    alvo = d.get("alvo")
    attack = re.search(RISKY[0][0], norm(action)) or (yes(d.get("ataque")) and not forced)
    if attack and isinstance(alvo, str) \
            and norm(alvo) not in ("", "null", "nenhum", "none"):
        chk["alvo"] = alvo.strip()[:40]
        chk["ameaca"] = norm(d.get("ameaca", "")) if norm(d.get("ameaca", "")) in THREAT_HP else "medio"
    return chk, item


def roll(st, chk):
    d1, d2 = random.randint(1, 6), random.randint(1, 6)
    mod = st["character"]["attrs"][chk["attr"]]
    total = d1 + d2 + mod
    if d1 == d2 == 6:
        out = "sucesso crítico"
    elif d1 == d2 == 1:
        out = "falha crítica"
    elif total >= chk["dc"]:
        out = "sucesso"
    elif total >= chk["dc"] - 2:
        out = "parcial"
    else:
        out = "falha"
    dmg, armor = 0, 0
    if chk["harm"]:
        if out == "falha":
            dmg = random.randint(1, 6)
        elif out == "falha crítica":
            dmg = random.randint(1, 6) + random.randint(1, 6)
        elif out == "parcial":
            dmg = random.randint(1, 3)
    eq = st["character"].get("equip") or {}
    if dmg and chk["attr"] in ("forca", "agilidade") and eq.get("armadura"):
        armor = min(dmg - 1, eq["armadura"].get("bonus", 1))  # a armadura reduz, mas sempre passa 1
        dmg -= armor
    res = {"attr": ATTRS[chk["attr"]], "d": [d1, d2], "mod": mod, "total": total, "dc": chk["dc"],
           "outcome": out, "damage": dmg, "why": chk["why"], "alvo_tentado": bool(chk.get("alvo")), "armor": armor}
    if chk.get("alvo") and out != "falha" and out != "falha crítica":
        # dado de dano: 1d6 (2d6 no crítico; metade no parcial) contra a vida do alvo, guardada no estado
        dd = [random.randint(1, 6)] + ([random.randint(1, 6)] if out == "sucesso crítico" else [])
        wb = ((eq.get("arma") or {}).get("bonus", 0) if chk.get("arma", True) else 0) + chk.get("extra", 0)
        amount = (sum(dd) + wb) if out != "parcial" else max(1, (sum(dd) + wb) // 2)
        key = ensure_foe(st, chk["alvo"], chk.get("ameaca", "medio"))
        f = st["inimigos"][key]
        f["hp"] = max(0, f["hp"] - amount)
        res["hit"] = {"alvo": key, "d": dd, "dano": amount, "hp": f["hp"], "hp_max": f["hp_max"], "arma": wb,
                      "ameaca": f.get("ameaca", "medio")}
        if f["hp"] == 0:
            f["derrotado"] = True
    return res


# ----------------------------------------------------------------- combate por turnos
# O código decide tudo (iniciativa, acertos, dano, ordem); a IA só narra a rodada a partir dos resultados.
FOE_STATS = {"fraco": {"defesa": 7, "ataque": 0, "dados": 1, "bonus": -1},
             "medio": {"defesa": 8, "ataque": 1, "dados": 1, "bonus": 0},
             "forte": {"defesa": 9, "ataque": 2, "dados": 1, "bonus": 2},
             "chefe": {"defesa": 10, "ataque": 3, "dados": 2, "bonus": 1}}
RANGED = ("arco", "besta", "pistola", "rifle", "fuzil", "funda", "arremess", "dardo", "adaga de arremesso")
HEALS = ("pocao", "cura", "elixir", "bandagem", "erva", "curativo", "tonico", "remedio", "kit medico", "antidoto")


def d6():
    return random.randint(1, 6)


def ensure_foe(st, name, threat="medio"):
    foes = st.setdefault("inimigos", {})
    threat = threat if threat in THREAT_HP else "medio"
    key = next((k for k in foes if norm(k) == norm(name) or words(k, 3) & words(name, 3)), None)
    if not key:
        key = next((n for n in st.get("npcs", {}) if words(n, 3) & words(name, 3)), str(name).strip()[:40])
        hp = THREAT_HP[threat]
        foes[key] = {"hp": hp, "hp_max": hp, "ameaca": threat}
    f = foes[key]
    for k, v in FOE_STATS.get(f.get("ameaca", "medio"), FOE_STATS["medio"]).items():
        f.setdefault(k, v)
    return key


def alive(st):
    return [k for k, f in (st.get("inimigos") or {}).items() if not f.get("derrotado") and f.get("hp", 0) > 0]


def player_def(st):
    c = st["character"]
    return 7 + c["attrs"].get("agilidade", 0) + (3 if (st.get("combate") or {}).get("defendendo") else 0)


def start_combat(st):
    """Iniciativa: 2d6 + Agilidade contra 2d6 + ataque do inimigo mais rápido."""
    c = st["character"]
    foes = alive(st)
    for k in foes:
        ensure_foe(st, k, st["inimigos"][k].get("ameaca", "medio"))
    d = [d6(), d6()]
    mine = sum(d) + c["attrs"].get("agilidade", 0)
    theirs = {k: d6() + d6() + st["inimigos"][k].get("ataque", 0) for k in foes}
    best = max(theirs.values()) if theirs else 0
    first = mine >= best
    st["combate"] = {"ativo": True, "rodada": 1, "jogador_primeiro": first, "defendendo": False,
                     "iniciativa": dict(sorted({"Você": mine, **theirs}.items(), key=lambda kv: -kv[1]))}
    return {"kind": "iniciativa", "attr": "Iniciativa", "d": d, "mod": c["attrs"].get("agilidade", 0), "total": mine,
            "dc": best, "outcome": "você age primeiro" if first else "os inimigos agem primeiro", "good": first,
            "damage": 0, "why": "iniciativa (2d6 + Agilidade)"}


def enemy_attacks(st):
    c = st["character"]
    pdef = player_def(st)
    arm = ((c.get("equip") or {}).get("armadura") or {}).get("bonus", 0)
    out = []
    for k in alive(st):
        f = st["inimigos"][k]
        d = [d6(), d6()]
        tot = sum(d) + f.get("ataque", 0)
        crit, miss = d[0] == d[1] == 6, d[0] == d[1] == 1
        hit = crit or (not miss and tot >= pdef)
        r = {"kind": "inimigo", "attr": k, "d": d, "mod": f.get("ataque", 0), "total": tot, "dc": pdef,
             "good": not hit, "damage": 0, "why": f"ataque de {k}",
             "outcome": "crítico do inimigo" if crit else "você é atingido" if hit else "você se defende"}
        if hit:
            dd = [d6() for _ in range(f.get("dados", 1) * (2 if crit else 1))]
            dmg = max(1, sum(dd) + f.get("bonus", 0))
            red = max(0, min(dmg - 1, arm))
            r.update(dd=dd, damage=dmg - red, armor=red)
            c["hp"] = max(0, c["hp"] - r["damage"])
        out.append(r)
        if c["hp"] == 0:
            st["over"] = True
            break
    return out


def enemy_mech(r):
    if r["damage"]:
        return (f"[{r['attr']} ataca ({r['total']} contra a defesa {r['dc']} do jogador) e ACERTA: o jogador sofre "
                f"{r['damage']} de dano" + (" (golpe crítico)" if r["outcome"].startswith("crítico") else "") + ".]")
    return f"[{r['attr']} ataca ({r['total']} contra a defesa {r['dc']} do jogador) e ERRA: o jogador evita o golpe.]"


def combat_turn(cid, act, model, imgs=False):
    """Uma rodada de combate: ação do jogador (menu), ataques dos inimigos, depois a IA narra a rodada."""
    try:
        st = load(cid)
        before = plain(st)
        work = copy.deepcopy(st)
        work.setdefault("_undo", [])
        cb = work.get("combate") or {}
        if not cb.get("ativo"):
            raise ValueError("não há combate em andamento")
        c = work["character"]
        kind = act.get("acao")
        foes = alive(work)
        alvo = act.get("alvo") if act.get("alvo") in foes else (foes[0] if foes else None)
        texto = str(act.get("texto") or "").strip()[:300]
        item = str(act.get("item") or "").strip()
        rolls, mech, changes = [], [], []
        fled = False
        cb["defendendo"] = kind == "defender"
        hp0 = c["hp"]

        def enemies_turn():
            if alive(work) and not work.get("over") and not fled:
                rs = enemy_attacks(work)
                rolls.extend(rs)
                mech.extend(enemy_mech(x) for x in rs)

        def kill_xp(r):
            if r.get("hit") and r["hit"]["hp"] == 0:
                changes.extend(gain_xp(work, XP_THREAT.get(r["hit"].get("ameaca"), 4), r["hit"]["alvo"] + " derrotado"))

        yield {"type": "status", "t": "Avaliando a ação…"}
        if not cb.get("jogador_primeiro"):
            enemies_turn()
        label = ""
        if not work.get("over"):
            weapon = ((c.get("equip") or {}).get("arma") or {}).get("nome", "")
            if kind == "atacar" and alvo:
                f = work["inimigos"][alvo]
                attr = "agilidade" if any(w in norm(weapon) for w in RANGED) else "forca"
                r = roll(work, {"attr": attr, "dc": f["defesa"], "harm": False, "why": f"ataque contra {alvo}",
                                "alvo": alvo, "ameaca": f.get("ameaca", "medio")})
                r["kind"] = "ataque"
                rolls.append(r)
                mech.append(mech_text(r))
                kill_xp(r)
                label = f"⚔ Ataco {alvo}" + (f" com {weapon}" if weapon else "")
            elif kind == "poder" and alvo:
                f = work["inimigos"][alvo]
                r = roll(work, {"attr": "mente", "dc": f["defesa"] + 1, "harm": True, "why": f"poder contra {alvo}",
                                "alvo": alvo, "ameaca": f.get("ameaca", "medio"), "arma": False, "extra": 1})
                r["kind"] = "poder"
                rolls.append(r)
                mech.append(mech_text(r) + (f" [O poder usado: {c.get('power')}]" if c.get("power") else ""))
                kill_xp(r)
                if r["damage"]:
                    c["hp"] = max(0, c["hp"] - r["damage"])
                label = f"✨ Uso meu poder contra {alvo}"
            elif kind == "item" and item in work["inventory"]:
                if any(w in norm(item) for w in HEALS):
                    d = [d6()]
                    heal = min(c["hp_max"] - c["hp"], d[0] + 2)
                    c["hp"] += heal
                    work["inventory"].remove(item)
                    changes.append("− " + item)
                    r = {"kind": "cura", "attr": item, "d": d, "mod": 2, "total": d[0] + 2, "dc": 0, "good": True,
                         "outcome": f"+{heal} de vida", "damage": 0, "why": "cura"}
                    rolls.append(r)
                    mech.append(f"[O jogador usa {item} e recupera {heal} de vida (agora {c['hp']}/{c['hp_max']}). "
                                f"O item foi gasto.]")
                    label = f"🧪 Uso {item}"
                elif alvo:
                    f = work["inimigos"][alvo]
                    r = roll(work, {"attr": "agilidade", "dc": f["defesa"], "harm": False, "why": f"{item} contra {alvo}",
                                    "alvo": alvo, "ameaca": f.get("ameaca", "medio"), "arma": False})
                    r["kind"] = "ataque"
                    rolls.append(r)
                    mech.append(mech_text(r) + f" [O jogador usa {item} contra {alvo}.]")
                    kill_xp(r)
                    label = f"🎒 Uso {item} contra {alvo}"
            elif kind == "defender":
                mech.append(f"[O jogador se defende: +3 de defesa nesta rodada (defesa {player_def(work)}).]")
                label = "🛡 Fico na defensiva"
            elif kind == "fugir":
                r = roll(work, {"attr": "agilidade", "dc": 7 + len(foes), "harm": False, "why": "fuga"})
                r["kind"] = "fuga"
                rolls.append(r)
                ok = r["outcome"] in ("sucesso", "sucesso crítico", "parcial")
                if r["outcome"] == "parcial":  # escapa, mas leva um golpe de quem está mais perto
                    rs = enemy_attacks({**work, "inimigos": {foes[0]: work["inimigos"][foes[0]]}}) if foes else []
                    if c["hp"] == 0:
                        work["over"] = True
                    rolls.extend(rs)
                    mech.extend(enemy_mech(x) for x in rs)
                fled = ok and not work.get("over")
                mech.append(mech_text(r) + (" [O jogador ESCAPA do combate.]" if fled else " [O jogador NÃO consegue fugir.]"))
                label = "🏃 Tento fugir"
            else:
                raise ValueError("ação de combate inválida")
        if cb.get("jogador_primeiro"):
            enemies_turn()
        for r in rolls:
            yield {"type": "roll", "roll": r}
        ended = ""
        if work.get("over"):
            ended = "derrota"
            mech.append("[O jogador chegou a 0 de vida: narre a queda; o destino fica em aberto.]")
        elif fled:
            ended = "fuga"
        elif not alive(work):
            ended = "vitoria"
            mech.append("[Todos os inimigos foram derrotados: o combate termina. Narre o fim da luta.]")
        if ended:
            work["combate"] = {"ativo": False, "fim": ended}
            work["inimigos"] = {k: v for k, v in work["inimigos"].items() if not v.get("derrotado")} if ended == "fuga" else {}
            changes.append({"vitoria": "🏆 Vitória! O combate terminou", "fuga": "🏃 Você fugiu do combate",
                            "derrota": "💀 Você caiu em combate"}[ended])
        else:
            cb["rodada"] = cb.get("rodada", 1) + 1
        if c["hp"] < hp0:
            changes.insert(0, f"💔 −{hp0 - c['hp']} vida")
        elif c["hp"] > hp0:
            changes.insert(0, f"💚 +{c['hp'] - hp0} vida")
        action = label + (f": {texto}" if texto else "")
        yield {"type": "status", "t": "O Mestre está narrando…"}
        rule = ("[COMBATE POR TURNOS: narre SÓ esta rodada, em 1 ou 2 parágrafos curtos, seguindo EXATAMENTE os "
                "resultados acima, na ordem em que aconteceram. Não invente golpes extras nem decida a próxima ação do jogador.]")
        gm = ""
        for tok in llm_stream(model, narrator_messages(work, action, "\n".join(mech) + "\n" + rule, False), num_predict=380):
            gm += tok
            yield {"type": "token", "t": tok}
        gm = gm.strip()
        ex = None
        if ended and ended != "derrota":
            yield {"type": "status", "t": "Atualizando o mundo…"}
            try:
                ex = extract_changes(work, action, gm, model)
                ex = {k: v for k, v in (ex or {}).items() if k not in ("combate", "inimigos", "novo_local")}
                changes += apply_changes(work, ex, gm)
            except Exception:
                pass
        work["log"].append({"action": action, "mech": "\n".join(mech), "roll": rolls[0] if rolls else None,
                            "rolls": rolls, "gm": gm, "changes": changes, "combate": True})
        work["turn"] += 1
        if changes:
            yield {"type": "changes", "changes": changes}
        yield {"type": "status", "t": "Guardando memória…"}
        try:
            compact(work, model)
        except Exception:
            pass
        work["_undo"] = (work["_undo"] + [{"state": before, "action": action}])[-10:]
        save(work)
        if imgs and ex:
            try:
                queue_images(work, before, ex, False, model)
            except Exception:
                pass
        yield {"type": "state", "state": public(work)}
    except Exception as e:
        yield {"type": "error", "t": f"{type(e).__name__}: {e}"}


def mech_text(r):
    s = (f"[RESULTADO MECÂNICO: teste de {r['attr']} ({r['d'][0]}+{r['d'][1]}+{r['mod']} = {r['total']} "
         f"contra {r['dc']}) → {r['outcome'].upper()}.")
    if r["damage"]:
        s += f" O jogador sofre {r['damage']} de dano."
    h = r.get("hit")
    if h:
        if h["hp"] == 0:
            s += f" O golpe causa {h['dano']} de dano e {h['alvo']} chega a 0 de vida: narre {h['alvo']} caindo derrotado."
        else:
            frac = h["hp"] / h["hp_max"]
            estado = "quase caindo" if frac <= 0.25 else "bem ferido" if frac <= 0.6 else "ainda firme"
            s += (f" O golpe causa {h['dano']} de dano em {h['alvo']} (vida {h['hp']}/{h['hp_max']}, {estado}): "
                  "narre o ferimento na medida desse dano, sem derrotar o alvo.")
    elif r["outcome"] in ("falha", "falha crítica") and r.get("alvo_tentado"):
        s += " O ataque erra."
    if r["outcome"] == "parcial":
        s += " Narre o sucesso com um custo ou complicação."
    return s + "]"


EXTRACT = """Você é um escriba de RPG. Leia a cena e extraia SOMENTE mudanças que aconteceram de forma EXPLÍCITA na narração.
Não invente. Se nada mudou, deixe listas vazias e valores nulos. Responda só JSON:
{"itens_ganhos": [], "itens_perdidos": [], "ouro_delta": 0,
 "novo_local": null ou {"nome": "", "descricao": "uma frase"},
 "npcs": [{"nome": "", "descricao": "uma frase", "atitude": "amistoso|neutro|hostil", "genero": "feminino|masculino"}],
 "fatos": ["fatos importantes e permanentes revelados na cena, curtos"],
 "missao_nova": null ou {"texto": "objetivo curto", "etapas": ["passos, se a cena disser"]},
 "missao_concluida": null ou "texto da missão", "missao_falhou": null ou "texto da missão",
 "etapa_concluida": null ou "texto da etapa cumprida",
 "faccoes": [{"nome": "", "descricao": "uma frase", "efeito": "ajudou|prejudicou|nenhum", "intensidade": "pequena|grande"}],
 "combate": true|false, "inimigos": [{"nome": "", "ameaca": "fraco|medio|forte|chefe"}],
 "momento_epico": null ou "descrição visual curta da cena"}
"combate" é true SÓ quando alguém ATACA o jogador ou uma luta começa de fato nesta cena; então "inimigos" lista quem luta contra o jogador (um bandido comum=fraco, guerreiro treinado=medio, fera grande=forte, vilão ou monstro lendário=chefe).
"faccoes" lista grupos e organizações (reino, guilda, ordem, culto, bando, tribo, cidade) que aparecem na cena; "efeito" diz se a ação do JOGADOR nesta cena ajudou ou prejudicou esse grupo ("nenhum" se não afetou).
"missao_nova" só quando alguém pede algo ao jogador ou ele assume claramente um objetivo.
"npcs" lista apenas personagens (não o jogador) que apareceram ou mudaram de atitude nesta cena. "momento_epico" é RARO: preencha só quando a cena mostra algo grandioso, como a chegada de um chefe ou inimigo poderoso, uma criatura colossal, uma revelação dramática ou o clímax de uma batalha; em cenas comuns (conversas, viagens, compras, exploração) deixe null. "itens_*" refere-se ao inventário do JOGADOR: só liste um item em itens_ganhos se a narração disser que o jogador PEGOU, RECEBEU, COMPROU ou ENCONTROU E GUARDOU um objeto físico concreto (nunca elementos como fogo, magia, luz ou coisas abstratas); só liste em itens_perdidos se o objeto foi perdido, gasto, entregue ou destruído."""


def extract_changes(st, action, gm, model):
    user = (f"ESTADO ANTES DA CENA\n{brief(st)}\nNPCs conhecidos: {', '.join(st['npcs']) or 'nenhum'}\n\n"
            f"AÇÃO DO JOGADOR: {action}\n\nNARRAÇÃO:\n{gm}")
    return llm_json(model, [{"role": "system", "content": EXTRACT}, {"role": "user", "content": user}],
                    retries=0, num_predict=520)


def apply_changes(st, ex, gm=""):
    out = []
    if not isinstance(ex, dict):
        return out
    inv = st["inventory"]
    for it in as_list(ex.get("itens_perdidos"))[:3]:
        n = norm(it)
        m = next((x for x in inv if n and (n in norm(x) or norm(x) in n)), None)
        if m:
            inv.remove(m)
            out.append("− " + m)
            for slot, g in (st["character"].get("equip") or {}).items():
                if g and norm(g.get("nome", "")) == norm(m):
                    st["character"]["equip"][slot] = None
    for it in as_list(ex.get("itens_ganhos"))[:3]:
        it = it[:40]
        if (words(it, 4) & words(gm, 4) and not any(norm(it) == norm(x) for x in inv) and len(inv) < 20):
            inv.append(it)
            out.append("+ " + it)
    try:
        g = int(ex.get("ouro_delta") or 0)
    except (TypeError, ValueError):
        g = 0
    g = clamp(g, -st["gold"], 50)
    if g:
        st["gold"] += g
        out.append(f"{'+' if g > 0 else '−'}{abs(g)} ouro")
    nl = ex.get("novo_local")
    if isinstance(nl, dict) and nl.get("nome") and norm(nl["nome"]) != norm(st["location"]["name"]):
        old = st["location"]
        st["places"][old["name"]] = old["desc"]
        name = str(nl["nome"])[:60]
        desc = st["places"].pop(name, None) or str(nl.get("descricao", ""))[:300]
        st["location"] = {"name": name, "desc": desc}
        out.append("📍 " + name)
    pname = norm(st["character"]["name"])
    for n in (ex.get("npcs") if isinstance(ex.get("npcs"), list) else [])[:4]:
        if not isinstance(n, dict) or not n.get("nome"):
            continue
        name = str(n["nome"]).strip()[:40]
        if not name or norm(name) == pname:
            continue
        rec = st["npcs"].get(name)
        new = rec is None
        if new:
            rec = st["npcs"][name] = {"desc": "", "attitude": "neutro"}
        if not rec["desc"] and n.get("descricao"):
            rec["desc"] = str(n["descricao"])[:200]  # nunca sobrescreve descrição já estabelecida
        if rec.get("genero") not in ("feminino", "masculino"):
            g = n.get("genero")
            rec["genero"] = g if g in ("feminino", "masculino") else guess_gender(name, rec["desc"])
        att = n.get("atitude")
        changed = att in ("amistoso", "neutro", "hostil") and att != rec["attitude"]
        if changed:
            rec["attitude"] = att
        rec["location"] = st["location"]["name"]
        rec["met"] = True
        if new:
            out.append("👤 novo NPC: " + name)
        elif changed:
            out.append(f"👤 {name} agora {rec['attitude']}")
    known = {norm(f) for f in st["facts"]}
    for f in as_list(ex.get("fatos"))[:3]:
        f = f[:160]
        if norm(f) not in known:
            st["facts"].append(f)
            out.append("📜 " + f)
    mn = ex.get("missao_nova")
    steps = []
    if isinstance(mn, dict):
        steps = [x[:100] for x in as_list(mn.get("etapas"))][:5]
        mn = mn.get("texto") or mn.get("text")
    if isinstance(mn, str) and mn.strip() and norm(mn) not in ("null", "none") \
            and not find_quest(st, mn, None):
        st["quests"].append({"text": mn.strip()[:120], "status": "ativa", "done": False,
                             "steps": [{"text": x, "done": False} for x in steps]})
        out.append("🎯 nova missão: " + mn.strip()[:120])
    et = ex.get("etapa_concluida")
    if isinstance(et, str) and et.strip():
        for q in st["quests"]:
            s = next((x for x in q.get("steps", []) if not x["done"] and similar(et, x["text"])), None)
            if q.get("status") == "ativa" and s:
                s["done"] = True
                out.append("☑ etapa: " + s["text"])
                break
    for key, status in (("missao_concluida", "concluida"), ("missao_falhou", "falhou")):
        mc = ex.get(key)
        q = find_quest(st, mc, "ativa") if isinstance(mc, str) and mc.strip() else None
        if q:
            out += set_quest(st, q, status)
    pname_n = norm(st["character"]["name"])
    fac = st.setdefault("faccoes", {})
    for f in (ex.get("faccoes") if isinstance(ex.get("faccoes"), list) else [])[:3]:
        if not isinstance(f, dict) or not str(f.get("nome", "")).strip():
            continue
        name = str(f["nome"]).strip()[:40]
        if norm(name) in (pname_n, "null", "nenhum", "nenhuma") or name in st["npcs"]:
            continue
        key = next((k for k in fac if similar(k, name)), None)
        if key is None:
            key = name
            fac[key] = {"rep": 0, "desc": str(f.get("descricao", ""))[:160]}
            out.append("🏛 facção: " + key)
        delta = {"ajudou": 5, "prejudicou": -5}.get(norm(f.get("efeito", "")), 0)
        delta *= 3 if norm(f.get("intensidade", "")) == "grande" else 1
        if delta:
            fac[key]["rep"] = int(clamp(fac[key].get("rep", 0) + delta, -100, 100))
            out.append(f"🏛 {key} {delta:+d} ({rep_label(fac[key]['rep'])})")
    return out


def similar(a, b):
    a, b = norm(a), norm(b)
    return bool(a and b and (a in b or b in a or len(words(a, 4) & words(b, 4)) >= 2))


def find_quest(st, text, status="ativa"):
    return next((q for q in st["quests"] if (status is None or q.get("status", "ativa") == status)
                 and similar(text, q["text"])), None)


def set_quest(st, q, status):
    q["status"], q["done"] = status, status != "ativa"
    if status == "concluida":
        for s in q.get("steps", []):
            s["done"] = True
        return ["✅ missão concluída: " + q["text"]] + gain_xp(st, XP_QUEST, "missão")
    if status == "falhou":
        return ["❌ missão falhou: " + q["text"]]
    return ["🎯 missão reaberta: " + q["text"]]


def compact(st, model):
    pending = len(st["log"]) - st["summarized"]
    if pending <= KEEP_TURNS + 2:
        return
    upto = len(st["log"]) - KEEP_TURNS
    old = st["log"][st["summarized"]:upto]
    text = "\n".join(f"Jogador: {t['action']}\nMestre: {t['gm']}" for t in old)
    prompt = (f"RESUMO ATUAL:\n{st['summary'] or '(vazio)'}\n\nNOVOS EVENTOS:\n{text}\n\n"
              "Reescreva um ÚNICO resumo cronológico em português, com no máximo 150 palavras, "
              "preservando nomes, decisões do jogador, promessas, dívidas e consequências. Só o resumo.")
    s = llm(model, [{"role": "system", "content": "Você resume sessões de RPG com precisão e concisão."},
                    {"role": "user", "content": prompt}], num_predict=300, temperature=0.3).strip()
    if s:
        st["summary"] = s
        st["summarized"] = upto


# ----------------------------------------------------------------- diário (memória de longo prazo)
JOURNAL_EVERY = 6
JOURNAL_SCHEMA = {
    "type": "object",
    "properties": {
        "titulo": {"type": "string"},
        "capitulo": {"type": "string"},
        "relacoes": {"type": "array", "maxItems": 8, "items": {
            "type": "object", "properties": {"nome": {"type": "string"}, "relacao": {"type": "string"}},
            "required": ["nome", "relacao"]}},
        "promessas": {"type": "array", "maxItems": 6, "items": {"type": "string"}},
        "pistas": {"type": "array", "maxItems": 6, "items": {"type": "string"}},
    },
    "required": ["titulo", "capitulo", "relacoes", "promessas", "pistas"],
}


def journal_due(st, moved):
    n = len(st["log"]) - st["journal"].get("upto", 0)
    return n >= JOURNAL_EVERY or (moved and n >= 2)


def write_journal(st, model):
    """A IA escreve um capítulo e atualiza as listas; o código guarda, corta e confere."""
    j = st["journal"]
    seg = st["log"][j.get("upto", 0):]
    if not seg:
        return
    text = "\n".join(f"Jogador: {t['action'][:200]}\nMestre: {t['gm'][:800]}" for t in seg)[-6000:]
    prev = (f"Relações: {json.dumps(j.get('relacoes', []), ensure_ascii=False)}\n"
            f"Promessas/dívidas: {json.dumps(j.get('promessas', []), ensure_ascii=False)}\n"
            f"Pistas/segredos em aberto: {json.dumps(j.get('pistas', []), ensure_ascii=False)}")
    sysmsg = ("Você é o cronista de um RPG. Escreva em português do Brasil, sem inventar nada que não esteja nos eventos. "
              "Responda só JSON.")
    user = (f"PERSONAGEM: {st['character']['name']}\nLISTAS ATUAIS DO DIÁRIO:\n{prev}\n\nNOVOS EVENTOS:\n{text}\n\n"
            "Escreva: titulo (curto, de capítulo), capitulo (3 a 5 frases, em terceira pessoa, o que aconteceu), "
            "e as listas ATUALIZADAS: relacoes (pessoas importantes e como estão com o jogador), promessas (promessas, "
            "dívidas e acordos ainda pendentes; tire os cumpridos), pistas (mistérios, segredos e pistas ainda em aberto; "
            "tire os resolvidos). Itens curtos, no máximo 15 palavras cada.")
    d = llm_json(model, [{"role": "system", "content": sysmsg}, {"role": "user", "content": user}],
                 retries=0, num_predict=520, schema=JOURNAL_SCHEMA)
    if not isinstance(d, dict) or not str(d.get("capitulo", "")).strip():
        return
    caps = j.setdefault("capitulos", [])
    caps.append({"n": len(caps) + 1, "titulo": str(d.get("titulo") or f"Capítulo {len(caps) + 1}")[:70],
                 "texto": str(d["capitulo"])[:900], "de": j.get("upto", 0), "ate": len(st["log"]),
                 "local": st["location"]["name"]})
    pn = norm(st["character"]["name"])
    rel = []
    for r in d.get("relacoes") if isinstance(d.get("relacoes"), list) else []:
        if isinstance(r, dict) and str(r.get("nome", "")).strip() and norm(r["nome"]) != pn:
            rel.append({"nome": str(r["nome"]).strip()[:40], "relacao": str(r.get("relacao", ""))[:100]})
    j["relacoes"] = rel[:8] or j.get("relacoes", [])
    j["promessas"] = [x[:140] for x in as_list(d.get("promessas"))][:6]
    j["pistas"] = [x[:140] for x in as_list(d.get("pistas"))][:6]
    j["upto"] = len(st["log"])


# ----------------------------------------------------------------- mapa da cena (SVG) — versão 2
# Lição do teste real: pedir coordenadas e uma lista livre de elementos faz o 8B "chutar"
# (fogueira, cristal e casa numa floresta vazia). Agora:
#  1. A IA responde num JSON com formato travado (schema do Ollama): só o tipo do lugar,
#     a luz, o clima, até 5 MARCOS citados no texto (com posição em palavras: norte, centro…)
#     e as saídas. Nada de coordenadas.
#  2. O código CONFERE cada marco: ele só entra se o nome/tipo aparece na descrição ou na cena.
#  3. O código também acha marcos sozinho no texto (palavras como "poço", "ponte", "taverna").
#  4. O layout é procedural (semente = nome do local): floresta densa nas bordas, clareira
#     aberta, casas ao longo da estrada, salão de taverna etc. A IA nunca desenha.
#  5. O jogador anda pelo mapa sem custo extra: se a ação/narração cita um marco, ele vai até lá.
SCENE_V = 2
SCENE_GROUNDS = ["floresta", "clareira", "campo", "vila", "cidade", "estrada", "rio", "lago", "praia",
                 "deserto", "montanha", "neve", "pantano", "caverna", "masmorra", "ruinas", "castelo",
                 "taverna", "casa", "templo", "acampamento"]
INDOOR = {"masmorra", "castelo", "taverna", "casa", "templo"}
GROUND_SYN = {"bosque": "floresta", "mata": "floresta", "selva": "floresta", "aldeia": "vila", "povoado": "vila",
              "vilarejo": "vila", "planicie": "campo", "pradaria": "campo", "campina": "campo", "fazenda": "campo",
              "capital": "cidade", "mercado": "cidade", "praca": "cidade", "porto": "praia", "costa": "praia",
              "litoral": "praia", "mar": "praia", "trilha": "estrada", "caminho": "estrada", "lagoa": "lago",
              "riacho": "rio", "duna": "deserto", "pico": "montanha", "serra": "montanha", "colina": "montanha",
              "geleira": "neve", "brejo": "pantano", "charco": "pantano", "gruta": "caverna", "mina": "caverna",
              "calabouco": "masmorra", "cripta": "masmorra", "tunel": "masmorra", "prisao": "masmorra",
              "esgoto": "masmorra", "ruina": "ruinas", "fortaleza": "castelo", "forte": "castelo",
              "palacio": "castelo", "estalagem": "taverna", "taberna": "taverna", "hospedaria": "taverna",
              "bar": "taverna", "cabana": "casa", "quarto": "casa", "loja": "casa", "oficina": "casa",
              "biblioteca": "casa", "igreja": "templo", "santuario": "templo", "capela": "templo",
              "catedral": "templo", "acampamento": "acampamento"}
SCENE_ELEMS = ["arvore", "arbusto", "rocha", "agua", "rio", "casa", "torre", "muralha", "porta", "ponte",
               "fogueira", "lareira", "tenda", "poco", "mesa", "balcao", "bau", "cama", "barril", "altar",
               "estatua", "coluna", "carroca", "cristal", "escada", "cerca", "barco", "marco"]
# palavras do texto que viram marcos (o que o código acha sozinho, sem IA)
ELEM_SYN = {"pinheiro": "arvore", "carvalho": "arvore", "salgueiro": "arvore", "moita": "arbusto",
            "pedra": "rocha", "rochedo": "rocha", "pedregulho": "rocha", "lago": "agua", "lagoa": "agua",
            "poca": "agua", "fonte": "poco", "chafariz": "poco", "riacho": "rio", "corrego": "rio",
            "cabana": "casa", "casebre": "casa", "choupana": "casa", "loja": "casa", "predio": "casa",
            "edificio": "casa", "taverna": "casa", "estalagem": "casa", "ferraria": "casa", "moinho": "torre",
            "farol": "torre", "muro": "muralha", "portao": "porta", "fogo": "fogueira", "barraca": "tenda",
            "bancada": "mesa", "estante": "balcao", "prateleira": "balcao", "arca": "bau", "tesouro": "bau",
            "leito": "cama", "barrica": "barril", "pilar": "coluna", "obelisco": "coluna", "monumento": "estatua",
            "carruagem": "carroca", "gema": "cristal", "escadaria": "escada", "palicada": "cerca", "bote": "barco",
            "navio": "barco", "jangada": "barco"}
WHERE = {"centro": (50, 45), "norte": (50, 14), "sul": (50, 86), "leste": (86, 48), "oeste": (14, 48),
         "nordeste": (82, 16), "noroeste": (18, 16), "sudeste": (82, 84), "sudoeste": (18, 84)}
SIDES = ("norte", "sul", "leste", "oeste")
EDGE = {"norte": (50, 0), "sul": (50, 100), "leste": (100, 50), "oeste": (0, 50)}
CLIMAS = ("limpo", "chuva", "neblina", "neve", "tempestade")

SCENE_SCHEMA = {
    "type": "object",
    "properties": {
        "tipo": {"type": "string", "enum": SCENE_GROUNDS},
        "luz": {"type": "string", "enum": ["dia", "noite", "crepusculo", "interior"]},
        "clima": {"type": "string", "enum": list(CLIMAS)},
        "marcos": {"type": "array", "maxItems": 5, "items": {
            "type": "object",
            "properties": {"nome": {"type": "string"},
                           "tipo": {"type": "string", "enum": SCENE_ELEMS},
                           "onde": {"type": "string", "enum": list(WHERE)}},
            "required": ["nome", "tipo", "onde"]}},
        "saidas": {"type": "array", "maxItems": 4, "items": {
            "type": "object",
            "properties": {"lado": {"type": "string", "enum": list(SIDES)}, "destino": {"type": "string"}},
            "required": ["lado", "destino"]}},
    },
    "required": ["tipo", "luz", "clima", "marcos", "saidas"],
}


def scenes_path(cid):
    path_of(cid)  # valida o id
    return os.path.join(SAVES, "cenas", cid + ".json")


def load_scenes(cid):
    try:
        with open(scenes_path(cid), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_scene(cid, key, scene):
    p = scenes_path(cid)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    d = load_scenes(cid)
    d[key] = scene
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(p + ".tmp", p)


def scene_key(st):
    return norm(st["location"]["name"])


def cached_scene(st):
    sc = load_scenes(st["id"]).get(scene_key(st)) if st.get("id") else None
    return sc if isinstance(sc, dict) and sc.get("v") == SCENE_V else None


def _match(word, options, syn):
    n = norm(word)
    for w in [n] + re.findall(r"\w+", n):
        for cand in (w, w.rstrip("s"), w[:-2] if w.endswith("es") else w):
            if cand in options:
                return cand
            if cand in syn:
                return syn[cand]
    return None


def guess_ground(text):
    for w in re.findall(r"\w+", norm(text)):
        g = _match(w, SCENE_GROUNDS, GROUND_SYN)
        if g:
            return g
    return None


AMBIGUOUS = {"cerca", "cercas", "agua", "aguas", "fogo", "porta", "portas", "pedra", "pedras", "mesa", "escada"}  # sentido figurado comum


def text_marcos(text, ground):
    """Marcos que o próprio texto cita (sem IA). Ex.: 'um velho poço' -> poço."""
    out, seen = [], set()
    filler = {"arvore", "arbusto", "rocha"}  # já existem aos montes no preenchimento
    for orig in re.findall(r"\w+", str(text)):
        w = norm(orig)
        if len(w) < 3 or w in AMBIGUOUS:
            continue
        k = _match(w, SCENE_ELEMS, ELEM_SYN)
        if not k or k in filler or k == "marco" or k in seen:
            continue
        if k == "casa" and (ground in ("vila", "cidade") or ground in INDOOR):
            continue
        if k == "agua" and ground in ("lago", "praia"):
            continue
        if k == "rio" and ground == "rio":
            continue
        seen.add(k)
        out.append({"nome": orig[:1].upper() + orig[1:].lower(), "tipo": k, "onde": None})
    return out[:4]


def grounded(m, text_n):
    """Um marco da IA só vale se ele (ou seu tipo) aparece no texto da cena."""
    tw = set(re.findall(r"\w+", text_n))
    names = {w for w in re.findall(r"\w+", norm(m.get("nome", ""))) if len(w) >= 4}
    if names & tw:
        return True
    k = m.get("tipo")
    for w in tw:
        if len(w) >= 3 and _match(w, SCENE_ELEMS, ELEM_SYN) == k:
            return True
    return False


class _Board:
    """Coloca coisas no mapa sem sobrepor, longe dos caminhos e da área livre do centro."""
    def __init__(self, rnd, paths, open_areas):
        self.rnd, self.items, self.paths, self.open = rnd, [], paths, open_areas

    def free(self, x, y, r, ignore_open=False):
        for (ix, iy, ir) in self.items:
            if (ix - x) ** 2 + ((iy - y) * 1.4) ** 2 < (ir + r) ** 2:
                return False
        if not ignore_open:
            for (ox, oy, rx, ry) in self.open:
                if ((x - ox) / rx) ** 2 + ((y - oy) / ry) ** 2 < 1:
                    return False
            for (ax, ay, bx, by) in self.paths:
                if _seg_dist(x, y, ax, ay, bx, by) < r + 4:
                    return False
        return True

    def put(self, out, kind, x, y, r, label="", s=1.0, force=False, tries=14, spread=7):
        for t in range(tries):
            px = clamp(x + (self.rnd.uniform(-spread, spread) if t else 0), 4, 96)
            py = clamp(y + (self.rnd.uniform(-spread, spread) if t else 0), 5, 95)
            if force or self.free(px, py, r, ignore_open=bool(label)):
                self.items.append((px, py, r))
                out.append({"tipo": kind, "rotulo": label, "x": round(px, 1), "y": round(py, 1), "s": round(s, 2)})
                return out[-1]
        return None


def _seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = 0 if dx == dy == 0 else clamp(((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy), 0, 1)
    return ((px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2) ** 0.5


def _river_x(x0, y):
    """x (0–100) do rio na altura y; mesma curva de Bézier do desenho (400x280)."""
    px = x0 * 4
    p = [(px, -5), (px + 40, 80), (px - 40, 190), (px + 12, 285)]
    best = (1e9, x0)
    for i in range(101):
        t = i / 100
        bx = sum(c * q[0] for c, q in zip(((1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3), p))
        by = sum(c * q[1] for c, q in zip(((1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3), p))
        d = abs(by - y * 2.8)
        if d < best[0]:
            best = (d, bx / 4)
    return best[1]


def layout_scene(name, ground, luz, clima, marcos, saidas):
    rnd = random.Random(norm(name))
    indoor = ground in INDOOR
    center = (50, 58)
    paths = [] if indoor else [(center[0], center[1], *EDGE[s["lado"]]) for s in saidas]
    if not paths and ground in ("estrada", "vila"):
        paths = [(0, 55, 100, 50)]
    open_areas = [(center[0], center[1], 13, 12)]
    if ground == "clareira":
        open_areas = [(50, 52, 30, 30)]
    elif ground in ("vila", "cidade"):
        open_areas.append((50, 50, 12, 10))
    board = _Board(rnd, paths, open_areas)
    el = []
    # 1) marcos (com nome) primeiro: eles mandam no layout
    used_where = {}
    for m in marcos:
        where = m.get("onde") if m.get("onde") in WHERE else None
        if not where:
            where = rnd.choice([w for w in WHERE if w != "centro" and w not in used_where] or list(WHERE))
        used_where[where] = 1
        x, y = WHERE[where]
        if indoor and m["tipo"] == "balcao":
            x, y = 50, 16
        if m["tipo"] == "rio":
            el.append({"tipo": "rio", "rotulo": m["nome"][:24], "x": x, "y": 50, "s": 1})
            board.paths.append((x, 0, x, 100))
            continue
        board.put(el, m["tipo"], x, y, 8, label=m["nome"][:24], s=1.15, spread=9)
    have = lambda k: any(e["tipo"] == k for e in el)
    # 2) preenchimento procedural por tipo de terreno
    def scatter(kind, n, r, s=(0.8, 1.2), area=(4, 96, 6, 94), tries=30):
        for _ in range(n):
            for _t in range(tries):
                x, y = rnd.uniform(area[0], area[1]), rnd.uniform(area[2], area[3])
                if board.free(x, y, r):
                    board.items.append((x, y, r))
                    el.append({"tipo": kind, "rotulo": "", "x": round(x, 1), "y": round(y, 1),
                               "s": round(rnd.uniform(*s), 2)})
                    break

    def ring(kind, n, r, s=(0.9, 1.3)):  # borda densa (floresta em volta)
        for _ in range(n):
            for _t in range(25):
                side = rnd.random()
                if side < .25:
                    x, y = rnd.uniform(2, 98), rnd.uniform(2, 18)
                elif side < .5:
                    x, y = rnd.uniform(2, 98), rnd.uniform(82, 98)
                elif side < .75:
                    x, y = rnd.uniform(2, 16), rnd.uniform(2, 98)
                else:
                    x, y = rnd.uniform(84, 98), rnd.uniform(2, 98)
                if board.free(x, y, r):
                    board.items.append((x, y, r))
                    el.append({"tipo": kind, "rotulo": "", "x": round(x, 1), "y": round(y, 1),
                               "s": round(rnd.uniform(*s), 2)})
                    break

    if ground == "floresta":
        ring("arvore", 26, 5.5)
        scatter("arvore", 16, 5.5)
        scatter("arbusto", 7, 3.5, (0.7, 1.1))
        scatter("rocha", 2, 3.5)
    elif ground == "clareira":
        ring("arvore", 34, 5.2)
        scatter("arbusto", 6, 3.5, (0.7, 1.1))
        scatter("rocha", 2, 3.5)
    elif ground in ("campo", "acampamento", "ruinas", "estrada"):
        scatter("arvore", 6 if ground != "estrada" else 9, 6)
        scatter("arbusto", 9, 3.5, (0.7, 1.1))
        scatter("rocha", 3, 3.5)
        if ground == "acampamento":
            for a in range(max(0, 3 - sum(e["tipo"] == "tenda" for e in el))):
                board.put(el, "tenda", 50 + 22 * (a - 1), 34 + 6 * (a % 2), 6, spread=4)
            if not have("fogueira"):
                board.put(el, "fogueira", 50, 44, 4, spread=2)
        if ground == "ruinas":
            scatter("coluna", 6, 3.5)
            scatter("muralha", 2, 9)
    elif ground in ("vila", "cidade"):
        n = 7 if ground == "vila" else 12
        for (ax, ay, bx, by) in board.paths or [(0, 55, 100, 50)]:
            for i in range(1, 6):  # casas ao longo dos caminhos
                t = i / 6
                px, py = ax + (bx - ax) * t, ay + (by - ay) * t
                nx, ny = -(by - ay), (bx - ax)
                ln = max(1e-6, (nx * nx + ny * ny) ** 0.5)
                for side in (1, -1):
                    if n <= 0:
                        break
                    if board.put(el, "casa", px + side * nx / ln * 11, py + side * ny / ln * 11, 7.5,
                                 s=rnd.uniform(0.9, 1.25), tries=6, spread=3):
                        n -= 1
        scatter("casa", max(0, n), 7.5, (0.9, 1.2))
        scatter("arvore", 6, 5)
        if ground == "vila" and not any(e["tipo"] == "poco" for e in el):
            board.put(el, "poco", 50, 47, 4, force=True)
        if ground == "cidade" and not any(e["tipo"] == "estatua" for e in el):
            board.put(el, "estatua", 50, 47, 4, force=True)
    elif ground in ("rio", "lago", "praia", "pantano"):
        if ground == "rio" and not any(e["tipo"] == "rio" for e in el):
            el.insert(0, {"tipo": "rio", "rotulo": "", "x": 30, "y": 50, "s": 1})
            board.paths.append((30, 0, 30, 100))
        if ground == "lago" and not any(e["tipo"] == "agua" for e in el):
            board.put(el, "agua", 55, 32, 16, s=1.6, force=True)
        if ground == "pantano":
            scatter("agua", 4, 9, (0.6, 0.9))
        scatter("arvore", 10 if ground != "praia" else 2, 5.5)
        scatter("arbusto", 8, 3.5, (0.7, 1.1))
        scatter("rocha", 3 if ground != "praia" else 5, 3.5)
    elif ground in ("deserto", "montanha", "neve", "caverna"):
        scatter("rocha", 12 if ground != "deserto" else 6, 4.5, (0.8, 1.6))
        if ground == "caverna":
            ring("rocha", 18, 4.5, (1.0, 1.7))
            scatter("cristal", 2, 3.5)
        if ground in ("neve", "montanha"):
            scatter("arvore", 7, 5.5)
        if ground == "deserto":
            scatter("arbusto", 5, 3.5, (0.6, 0.9))
    elif indoor:
        if ground == "taverna":
            if not any(e["tipo"] == "balcao" for e in el):
                board.put(el, "balcao", 50, 15, 10, force=True)
            for (x, y) in ((25, 40), (50, 36), (75, 40), (30, 66), (70, 66)):
                board.put(el, "mesa", x, y, 6, tries=6, spread=3)
            if not have("lareira"):
                board.put(el, "lareira", 5, 50, 5, force=True)
            scatter("barril", 3, 3, area=(80, 95, 8, 30))
        elif ground == "templo":
            if not any(e["tipo"] == "altar" for e in el):
                board.put(el, "altar", 50, 15, 8, force=True)
            for y in (32, 52, 72):
                board.put(el, "coluna", 22, y, 3, force=True)
                board.put(el, "coluna", 78, y, 3, force=True)
        elif ground == "casa":
            board.put(el, "cama", 85, 22, 6, tries=6)
            board.put(el, "mesa", 40, 35, 6, tries=6)
            if not have("lareira"):
                board.put(el, "lareira", 5, 40, 5, force=True)
            board.put(el, "bau", 85, 72, 4, tries=6)
        elif ground == "castelo":
            for x in (25, 75):
                for y in (25, 50, 75):
                    board.put(el, "coluna", x, y, 3, force=True)
            board.put(el, "mesa", 50, 30, 8, s=1.6, tries=6)
            board.put(el, "lareira", 95, 50, 5, force=True)
        else:  # masmorra
            scatter("coluna", 5, 3.5)
            scatter("barril", 2, 3)
            scatter("rocha", 3, 3.5, (0.6, 0.9))
        if not any(e["tipo"] == "porta" for e in el):
            el.append({"tipo": "porta", "rotulo": "", "x": 50, "y": 97, "s": 1})
    rio = next((e for e in el if e["tipo"] == "rio"), None)
    for e in el:  # ponte sempre em cima do rio (mesma curva que o desenho usa)
        if e["tipo"] == "ponte" and rio:
            e["x"] = round(_river_x(rio["x"], e["y"]), 1)
    return {"v": SCENE_V, "tipo": ground, "luz": luz, "clima": clima, "elementos": el,
            "jogador": {"x": center[0], "y": center[1]}, "saidas": saidas,
            "marcos": [e["rotulo"] for e in el if e["rotulo"]]}


def scene_text(st):
    recent = st["log"][-1]["gm"][-900:] if st["log"] else st.get("opening", "")
    return recent, st["location"]["name"] + ". " + st["location"]["desc"] + " " + recent


def auto_scene(st, provisional=False):
    """Mapa feito só pelo código, a partir do texto (sem IA)."""
    recent, txt = scene_text(st)
    ground = guess_ground(st["location"]["name"]) or guess_ground(txt) or "campo"
    n = norm(txt)
    luz = "interior" if ground in INDOOR else ("noite" if re.search(r"\b(noite|lua|escurid)", n) else "dia")
    clima = "chuva" if "chuva" in n else "neblina" if ("neblina" in n or "nevoa" in n) else "limpo"
    sc = layout_scene(st["location"]["name"], ground, luz, clima, text_marcos(txt, ground), [])
    sc["auto"] = True
    sc["provisorio"] = provisional
    return sc


def sanitize_scene(d, st):
    if not isinstance(d, dict):
        return auto_scene(st)
    recent, txt = scene_text(st)
    tn = norm(txt)
    ground = _match(str(d.get("tipo", "")), SCENE_GROUNDS, GROUND_SYN) or guess_ground(st["location"]["name"]) \
        or guess_ground(txt) or "campo"
    luz = norm(d.get("luz", ""))
    if luz not in ("dia", "noite", "crepusculo", "interior"):
        luz = "dia"
    luz = "interior" if ground in INDOOR else ("dia" if luz == "interior" else luz)
    clima = norm(d.get("clima", ""))
    clima = clima if clima in CLIMAS else "limpo"
    if ground in INDOOR or ground == "caverna":
        clima = "limpo"
    marcos, seen = [], set()
    for m in (d.get("marcos") if isinstance(d.get("marcos"), list) else [])[:6]:
        if not isinstance(m, dict) or not str(m.get("nome", "")).strip():
            continue
        k = _match(str(m.get("tipo", "")), SCENE_ELEMS, ELEM_SYN) or "marco"
        m = {"nome": str(m["nome"]).strip()[:24], "tipo": k, "onde": norm(m.get("onde", ""))}
        if grounded(m, tn) and norm(m["nome"]) not in seen:  # trava anti-invenção
            seen.add(norm(m["nome"]))
            marcos.append(m)
    for m in text_marcos(txt, ground):  # completa com o que o texto cita
        if len(marcos) < 5 and not any(x["tipo"] == m["tipo"] for x in marcos):
            marcos.append(m)
    exits, sides = [], set()
    for s in (d.get("saidas") if isinstance(d.get("saidas"), list) else [])[:4]:
        if isinstance(s, dict) and norm(s.get("lado", "")) in SIDES and norm(s["lado"]) not in sides:
            sides.add(norm(s["lado"]))
            exits.append({"lado": norm(s["lado"]), "rotulo": str(s.get("destino") or s.get("rotulo") or "")[:28]})
    if ground in INDOOR:
        exits = []
    sc = layout_scene(st["location"]["name"], ground, luz, clima, marcos, exits)
    sc["auto"] = False
    return sc


def present_npcs(st):
    here = norm(st["location"]["name"])
    return [n for n, d in st["npcs"].items() if d.get("met") and norm(d.get("location", "")) == here]


def make_scene(st, model):
    recent, _ = scene_text(st)
    sysmsg = ("Você é o cartógrafo de um RPG. Leia a descrição do local e responda só JSON. "
              "Liste como marcos APENAS coisas que o texto CITA (não invente nada). "
              "'onde' é a posição do marco no mapa visto de cima, em relação ao centro.")
    user = (f"LOCAL: {st['location']['name']} — {st['location']['desc']}\nCENA RECENTE: {recent}\n\n"
            "Responda: tipo do lugar, luz, clima, até 5 marcos citados no texto (nome curto como no texto, "
            "tipo e onde) e as saídas óbvias (lado e para onde levam). Se o texto não cita marcos, use lista vazia.")
    d = llm_json(model, [{"role": "system", "content": sysmsg}, {"role": "user", "content": user}],
                 retries=0, num_predict=260, schema=SCENE_SCHEMA)
    return sanitize_scene(d, st) if d else auto_scene(st)


def move_player(sc, action, gm):
    """Sem IA: se a ação (ou a narração) cita um marco do mapa, o jogador vai até ele."""
    for text in (action,):  # só a ação do jogador move o marcador (a narração cita coisas ao redor)
        tw = words(text, 4)
        for e in sc["elementos"]:
            if e.get("rotulo") and (words(e["rotulo"], 4) & tw):
                ox = -7 if e["x"] > 50 else 7
                sc["jogador"] = {"x": clamp(e["x"] + ox, 5, 95), "y": clamp(e["y"] + 7, 5, 95)}
                return True
    return False


# ----------------------------------------------------------------- voz (Whisper local, opcional)
# Só é usado se o pacote faster-whisper estiver instalado (pip install faster-whisper).
# Roda na CPU por padrão para não disputar os 4 GB de VRAM com o modelo do Ollama.
STT_MODEL = os.environ.get("RPG_WHISPER_MODEL", "small")
STT_DEVICE = os.environ.get("RPG_WHISPER_DEVICE", "cpu")
STT_LOCK = threading.Lock()
_stt = {"model": None, "error": None}


def stt_installed():
    import importlib.util
    return importlib.util.find_spec("faster_whisper") is not None


def stt_model():
    with STT_LOCK:
        if _stt["model"] is None:
            from faster_whisper import WhisperModel
            ct = "int8" if STT_DEVICE == "cpu" else "int8_float16"
            _stt["model"] = WhisperModel(STT_MODEL, device=STT_DEVICE, compute_type=ct,
                                         cpu_threads=max(2, (os.cpu_count() or 4) // 2))
        return _stt["model"]


def stt_warm():
    def run():
        try:
            stt_model()
            _stt["error"] = None
        except Exception as e:
            _stt["error"] = f"{type(e).__name__}: {e}"
    if stt_installed() and _stt["model"] is None:
        threading.Thread(target=run, daemon=True).start()


def transcribe(wav, hint=""):
    import tempfile
    m = stt_model()
    fd, tmp = tempfile.mkstemp(suffix=".wav")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(wav)
        segs, _ = m.transcribe(tmp, language="pt", beam_size=1, vad_filter=True,
                               initial_prompt=hint[:400] or None)
        return " ".join(s.text.strip() for s in segs).strip()
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def stt_hint(cid):
    """Nomes da campanha ajudam o Whisper a escrever nomes próprios certo."""
    try:
        st = load(cid)
    except Exception:
        return ""
    names = [st["character"]["name"], st["location"]["name"]] + list(st["npcs"]) + st["inventory"][:6]
    return "RPG de fantasia. " + ", ".join(names) + "."


# ----------------------------------------------------------------- vozes (Fish Audio, opcional)
# A narração e as falas podem ser lidas por vozes da Fish Audio (nuvem, plano gratuito).
# A chave fica só no config.json desta pasta; o navegador nunca a vê.
# Cada personagem com nome ganha uma voz do seu gênero na primeira fala, e ela fica salva
# em saves/vozes/<campanha>.json (fora do save, para sobreviver ao Desfazer).
CONFIG = os.path.join(DATA, "config.json")
FISH = os.environ.get("FISH_URL", "https://api.fish.audio")
FISH_MODELS = ["s3-pro-free", "s2.1-pro-free"]  # gratuitos; o primeiro que funcionar fica salvo
CFG_LOCK = threading.Lock()
FEM_WORDS = {"mulher", "menina", "garota", "senhora", "dama", "rainha", "princesa", "feiticeira", "bruxa",
             "sacerdotisa", "cacadora", "guerreira", "maga", "curandeira", "mae", "avo", "filha", "irma", "esposa",
             "taverneira", "mercadora", "elfa", "anciã", "ancia", "jovem mulher", "moca", "lady", "dona"}
MASC_WORDS = {"homem", "menino", "garoto", "senhor", "rei", "principe", "feiticeiro", "bruxo", "sacerdote",
              "cacador", "guerreiro", "mago", "curandeiro", "pai", "avo", "filho", "irmao", "marido", "taverneiro",
              "mercador", "elfo", "anciao", "velho", "moco", "lorde", "dom", "ferreiro", "soldado", "guarda", "capitao"}


def load_cfg():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            c = json.load(f)
    except Exception:
        c = {}
    c.setdefault("fish_key", "")
    c.setdefault("fish_model", FISH_MODELS[0])
    c.setdefault("narrator", None)  # {"id","title"}
    c.setdefault("pool", {"feminino": [], "masculino": []})
    return c


def save_cfg(c):
    with CFG_LOCK:
        with open(CONFIG + ".tmp", "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False, indent=1)
        os.replace(CONFIG + ".tmp", CONFIG)


def public_cfg(c):
    d = {k: v for k, v in c.items() if k != "fish_key"}
    k = c.get("fish_key") or ""
    d["has_key"] = bool(k)
    d["key_hint"] = ("…" + k[-4:]) if len(k) > 8 else ""
    return d


def fish(path, key, body=None, model=None, timeout=60):
    hdr = {"Authorization": "Bearer " + key}
    if body is not None:
        hdr["Content-Type"] = "application/json"
    if model:
        hdr["model"] = model
    req = urllib.request.Request(FISH + path, json.dumps(body).encode() if body is not None else None, hdr)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read() or b"{}").get("message") or e.reason
        except Exception:
            msg = e.reason
        raise RuntimeError(f"Fish Audio respondeu {e.code}: {msg}") from None


def guess_gender(name="", desc="", tags=()):
    t = norm(" ".join(tags))
    if re.search(r"\b(female|feminin|mulher|woman|girl|menina)", t):
        return "feminino"
    if re.search(r"\b(male|masculin|homem|man|boy|menino)\b", t):
        return "masculino"
    d = norm(desc)
    if re.match(r"(uma|a)\b", d):
        return "feminino"
    if re.match(r"(um|o)\b", d):
        return "masculino"
    w = set(re.findall(r"\w+", d + " " + norm(name)))
    f, m = len(w & FEM_WORDS), len(w & MASC_WORDS)
    if f != m:
        return "feminino" if f > m else "masculino"
    first = (re.findall(r"\w+", norm(name)) or [""])[0]
    return "feminino" if first.endswith("a") and first not in ("luca", "joshua") else "masculino"


def voice_item(m):
    tags = [str(t) for t in m.get("tags") or []]
    sample = next((s.get("audio") for s in (m.get("samples") or []) if isinstance(s, dict) and s.get("audio")), None)
    return {"id": m.get("_id"), "title": str(m.get("title", ""))[:60], "tags": tags[:6],
            "languages": m.get("languages") or [], "sample": sample,
            "genero": guess_gender(m.get("title", ""), m.get("description", ""), tags + [m.get("title", "")]),
            "likes": m.get("like_count", 0)}


def fish_search(q="", lang="pt", page=1):
    c = load_cfg()
    if not c["fish_key"]:
        raise RuntimeError("Coloque a sua chave da Fish Audio primeiro.")
    qs = {"page_size": 30, "page_number": max(1, int(page)), "sort_by": "score"}
    if q:
        qs["title"] = q
    if lang:
        qs["language"] = lang
    raw, _ = fish("/model?" + urllib.parse.urlencode(qs), c["fish_key"], timeout=20)
    d = json.loads(raw)
    return [voice_item(m) for m in d.get("items", []) if m.get("_id")]


def voices_path(cid):
    path_of(cid)
    return os.path.join(SAVES, "vozes", cid + ".json")


def load_voices(cid):
    try:
        with open(voices_path(cid), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_voices(cid, d):
    p = voices_path(cid)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(p + ".tmp", p)


VOICE_LOCK = threading.Lock()


def resolve_voice(cid, speaker):
    """Devolve a voz fixa do personagem; sorteia e salva na primeira fala.

    Cada registro guarda as duas rotas, para trocar de modo sem perder a identidade:
    voice (Fish Audio) e, para o Windows, índice/tom/ritmo próprios (ou a voz escolhida à mão em "local")."""
    c = load_cfg()
    if not speaker or norm(speaker) == "narrador":
        return {"speaker": "narrador", "genero": "narrador", "voice": c.get("narrator")}
    try:
        st = load(cid)
    except Exception:
        st = {"npcs": {}}
    key = norm(speaker)
    sw = words(speaker, 3)
    npc_name, npc = next(((n, d) for n, d in st.get("npcs", {}).items()
                          if norm(n) == key or (sw & words(n, 3))), (speaker, {}))
    key = norm(npc_name)
    with VOICE_LOCK:
        vm = load_voices(cid)
        rec = vm.get(key)
        changed = False
        if rec and not rec.get("voice") and not rec.get("fixo") and c["pool"].get(rec.get("genero"), []):
            rec = None  # ainda sem voz da Fish (foi criado no modo local): sorteia agora
        if not rec:
            g = npc.get("genero") if npc.get("genero") in ("feminino", "masculino") else guess_gender(npc_name, npc.get("desc", ""))
            pool = [v for v in c["pool"].get(g, []) if v.get("id")]
            used = {r.get("voice", {}).get("id") for r in vm.values() if isinstance(r, dict) and r.get("voice")}
            free = [v for v in pool if v["id"] not in used] or pool
            voice = random.choice(free) if free else None
            h = hash_str(key)
            rec = {"nome": npc_name, "genero": g, "voice": voice, "pitch": round(0.85 + (h % 31) / 100, 2),
                   "rate": round(0.94 + ((h >> 8) % 15) / 100, 2), "idx": h % 997}
            changed = True
        if "idx" not in rec:  # registros antigos
            h = hash_str(key)
            rec.update(idx=h % 997, rate=round(0.94 + ((h >> 8) % 15) / 100, 2))
            changed = True
        if changed:
            vm[key] = rec
            save_voices(cid, vm)
    return {"speaker": npc_name, **rec}


def hash_str(s):
    h = 2166136261
    for ch in s:
        h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
    return h


def fish_tts(text, voice_id):
    c = load_cfg()
    if not c["fish_key"]:
        raise RuntimeError("sem chave da Fish Audio")
    body = {"text": text[:1500], "format": "mp3", "mp3_bitrate": 64, "latency": "balanced", "normalize": True}
    if voice_id:
        body["reference_id"] = voice_id
    models = [c["fish_model"]] + [m for m in FISH_MODELS if m != c["fish_model"]]
    last = None
    for m in models:
        try:
            audio, ctype = fish("/v1/tts", c["fish_key"], body, model=m, timeout=90)
            if m != c["fish_model"]:
                c["fish_model"] = m
                save_cfg(c)
            return audio
        except RuntimeError as e:
            last = e
            if " 401" in str(e):  # chave errada: não adianta tentar outro modelo
                break
    raise last


# ----------------------------------------------------------------- imagens (Pollinations, grátis)
# Ilustração da cena, mapa ilustrado e retratos, gerados pelo Pollinations (sem chave e sem custo).
# O texto do pedido sai do PC, mas não a campanha inteira: só a descrição do que desenhar.
POLL = os.environ.get("POLL_URL", "https://image.pollinations.ai")
IMG_LOCK = threading.Lock()
_last_img = [0.0]

# --- imagens (cena ilustrada, mapa ilustrado, retratos) ficam em saves/imagens/<campanha>/
def images_dir(cid):
    path_of(cid)
    return os.path.join(SAVES, "imagens", cid)


def load_images(cid):
    try:
        with open(os.path.join(images_dir(cid), "index.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", norm(s)).strip("-")[:40] or "x"


STYLE_ART = ("anime style illustration, 2D cel shading, clean line art, vibrant colors, Studio-quality fantasy anime key visual, "
             "not photorealistic, no photo, no 3D render, no text, no watermark")
STYLE_SCENERY = "environment concept art, scenery only, no people, no characters"
STYLE_MAP = ("top-down fantasy battle map, anime cartoon style, hand-drawn 2D, seen from directly above, grid-free, clear paths and terrain, "
             "no text, no labels, no watermark")


def image_brief(st, kind, name="", desc=""):
    loc = st["location"]
    world = (st.get("context") or "")[:300]
    if kind == "epico":
        return f"Momento épico: {desc}. Local: {loc['name']} — {loc.get('desc', '')}. Mundo: {world}"
    if kind == "retrato":
        if norm(name) == norm(st["character"]["name"]):
            c = st["character"]
            return (f"Retrato (busto) do protagonista {c['name']}: {c.get('concept', '')}. "
                    + (f"Aparência: {c['aparencia']}. " if c.get("aparencia") else "") + f"Mundo: {world}")
        d = st.get("npcs", {}).get(name, {})
        return f"Retrato (busto) de {name}: {d.get('desc', '')}. Atitude: {d.get('attitude', '')}. Mundo: {world}"
    sc = cached_scene(st) or {}
    marcos = ", ".join(m.get("nome", "") for m in sc.get("marcos", []) if isinstance(m, dict))
    recent = (st["log"][-1].get("gm", "") if st.get("log") else st.get("opening", ""))[-500:]
    pres = ", ".join(f"{n} ({st['npcs'][n].get('desc', '')})" for n in present_npcs(st))
    return (f"Local: {loc['name']} — {loc.get('desc', '')}. Luz: {sc.get('luz', '')}. Clima: {sc.get('clima', '')}. "
            f"Marcos: {marcos}. " + 
            (f"Cena: {recent} " if kind == "cena" else "") + f"Mundo: {world}")


def image_prompt(st, kind, name="", model=None, desc=""):
    brief = image_brief(st, kind, name, desc)
    style = (STYLE_ART + ", epic cinematic wide shot, environment focus, figures only as tiny distant silhouettes") if kind == "epico" \
        else STYLE_MAP if kind == "mapa" \
        else STYLE_ART + (", anime character portrait, bust, plain dark background" if kind == "retrato" else ", " + STYLE_SCENERY)
    if model and LOCK.acquire(timeout=3):  # o modelo local escreve um prompt curto em inglês (se não estiver ocupado)
        try:
            p = llm(model, [
                {"role": "system", "content": "You write prompts for an image generator. Output ONE English prompt, "
                 "max 70 words, describing only what is visible, in anime / cartoon drawing style (never photorealistic). "
                 + ("Describe only the place and scenery, no people. " if kind == "cena" else "")
                 + "No names of real artists. No text in the image."},
                {"role": "user", "content": f"Kind: {kind}. Facts (Portuguese): {brief}"}],
                num_predict=140, temperature=0.5).strip().strip('"')
            p = p.splitlines()[0] if p else ""
            if len(p) > 20:
                return (p[:600] + ". " + style)
        except Exception:
            pass
        finally:
            LOCK.release()
    # sem o modelo local: começa com um assunto em inglês, que o gerador entende melhor
    if kind == "retrato":
        d = st.get("npcs", {}).get(name, {})
        if norm(name) == norm(st["character"]["name"]):
            d = {"genero": st["character"].get("genero"), "desc": st["character"].get("aparencia", "")}
        g = d.get("genero") or guess_gender(name, d.get("desc", "") or st["character"].get("concept", ""))
        lead = "anime fantasy portrait of a " + ("woman" if g == "feminino" else "man") + ", "
    else:
        lead = {"mapa": "top-down aerial view of a fantasy map, ", "epico": "anime epic fantasy scene, "}.get(
            kind, "anime fantasy landscape, empty scenery, ")
    return (lead + style + ". " + brief[:500])


IMG_QUEUE = []
IMG_PENDING = {}
IMG_COND = threading.Condition()


def img_worker():
    while True:
        with IMG_COND:
            while not IMG_QUEUE:
                IMG_COND.wait()
            job = IMG_QUEUE.pop(0)
        try:
            gen_image(**job)
        except Exception as e:
            print("imagem não gerada:", e)
        finally:
            with IMG_COND:
                IMG_PENDING[job["cid"]] = max(0, IMG_PENDING.get(job["cid"], 1) - 1)


threading.Thread(target=img_worker, daemon=True).start()


def has_portrait(have, name, queued=()):
    """Já existe (ou já está na fila) retrato deste personagem? Aceita variações do nome ("Rurik" / "Capitão Rurik")."""
    n = norm(name)
    if not n:
        return True
    names = {k.split(":", 1)[1] for k, v in have.items() if v.get("kind") == "retrato"} | set(queued)
    for o in names:
        if o == n or (len(min(o, n, key=len)) >= 4 and re.search(r"\b" + re.escape(min(o, n, key=len)) + r"\b", max(o, n, key=len))):
            return True
    return False


def queue_images(work, before, ex, opening, model):
    """Só nos momentos que importam: personagem novo, local novo e momento épico (chefe, clímax)."""
    cid, turn = work["id"], len(work["log"]) - 1
    ref = work["log"][-1]["gm"][:60] if work["log"] else ""
    have = load_images(cid)
    jobs = []
    if opening or norm(work["location"]["name"]) != norm(before["location"]["name"]):
        if f"cena:{scene_key(work)}" not in have:
            jobs.append({"kind": "cena", "loc": work["location"]["name"]})
    epic = str(ex.get("momento_epico") or "").strip() if isinstance(ex, dict) else ""
    if len(epic) > 8 and norm(epic) not in ("null", "none", "nenhum"):
        last = max([v.get("turn") or -9 for v in have.values() if v.get("kind") == "epico"] + [-9])
        if turn - last >= 3:  # no máximo um a cada 3 turnos, para não virar rotina
            jobs.append({"kind": "epico", "desc": epic[:300]})
    # um retrato por personagem, para a campanha inteira: uma vez feito, nunca mais é gerado
    queued = {norm(j.get("name", "")) for j in IMG_QUEUE if j.get("cid") == cid and j.get("kind") == "retrato"}
    if not has_portrait(have, work["character"]["name"], queued):
        jobs.append({"kind": "retrato", "name": work["character"]["name"]})
        queued.add(norm(work["character"]["name"]))
    for n in [n for n in work["npcs"] if n not in before.get("npcs", {})][:3]:
        if not has_portrait(have, n, queued):
            jobs.append({"kind": "retrato", "name": n})
            queued.add(norm(n))
    with IMG_COND:
        for j in jobs:
            IMG_QUEUE.append({"cid": cid, "model": model, "turn": turn, "ref": ref, **j})
            IMG_PENDING[cid] = IMG_PENDING.get(cid, 0) + 1
        IMG_COND.notify()


def gen_image(cid, kind, name="", regen=False, model=None, turn=None, ref="", desc="", loc=None):
    st = load(cid)
    if kind not in ("cena", "retrato", "epico"):
        raise ValueError("tipo de imagem inválido")
    if loc and norm(loc) != scene_key(st):
        return None  # o jogador já saiu desse lugar: o local novo ganha a sua própria imagem
    key = f"{kind}:" + (norm(name) if kind == "retrato" else str(turn) if kind == "epico" else scene_key(st))
    idx = load_images(cid)
    if not regen and key in idx and os.path.exists(os.path.join(images_dir(cid), idx[key]["file"])):
        return idx[key]
    if kind == "retrato" and has_portrait(idx, name):
        return None  # retrato deste personagem já existe: nunca é gerado de novo
    prompt = image_prompt(st, kind, name, model, desc)
    w, h = (768, 1024) if kind == "retrato" else (1024, 768)
    qs = urllib.parse.urlencode({"width": w, "height": h, "seed": random.randint(1, 10 ** 6), "nologo": "true",
                                 "private": "true"})
    url = POLL + "/prompt/" + urllib.parse.quote(prompt, safe="") + "?" + qs
    hdr = {"User-Agent": "rpg-local"}
    if load_cfg().get("pollinations_key"):  # opcional: chave grátis/paga do Pollinations tira o limite de 1 imagem a cada 45 s
        hdr["Authorization"] = "Bearer " + load_cfg()["pollinations_key"]
    req = urllib.request.Request(url, headers=hdr)
    raw = b""
    with IMG_LOCK:  # uma imagem por vez (o plano grátis aceita 1 a cada 45 s por IP)
        wait = 47 - (time.time() - _last_img[0])
        if wait > 0 and not hdr.get("Authorization"):
            time.sleep(wait)
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    raw = r.read()
                break
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")
                m = re.search(r"[Rr]etry after (\d+)", body)
                if e.code in (402, 429, 503) and attempt < 4:
                    time.sleep(min(int(m.group(1)) + 4, 60) if m else 15)
                    continue
                raise RuntimeError(f"Pollinations respondeu {e.code}: {e.reason}") from None
            except urllib.error.URLError as e:
                raise RuntimeError(f"Pollinations inacessível: {e.reason}") from None
            finally:
                _last_img[0] = time.time()
    if raw[:2] != b"\xff\xd8" and raw[:4] != b"\x89PNG" and raw[8:12] != b"WEBP":
        raise RuntimeError("Pollinations não devolveu uma imagem (tente de novo em alguns segundos)")
    ext = "png" if raw[:4] == b"\x89PNG" else "webp" if raw[8:12] == b"WEBP" else "jpg"
    os.makedirs(images_dir(cid), exist_ok=True)
    fn = f"{kind}-{slug(name if kind == 'retrato' else st['location']['name'])}-{int(time.time())}.{ext}"
    with open(os.path.join(images_dir(cid), fn), "wb") as f:
        f.write(raw)
    idx = load_images(cid)
    old = idx.get(key)
    idx[key] = {"file": fn, "url": f"/img/{cid}/{fn}", "kind": kind, "nome": name or st["location"]["name"],
                "prompt": prompt[:800], "turn": turn, "ref": ref, "desc": desc[:200]}
    with open(os.path.join(images_dir(cid), "index.json"), "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=1)
    if old and old.get("file") != fn:
        try:
            os.remove(os.path.join(images_dir(cid), old["file"]))
        except OSError:
            pass
    return idx[key]


# ----------------------------------------------------------------- turno
def play_turn(cid, action, model, opening=False, st=None, imgs=False):
    """Gerador de eventos (dicts). Só grava no disco se o turno terminar sem erro."""
    try:
        if st is None:
            st = load(cid)
        before = plain(st)
        work = copy.deepcopy(st)
        work.setdefault("_undo", [])
        mech, r, ex = "", None, None
        if not opening:
            yield {"type": "status", "t": "Avaliando a ação…"}
            chk, item = adjudicate(work, action, model)
            if item and not has_item(work, item):
                # Regra no código: o jogador só usa o que está no inventário.
                chk = None
                mech = (f"[REGRA: o jogador NÃO possui '{item}' (não está no inventário). Narre brevemente "
                        "que ele não tem isso e que a ação com esse objeto não acontece; nada de efeitos mágicos "
                        "ou resultados dessa ação.]")
            if chk:
                r = roll(work, chk)
                mech = mech_text(r)
                yield {"type": "roll", "roll": r}
                xp_ch = gain_xp(work, {"sucesso": 1, "sucesso crítico": 2}.get(r["outcome"], 0), "teste")
                if r.get("hit") and r["hit"]["hp"] == 0:
                    xp_ch += gain_xp(work, XP_THREAT.get(r["hit"].get("ameaca"), 4), r["hit"]["alvo"] + " derrotado")
                if r["damage"]:
                    c = work["character"]
                    c["hp"] = max(0, c["hp"] - r["damage"])
                    if c["hp"] == 0:
                        work["over"] = True
                        mech += " [O personagem chegou a 0 de vida: narre a queda; o destino fica em aberto.]"
        yield {"type": "status", "t": "O Mestre está narrando…"}
        gm = ""
        for tok in llm_stream(model, narrator_messages(work, action, mech, opening), num_predict=600):
            gm += tok
            yield {"type": "token", "t": tok}
        gm = gm.strip()
        entry = {"action": "(início da aventura)" if opening else action, "mech": mech,
                 "roll": r, "gm": gm, "changes": []}
        changes = []
        if not opening:
            yield {"type": "status", "t": "Atualizando o mundo…"}
            try:
                ex = extract_changes(work, action, gm, model)
                loc0 = norm(work["location"]["name"])
                changes = apply_changes(work, ex, gm)
                if norm(work["location"]["name"]) != loc0:  # mudou de lugar: o combate acabou (menos quem levou o golpe agora)
                    keep = (r or {}).get("hit", {}).get("alvo")
                    work["inimigos"] = {k: v for k, v in (work.get("inimigos") or {}).items() if k == keep}
            except Exception as e:  # extração é opcional: não derruba o turno
                changes = [f"(falha ao atualizar estado: {e})"]
            try:  # combate por turnos: começa quando o jogador ataca alguém que segue de pé, ou quando o atacam
                if isinstance(ex, dict) and ex.get("combate") in (True, "true", "sim"):
                    for e in (ex.get("inimigos") if isinstance(ex.get("inimigos"), list) else [])[:4]:
                        if isinstance(e, dict) and str(e.get("nome", "")).strip() \
                                and norm(e["nome"]) != norm(work["character"]["name"]):
                            ensure_foe(work, str(e["nome"]).strip(), norm(e.get("ameaca", "medio")))
                if alive(work) and not work.get("over") and not work["combate"].get("ativo"):
                    ir = start_combat(work)
                    yield {"type": "roll", "roll": ir}
                    changes.append("⚔ Combate! " + ("Você age primeiro." if ir["good"] else "Os inimigos agem primeiro.")
                                   + " Escolha sua ação no menu.")
                    entry["rolls"] = ([r] if r else []) + [ir]
            except Exception:
                pass
        if r and r["damage"]:
            changes.insert(0, f"💔 −{r['damage']} vida" + (f" (armadura absorveu {r['armor']})" if r.get("armor") else ""))
        if r:
            changes += xp_ch
        entry["changes"] = changes
        work["log"].append(entry)
        work["turn"] += 1
        if changes:
            yield {"type": "changes", "changes": changes}
        yield {"type": "status", "t": "Guardando memória…"}
        try:
            compact(work, model)
        except Exception:
            pass
        try:
            if not opening and journal_due(work, norm(work["location"]["name"]) != norm(before["location"]["name"])):
                write_journal(work, model)
                if work["journal"].get("upto") == len(work["log"]):
                    note = "📖 novo capítulo no diário: " + work["journal"]["capitulos"][-1]["titulo"]
                    work["log"][-1]["changes"].append(note)
                    yield {"type": "changes", "changes": [note]}
        except Exception:
            pass
        if not opening:
            work["_undo"] = (work["_undo"] + [{"state": before, "action": action}])[-10:]
        save(work)
        try:  # o jogador anda no mapa se citou um marco (sem chamar a IA)
            sc = cached_scene(work)
            if sc and move_player(sc, action, gm):
                save_scene(work["id"], scene_key(work), sc)
        except Exception:
            pass
        if imgs:
            try:
                queue_images(work, before, ex, opening, model)
            except Exception:
                pass
        yield {"type": "state", "state": public(work)}
    except Exception as e:
        yield {"type": "error", "t": f"{type(e).__name__}: {e}"}


# ----------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def _stream(self, gen):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.end_headers()
        try:
            for ev in gen:
                self.wfile.write((json.dumps(ev, ensure_ascii=False) + "\n").encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        try:
            p, _, q = self.path.partition("?")
            if p == "/":
                with open(os.path.join(BASE, "index.html"), "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")  # sempre a versão nova da interface
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif p == "/api/models":
                try:
                    self._send({"models": list_models()})
                except Exception:
                    self._send({"models": [], "error": "Ollama não está acessível em " + OLLAMA})
            elif p == "/api/images":
                cid = urllib.parse.parse_qs(q).get("id", [""])[0]
                self._send({"images": load_images(cid), "pending": IMG_PENDING.get(cid, 0)})
            elif p.startswith("/img/"):
                parts = p.split("/")
                if len(parts) != 4 or not re.fullmatch(r"[a-z0-9\-]+\.(png|jpg|webp)", parts[3]):
                    return self._send({"error": "não encontrado"}, 404)
                fp = os.path.join(images_dir(parts[2]), parts[3])
                if not os.path.exists(fp):
                    return self._send({"error": "não encontrado"}, 404)
                with open(fp, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/" + ("jpeg" if fp.endswith("jpg") else fp.rsplit(".", 1)[1]))
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "max-age=31536000")
                self.end_headers()
                self.wfile.write(data)
            elif p == "/api/campaigns":
                out = []
                for fn in sorted(os.listdir(SAVES), key=lambda f: -os.path.getmtime(os.path.join(SAVES, f))):
                    if fn.endswith(".json"):
                        try:
                            s = load(fn[:-5])
                            out.append({"id": s["id"], "title": s["title"], "turn": s["turn"],
                                        "char": s["character"]["name"], "loc": s["location"]["name"]})
                        except Exception:
                            pass
                self._send({"campaigns": out})
            elif p == "/api/stt/status":
                self._send({"installed": stt_installed(), "loaded": _stt["model"] is not None,
                            "model": STT_MODEL, "device": STT_DEVICE, "error": _stt["error"]})
            elif p == "/api/voice/config":
                self._send({"config": public_cfg(load_cfg())})
            elif p == "/api/voice/search":
                qd = urllib.parse.parse_qs(q)
                self._send({"items": fish_search(qd.get("q", [""])[0], qd.get("lang", ["pt"])[0],
                                                 qd.get("page", ["1"])[0])})
            elif p == "/api/voices":
                cid = urllib.parse.parse_qs(q).get("id", [""])[0]
                self._send({"voices": load_voices(cid)})
            elif p == "/api/campaign":
                self._send({"state": public(load(q.split("=", 1)[1]))})
            else:
                self._send({"error": "não encontrado"}, 404)
        except Exception as e:
            self._send({"error": str(e)}, 500)

    def do_POST(self):
        try:
            p, _, q = self.path.partition("?")
            if p == "/api/stt":
                # corpo = áudio WAV gravado no navegador (16 kHz mono)
                n = int(self.headers.get("Content-Length") or 0)
                if not 44 < n <= 25_000_000:
                    return self._send({"error": "áudio vazio ou grande demais"}, 400)
                if not stt_installed():
                    return self._send({"error": "faster-whisper não está instalado (pip install faster-whisper)"}, 400)
                wav = self.rfile.read(n)
                cid = q.split("id=", 1)[1].split("&")[0] if "id=" in q else ""
                return self._send({"text": transcribe(wav, stt_hint(cid) if cid else "")})
            b = self._body()
            if p == "/api/stt/warm":
                stt_warm()
                return self._send({"ok": True, "installed": stt_installed()})
            if p == "/api/voice/config":
                c = load_cfg()
                if "fish_key" in b:
                    c["fish_key"] = str(b["fish_key"]).strip()
                for k in ("fish_model", "narrator", "pool"):
                    if k in b:
                        c[k] = b[k]
                save_cfg(c)
                return self._send({"config": public_cfg(c)})
            if p == "/api/voice/autopool":
                items = list({v["id"]: v for v in fish_search("", "pt", 1) + fish_search("", "pt", 2)}.values())
                c = load_cfg()
                for g in ("feminino", "masculino"):
                    have = {v["id"] for v in c["pool"].get(g, [])}
                    c["pool"][g] = c["pool"].get(g, []) + [{"id": v["id"], "title": v["title"]} for v in items
                                                           if v["genero"] == g and v["id"] not in have][:8]
                if not c.get("narrator") and items:
                    c["narrator"] = {"id": items[0]["id"], "title": items[0]["title"]}
                save_cfg(c)
                return self._send({"config": public_cfg(c)})
            if p == "/api/voice/resolve":
                return self._send(resolve_voice(b["id"], b.get("speaker", "")))
            if p == "/api/voices":  # trocar a voz de um personagem
                with VOICE_LOCK:
                    vm = load_voices(b["id"])
                    k = norm(b["speaker"])
                    rec = vm.get(k) or {"nome": b["speaker"], "genero": guess_gender(b["speaker"])}
                    if "voice" in b:
                        rec["voice"] = b.get("voice")
                        rec["fixo"] = True  # escolhida pelo jogador: nunca sorteia de novo
                    for f in ("local", "genero"):
                        if f in b:
                            rec[f] = b[f]
                    vm[k] = rec
                    save_voices(b["id"], vm)
                return self._send({"voices": vm})
            if p == "/api/tts":
                v = b.get("voice_id")
                if v is None and b.get("id"):
                    v = (resolve_voice(b["id"], b.get("speaker", "")).get("voice") or {}).get("id")
                audio = fish_tts(str(b.get("text", "")), v)
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(audio)))
                self.end_headers()
                self.wfile.write(audio)
                return
            if p == "/api/scene":
                with LOCK:  # uma chamada ao modelo por vez (4 GB de VRAM)
                    st = load(b["id"])
                    key = scene_key(st)
                    sc = None if b.get("regen") else cached_scene(st)
                    if sc is None:
                        try:
                            sc = make_scene(st, b["model"])
                        except Exception:
                            sc = auto_scene(st)
                        save_scene(st["id"], key, sc)
                self._send({"scene": sc, "key": key})
            elif p == "/api/preview":
                ch = {k: b.get(k, "") for k in ("name", "concept", "secret", "power", "start")}
                self._send({"draft": make_draft(b["context"], ch, b["model"])})
            elif p == "/api/start":
                st = build_state(b)
                save(st)
                with LOCK:
                    self._stream(play_turn(st["id"], "", b["model"], opening=True, st=st, imgs=bool(b.get("imgs"))))
            elif p == "/api/turn":
                with LOCK:
                    self._stream(play_turn(b["id"], b["action"].strip(), b["model"], imgs=bool(b.get("imgs"))))
            elif p == "/api/combat":
                with LOCK:
                    self._stream(combat_turn(b["id"], b, b["model"], imgs=bool(b.get("imgs"))))
            elif p == "/api/undo":
                with LOCK:
                    st = load(b["id"])
                    if not st.get("_undo"):
                        return self._send({"error": "nada para desfazer"}, 400)
                    snap = st["_undo"].pop()
                    old = snap["state"]
                    old["_undo"] = st["_undo"]
                    save(old)
                    self._send({"state": public(old), "action": snap["action"]})
            elif p == "/api/levelup":  # gastar ponto de atributo ganho ao subir de nível
                with LOCK:
                    st = load(b["id"])
                    c, a = st["character"], b.get("attr")
                    if c.get("points", 0) <= 0 or a not in ATTRS:
                        return self._send({"error": "sem pontos para distribuir"}, 400)
                    if c["attrs"].get(a, 0) >= ATTR_MAX:
                        return self._send({"error": f"{ATTRS[a]} já está no máximo ({ATTR_MAX})"}, 400)
                    c["attrs"][a] = c["attrs"].get(a, 0) + 1
                    c["points"] -= 1
                    save(st)
                    self._send({"state": public(st)})
            elif p == "/api/equip":
                with LOCK:
                    st = load(b["id"])
                    slot, item = b.get("slot"), (b.get("item") or "").strip()
                    if slot not in ("arma", "armadura"):
                        return self._send({"error": "espaço inválido"}, 400)
                    if item and item not in st["inventory"]:
                        return self._send({"error": "o item não está no inventário"}, 400)
                    other = st["character"]["equip"].get("armadura" if slot == "arma" else "arma")
                    if item and other and other.get("nome") == item:
                        return self._send({"error": "esse item já está equipado no outro espaço"}, 400)
                    st["character"]["equip"][slot] = {"nome": item, "bonus": gear_bonus(slot, item)} if item else None
                    save(st)
                    self._send({"state": public(st)})
            elif p == "/api/quest":
                with LOCK:
                    st = load(b["id"])
                    i = int(b.get("idx", -1))
                    if not 0 <= i < len(st["quests"]) or b.get("status") not in ("ativa", "concluida", "falhou"):
                        return self._send({"error": "missão inválida"}, 400)
                    q = st["quests"][i]
                    if "step" in b:
                        k = int(b["step"])
                        if 0 <= k < len(q.get("steps", [])):
                            q["steps"][k]["done"] = not q["steps"][k]["done"]
                        ch = []
                    else:
                        ch = set_quest(st, q, b["status"]) if q.get("status") != b["status"] else []
                    save(st)
                    self._send({"state": public(st), "changes": ch})
            elif p == "/api/state":
                with LOCK:
                    st = load(b["id"])
                    for k in ("character", "inventory", "gold", "location", "quests", "npcs",
                              "facts", "summary", "places", "bible", "over", "secret", "inimigos",
                              "faccoes", "journal", "combate"):
                        if k in b["state"]:
                            st[k] = b["state"][k]
                    upgrade(st)
                    save(st)
                    self._send({"state": public(st)})
            else:
                self._send({"error": "não encontrado"}, 404)
        except Exception as e:
            try:
                self._send({"error": f"{type(e).__name__}: {e}"}, 500)
            except Exception:
                pass


VERSION_NOTE = "versão com ficha, diário, combate por turnos, música e galeria"


def make_server():
    ThreadingHTTPServer.allow_reuse_address = os.name != "nt"  # no Windows, impede dois servidores na mesma porta
    return ThreadingHTTPServer(("127.0.0.1", PORT), Handler)


if __name__ == "__main__":
    try:
        srv = make_server()
    except OSError:
        print(f"ERRO: a porta {PORT} já está em uso. Provavelmente outro servidor do RPG (talvez uma versão antiga) "
              "ainda está aberto. Feche aquela janela (ou finalize o python.exe no Gerenciador de Tarefas) e rode de novo.")
        raise SystemExit(1)
    url = f"http://127.0.0.1:{PORT}"
    print(f"RPG local rodando em {url}  (Ctrl+C para sair)  [versão com ficha, diário, combate por turnos, música e galeria]")
    if not os.environ.get("RPG_NO_BROWSER"):
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
