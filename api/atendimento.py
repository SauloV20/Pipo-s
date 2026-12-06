# api/atendimento.py
# Atendente virtual da Pipo's feito do zero, em Python puro (sem bibliotecas
# externas e sem API paga). Ele não "conversa livremente": entende o que o
# cliente quer por regras (intenção + filtros de marca, tamanho, preço e nome)
# e responde com dados reais do catálogo. Quando não sabe, chama o WhatsApp.
#
# Formato igual ao do chat-widget.js:
#   POST { "mensagens": [{ "role": "user" | "assistant", "content": "..." }] }
#   -> { "resposta": "texto" }

import json
import os
import re
import time
import unicodedata
from http.server import BaseHTTPRequestHandler
from urllib.parse import quote
from urllib.request import Request, urlopen

# ---------------------------------------------------------------------------
# Configuração: edite aqui
# ---------------------------------------------------------------------------
WHATSAPP_NUM = "5524992938796"
LINK_WHATSAPP = f"https://wa.me/{WHATSAPP_NUM}"

# Respostas fixas. Troque pelos textos reais da loja quando quiser.
# Enquanto não forem trocados, o atendente não promete nada: manda confirmar
# com a equipe no WhatsApp.
RESPOSTAS = {
    "pagamento": "Sobre as formas de pagamento, a equipe te passa as opções certinhas pelo WhatsApp: {wa}",
    "entrega": "Sobre entrega e prazo, a equipe confirma pra você pelo WhatsApp, é rapidinho: {wa}",
    "troca": "Sobre troca e devolução, a equipe te explica a política pelo WhatsApp: {wa}",
    "loja": "Pra endereço e horário de funcionamento, chama a equipe no WhatsApp: {wa}",
    "humano": "Claro! Fala direto com a nossa equipe pelo WhatsApp: {wa}",
    "saudacao": "Oi! 👋 Posso te ajudar a achar um tênis por marca, tamanho ou preço. O que você procura?",
    "agradecimento": "Por nada! Se precisar de mais alguma coisa, é só chamar. 😊",
    "nao_entendi": (
        "Não tenho certeza de que entendi. Me diz a marca, o tamanho ou "
        "quanto quer gastar que eu busco pra você. Ou fala com a equipe: {wa}"
    ),
}

MAX_OPCOES = 3  # quantos produtos mostrar por resposta
CACHE_SEGUNDOS = 60

# ---------------------------------------------------------------------------
# Catálogo: lê o catálogo atual da própria API; se falhar, usa o produtos.json
# ---------------------------------------------------------------------------
_cache = {"quando": 0.0, "dados": None}


def _carregar_da_api():
    host = os.environ.get("VERCEL_PROJECT_PRODUCTION_URL") or "pipo-s.vercel.app"
    req = Request(f"https://{host}/api/produtos", headers={"User-Agent": "pipos-atendimento"})
    with urlopen(req, timeout=4) as resp:
        dados = json.loads(resp.read().decode("utf-8"))
    if not isinstance(dados, list):
        raise ValueError("resposta inesperada")
    return dados


def _carregar_do_arquivo():
    caminho = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "produtos.json")
    with open(caminho, encoding="utf-8") as f:
        return json.load(f)


def carregar_produtos():
    agora = time.time()
    if _cache["dados"] is not None and agora - _cache["quando"] < CACHE_SEGUNDOS:
        return _cache["dados"]
    dados = None
    for fonte in (_carregar_da_api, _carregar_do_arquivo):
        try:
            dados = fonte()
            if dados:
                break
        except Exception:
            dados = None
    dados = dados or []
    _cache["dados"], _cache["quando"] = dados, agora
    return dados


# ---------------------------------------------------------------------------
# Texto
# ---------------------------------------------------------------------------
def normalizar(texto):
    texto = unicodedata.normalize("NFD", str(texto).lower())
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", texto).strip()


def tem(texto_norm, radicais):
    """True se alguma palavra do texto começa com um dos radicais."""
    return any(re.search(r"\b" + r, texto_norm) for r in radicais)


STOPWORDS = set(
    "o a os as um uma uns umas de do da dos das no na nos nas em para pra por com sem e ou que "
    "eu voce vc tem tenho queria quero gostaria quanto custa preco valor tenis calcado modelo "
    "modelos opcoes opcao ver mostra mostrar me meu minha ai la aqui tamanho numero n ate menos "
    "maximo reais real r mais algum alguma qual quais como esta estao tem ter".split()
)

# ---------------------------------------------------------------------------
# Filtros: marca, tamanho, preço e nome do modelo
# ---------------------------------------------------------------------------
def extrair_filtros(msg, produtos):
    norm = normalizar(msg)
    filtros = {"marca": None, "tamanho": None, "preco_max": None, "nome": []}

    # preço máximo: "até 300", "menos de 250", "300 reais"
    m = re.search(r"(?:ate|menos de|no maximo|abaixo de)\s*(?:r\s*)?(\d{2,5})", norm)
    if not m:
        m = re.search(r"\b(\d{2,5})\s*(?:reais|real)\b", norm)
    if m:
        filtros["preco_max"] = int(m.group(1))
        norm = norm.replace(m.group(0), " ")

    # tamanho: número de 20 a 49 que sobrou
    m = re.search(r"\b(2\d|3\d|4\d)\b", norm)
    if m:
        filtros["tamanho"] = int(m.group(1))

    marcas = {normalizar(p.get("marca", "")): p.get("marca", "") for p in produtos if p.get("marca")}
    palavras = [w for w in norm.split() if not w.isdigit()]
    for w in palavras:
        if w in marcas:
            filtros["marca"] = marcas[w]
            break

    nomes_norm = {w for p in produtos for w in normalizar(p.get("nome", "")).split()}
    for w in palavras:
        if w in STOPWORDS or w in marcas or len(w) < 3:
            continue
        if w in nomes_norm or any(n.startswith(w) and len(w) >= 4 for n in nomes_norm):
            filtros["nome"].append(w)
    return filtros


def tem_filtro(f):
    return bool(f["marca"] or f["tamanho"] or f["preco_max"] or f["nome"])


def juntar_filtros(anteriores, atual):
    """Carrega o contexto das últimas perguntas; a pergunta nova manda."""
    final = {"marca": None, "tamanho": None, "preco_max": None, "nome": []}
    for f in anteriores + [atual]:
        if f["marca"] or f["nome"]:  # busca nova de modelo/marca zera a anterior
            final["marca"], final["nome"] = None, []
        for k in ("marca", "tamanho", "preco_max"):
            if f[k]:
                final[k] = f[k]
        if f["nome"]:
            final["nome"] = list(f["nome"])
        if f["marca"]:
            final["marca"] = f["marca"]
    return final


def pontuar(produto, filtros):
    nome = normalizar(produto.get("nome", ""))
    palavras = nome.split()
    pts = 0
    for w in filtros["nome"]:
        if w in palavras:
            pts += 3
        elif any(p.startswith(w) for p in palavras):
            pts += 2
    return pts


def buscar(produtos, filtros):
    """Devolve (achados, motivo). motivo explica se o tamanho/preço zerou a busca."""
    base = list(produtos)
    if filtros["marca"]:
        base = [p for p in base if p.get("marca") == filtros["marca"]]
    if filtros["nome"]:
        base = [p for p in base if pontuar(p, filtros) > 0]
        if base:  # fica só com os que casam melhor ("air force" não traz "air jordan")
            melhor = max(pontuar(p, filtros) for p in base)
            base = [p for p in base if pontuar(p, filtros) == melhor]

    achados = base
    if filtros["tamanho"]:
        achados = [p for p in achados if filtros["tamanho"] in (p.get("tamanhos") or [])]
        if not achados and base:
            return [], "tamanho", base
    if filtros["preco_max"]:
        com_preco = [p for p in achados if 0 < float(p.get("preco") or 0) <= filtros["preco_max"]]
        if not com_preco and achados:
            return [], "preco", achados
        achados = com_preco

    achados.sort(key=lambda p: (-pontuar(p, filtros), float(p.get("preco") or 0) == 0, float(p.get("preco") or 0)))
    return achados, None, base


# ---------------------------------------------------------------------------
# Montagem das respostas
# ---------------------------------------------------------------------------
def brl(valor):
    return "R$ " + f"{float(valor):.2f}".replace(".", ",")


def faixa_tamanhos(tamanhos):
    t = sorted(set(tamanhos or []))
    if not t:
        return "tamanhos sob consulta"
    if len(t) > 2 and t[-1] - t[0] == len(t) - 1:
        return f"tamanhos {t[0]} ao {t[-1]}"
    return "tamanhos " + ", ".join(str(x) for x in t)


def linha(p):
    preco = brl(p["preco"]) if float(p.get("preco") or 0) > 0 else "preço sob consulta"
    marca = f" ({p['marca']})" if p.get("marca") else ""
    return f"• {p['nome']}{marca}: {preco}, {faixa_tamanhos(p.get('tamanhos'))}"


def link_produto(p=None):
    if not p:
        return LINK_WHATSAPP
    return f"{LINK_WHATSAPP}?text=" + quote(f"Oi! Tenho interesse no {p['nome']}.")


def responder_busca(produtos, filtros, quer_comprar):
    achados, motivo, base = buscar(produtos, filtros)

    if motivo == "tamanho":
        tams = sorted({t for p in base for t in (p.get("tamanhos") or [])})
        especifico = filtros["marca"] or filtros["nome"]
        txt = (f"Não tenho esse modelo no {filtros['tamanho']}." if especifico
               else f"Não tenho nenhum modelo no {filtros['tamanho']}.")
        if tams:
            txt += " Os tamanhos que tenho são " + ", ".join(str(t) for t in tams) + "."
        return txt + f" Quer confirmar disponibilidade com a equipe? {LINK_WHATSAPP}"

    if motivo == "preco":
        baratos = sorted(
            [p for p in base if float(p.get("preco") or 0) > 0], key=lambda p: float(p["preco"])
        )
        if baratos:
            return (
                f"Não achei nada até {brl(filtros['preco_max'])} com esses filtros. "
                f"O mais em conta é o {baratos[0]['nome']}, por {brl(baratos[0]['preco'])}."
            )
        return f"Esses modelos estão com preço sob consulta. A equipe passa o valor: {LINK_WHATSAPP}"

    if not achados:
        return (
            "Não achei nenhum produto com isso no catálogo. "
            f"Se quiser, a equipe procura pra você: {LINK_WHATSAPP}"
        )

    mostrados = achados[:MAX_OPCOES]
    txt = "Achei " + ("esta opção:" if len(achados) == 1 else "estas opções:") + "\n"
    txt += "\n".join(linha(p) for p in mostrados)
    if len(achados) > len(mostrados):
        txt += f"\nE mais {len(achados) - len(mostrados)} no site. Posso filtrar por tamanho ou preço."
    if quer_comprar or len(achados) == 1:
        txt += f"\nPra fechar o pedido, chama no WhatsApp: {link_produto(achados[0] if len(achados) == 1 else None)}"
    return txt


def visao_geral(produtos):
    marcas = sorted({p["marca"] for p in produtos if p.get("marca")})
    if not marcas:
        return RESPOSTAS["nao_entendi"].format(wa=LINK_WHATSAPP)
    return (
        "Trabalhamos com " + ", ".join(marcas) + ". "
        "Me diz a marca, o tamanho ou quanto quer gastar que eu busco pra você."
    )


# ---------------------------------------------------------------------------
# Cérebro: decide a intenção e responde
# ---------------------------------------------------------------------------
RADICAIS = {
    "humano": [r"atendente", r"humano", r"pessoa", r"whats", r"zap", r"falar com", r"vendedor"],
    "agradecimento": [r"obrigad", r"valeu", r"brigad"],
    "saudacao": [r"oi\b", r"ola\b", r"bom dia", r"boa tarde", r"boa noite", r"eai\b", r"opa\b", r"hello"],
    "pagamento": [r"pagament", r"\bpag", r"pix\b", r"cartao", r"parcel", r"credito", r"debito", r"boleto", r"dinheiro"],
    "entrega": [r"entreg", r"frete", r"envi", r"prazo", r"correio", r"chega"],
    "troca": [r"troc", r"devol", r"garantia", r"reembols"],
    "loja": [r"endereco", r"onde fica", r"localiza", r"horario", r"funciona", r"aberto", r"loja fisica"],
    "compra": [r"quero", r"comprar", r"fechar", r"pedido", r"reservar", r"levar", r"vou querer"],
    "busca": [r"tenis", r"calcado", r"modelo", r"opcoe", r"catalogo", r"barato", r"tem\b", r"vende", r"sapatenis", r"chinelo"],
}


def responder(mensagens, produtos):
    historico = [m for m in mensagens if isinstance(m, dict) and m.get("content")]
    usuario = [str(m["content"]) for m in historico if m.get("role") == "user"]
    if not usuario:
        return RESPOSTAS["saudacao"]

    msg = usuario[-1][:500]
    norm = normalizar(msg)
    wa = {"wa": LINK_WHATSAPP}

    filtros_atual = extrair_filtros(msg, produtos)

    if tem(norm, RADICAIS["humano"]):
        return RESPOSTAS["humano"].format(**wa)
    if tem(norm, RADICAIS["pagamento"]) and not tem_filtro(filtros_atual):
        return RESPOSTAS["pagamento"].format(**wa)
    if tem(norm, RADICAIS["entrega"]):
        return RESPOSTAS["entrega"].format(**wa)
    if tem(norm, RADICAIS["troca"]):
        return RESPOSTAS["troca"].format(**wa)
    if tem(norm, RADICAIS["loja"]):
        return RESPOSTAS["loja"].format(**wa)
    if tem(norm, RADICAIS["agradecimento"]) and not tem_filtro(filtros_atual):
        return RESPOSTAS["agradecimento"].format(**wa)

    quer_comprar = tem(norm, RADICAIS["compra"])
    quer_buscar = tem(norm, RADICAIS["busca"])

    if tem_filtro(filtros_atual) or quer_buscar or quer_comprar:
        anteriores = [extrair_filtros(u[:500], produtos) for u in usuario[-4:-1]]
        filtros = juntar_filtros(anteriores, filtros_atual)
        if tem_filtro(filtros):
            return responder_busca(produtos, filtros, quer_comprar)
        if quer_comprar:
            return f"Show! Pra fechar o pedido, chama a equipe no WhatsApp: {LINK_WHATSAPP}"
        return visao_geral(produtos)

    if tem(norm, RADICAIS["saudacao"]):
        return RESPOSTAS["saudacao"].format(**wa)
    return RESPOSTAS["nao_entendi"].format(**wa)


# ---------------------------------------------------------------------------
# Servidor (formato do Vercel para Python)
# ---------------------------------------------------------------------------
class handler(BaseHTTPRequestHandler):
    def _cabecalhos(self, status):
        self.send_response(status)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()

    def _json(self, status, corpo):
        self._cabecalhos(status)
        self.wfile.write(json.dumps(corpo, ensure_ascii=False).encode("utf-8"))

    def do_OPTIONS(self):
        self._cabecalhos(200)

    def do_GET(self):
        self._json(405, {"erro": "Método não permitido"})

    def do_POST(self):
        try:
            tamanho = int(self.headers.get("Content-Length") or 0)
            if tamanho > 20000:
                self._json(413, {"erro": "Mensagem muito grande."})
                return
            try:
                corpo = json.loads(self.rfile.read(tamanho) or b"{}")
            except ValueError:
                self._json(400, {"erro": "JSON inválido."})
                return
            mensagens = corpo.get("mensagens")
            if not isinstance(mensagens, list) or not mensagens:
                self._json(400, {"erro": 'Envie "mensagens" (histórico da conversa).'})
                return
            self._json(200, {"resposta": responder(mensagens[-12:], carregar_produtos())})
        except Exception as erro:
            print("Erro no atendimento:", repr(erro))
            self._json(500, {"erro": "Erro interno no atendimento."})
