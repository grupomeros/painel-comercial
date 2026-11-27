#!/usr/bin/env python3
"""
Painel Comercial Meros Aceleradora.

Busca os dados no Kommo e no Meta Ads, calcula os números e grava em dados.js,
que a página index.html lê.

Uso:
  python3 painel.py          -> dados reais (o painel calcula qualquer período a partir deles)
  python3 painel.py --demo   -> dados de demonstração (só para ver o visual)
"""
import json, os, sys, time, random, datetime as dt
import urllib.request, urllib.parse, urllib.error
from zoneinfo import ZoneInfo

AQUI = os.path.dirname(os.path.abspath(__file__))
TZ = ZoneInfo("America/Sao_Paulo")

# ---------------------------------------------------------------- configuração
FUNIL_ID = 14509899                 # funil "Meros Aceleradora"
ETIQUETA_ID = 272018                # etiqueta "[MRS] CONCESSIONÁRIAS"
CAMPO_CANAL = "Canal de aquisição"  # campo de lista com o canal da venda
EXPEDIENTE = (9, 18)                # 9h às 18h, segunda a sexta
DIAS_HISTORICO = 365           # quanto do passado o painel guarda (para o "Personalizado")

# Até onde cada etapa do funil chegou (quanto maior, mais avançado).
# 0 = só lead | 1 = qualificado (ICP) | 2 = reunião agendada | 3 = reunião realizada | 4 = venda
NIVEL_ETAPA = {
    112079167: 0, 112079171: 0, 112079175: 0, 113885447: 0, 113885451: 0,
    112079179: 0, 113885455: 0, 113885459: 0, 113885479: 0, 143: 0,
    114628491: 1,                    # ICP
    113885463: 2, 113885467: 2,      # reunião agendada, no-show
    113885471: 3, 113885475: 3,      # reunião realizada, contrato/pagamento
    142: 4,                          # venda ganha
}
ETAPAS = ["Leads", "Qualificado (ICP)", "Reunião agendada", "Reunião realizada", "Venda"]

# Campo de faturamento do formulário (opcional). Se existir no lead e a resposta
# estiver nesta lista, o lead conta como qualificado mesmo sem ter ido para ICP.
CAMPO_FATURAMENTO = "Faturamento"
FATURAMENTO_QUALIFICA = []  # ex.: ["20 a 50 mil", "acima de 50 mil"]


def carregar_env():
    # Na nuvem (GitHub) as chaves vêm das variáveis de ambiente; no Mac, do arquivo .env
    nomes = ["KOMMO_SUBDOMINIO", "KOMMO_TOKEN", "META_TOKEN", "META_CONTA", "META_FILTRO_CAMPANHA"]
    env = {k: os.environ[k] for k in nomes if os.environ.get(k)}
    caminho = os.path.join(AQUI, ".env")
    if not os.path.exists(caminho):
        return env
    with open(caminho) as f:
        for linha in f:
            linha = linha.strip()
            if linha and not linha.startswith("#") and "=" in linha:
                k, v = linha.split("=", 1)
                env.setdefault(k.strip(), v.strip())
    return env


# ---------------------------------------------------------------- Kommo
class Kommo:
    def __init__(self, sub, token):
        self.base = f"https://{sub}.kommo.com/api/v4"
        self.h = {"Authorization": f"Bearer {token}"}

    def get(self, caminho, params=None):
        q = urllib.parse.urlencode(params or {}, doseq=True)
        req = urllib.request.Request(f"{self.base}/{caminho}?{q}", headers=self.h)
        for tentativa in range(4):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    if r.status == 204:
                        return {}
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(2 + tentativa * 2)
                    continue
                raise
        raise RuntimeError("Kommo recusou muitas vezes (limite de requisições)")

    def todos(self, caminho, chave, params, limite=250):
        p = dict(params, limit=limite)
        pagina, saida = 1, []
        while True:
            p["page"] = pagina
            d = self.get(caminho, p)
            itens = d.get("_embedded", {}).get(chave, [])
            saida += itens
            if len(itens) < limite:
                return saida
            pagina += 1
            time.sleep(0.15)


def campo(lead, nome):
    for c in lead.get("custom_fields_values") or []:
        if c.get("field_name") == nome and c.get("values"):
            return c["values"][0].get("value")
    return None




# ---------------------------------------------------------------- Meta Ads
def meta_gasto_por_dia(env, inicio, fim):
    """Devolve {"AAAA-MM-DD": valor gasto} ou None se não houver token do Meta."""
    token = env.get("META_TOKEN")
    if not token:
        return None
    conta = env.get("META_CONTA")
    filtro = (env.get("META_FILTRO_CAMPANHA") or "").lower()
    params = {
        "fields": "campaign_name,spend",
        "level": "campaign",
        "time_increment": 1,
        "time_range": json.dumps({"since": inicio.isoformat(), "until": fim.isoformat()}),
        "limit": 500,
        "access_token": token,
    }
    url = f"https://graph.facebook.com/v23.0/{conta}/insights?" + urllib.parse.urlencode(params)
    gasto = {}
    while url:
        with urllib.request.urlopen(url, timeout=60) as r:
            d = json.load(r)
        for linha in d.get("data", []):
            if filtro in linha.get("campaign_name", "").lower():
                dia = linha["date_start"]
                gasto[dia] = round(gasto.get(dia, 0) + float(linha.get("spend", 0)), 2)
        url = d.get("paging", {}).get("next")
    return gasto


def meta_get(token, caminho, params):
    params = dict(params, access_token=token)
    url = f"https://graph.facebook.com/v23.0/{caminho}?" + urllib.parse.urlencode(params)
    saida = []
    while url:
        with urllib.request.urlopen(url, timeout=90) as r:
            d = json.load(r)
        saida += d.get("data", [])
        url = d.get("paging", {}).get("next")
    return saida


def leads_da_acao(acoes):
    """Quantos leads o Meta contou numa linha de insights."""
    a = {x["action_type"]: float(x["value"]) for x in acoes or []}
    for tipo in ("lead", "onsite_conversion.lead_grouped", "offsite_conversion.fb_pixel_lead"):
        if tipo in a:
            return int(a[tipo])
    return 0


def meta_anuncios(env, inicio, fim):
    """Campanhas, criativos, gasto e leads por criativo por dia, e (se houver permissão)
    o anúncio de origem de cada lead de formulário."""
    token, conta = env.get("META_TOKEN"), env.get("META_CONTA")
    if not token:
        return None
    campanhas = {c["id"]: {"nome": c["name"], "status": c["effective_status"]}
                 for c in meta_get(token, f"{conta}/campaigns", {"fields": "name,effective_status", "limit": 200})}
    ads = meta_get(token, f"{conta}/ads", {
        "fields": "name,effective_status,campaign_id,creative{thumbnail_url,object_story_spec}",
        "limit": 100,
    })
    anuncios, form_ids = {}, set()
    for a in ads:
        cr = a.get("creative") or {}
        forms = set(__import__("re").findall(r'"lead_gen_form_id":\s*"(\d+)"', json.dumps(cr)))
        form_ids |= forms
        anuncios[a["id"]] = {"nome": a["name"], "camp": a["campaign_id"], "status": a["effective_status"],
                             "thumb": cr.get("thumbnail_url")}
    linhas, ini = [], inicio
    while ini <= fim:  # de 30 em 30 dias, senão o Meta recusa por excesso de dados
        ate = min(fim, ini + dt.timedelta(days=29))
        linhas += meta_get(token, f"{conta}/insights", {
            "fields": "ad_id,campaign_id,spend,actions",
            "level": "ad", "time_increment": 1, "limit": 500,
            "time_range": json.dumps({"since": ini.isoformat(), "until": ate.isoformat()}),
        })
        ini = ate + dt.timedelta(days=1)
    diario = [[l["date_start"], l["ad_id"], round(float(l.get("spend", 0)), 2), leads_da_acao(l.get("actions"))]
              for l in linhas if float(l.get("spend", 0)) > 0 or leads_da_acao(l.get("actions"))]
    for l in linhas:  # anúncios antigos que já não aparecem na lista
        anuncios.setdefault(l["ad_id"], {"nome": "(anúncio removido)", "camp": l["campaign_id"], "status": "", "thumb": None})
        campanhas.setdefault(l["campaign_id"], {"nome": "(campanha removida)", "status": ""})

    # Lead a lead, de qual anúncio veio (precisa da permissão leads_retrieval)
    leads_meta, permissao = [], True
    for f in form_ids:
        try:
            for x in meta_get(token, f"{f}/leads", {"fields": "created_time,ad_id,campaign_id", "limit": 500}):
                leads_meta.append({"t": dt.datetime.fromisoformat(x["created_time"].replace("+0000", "+00:00")).timestamp(),
                                   "ad": x.get("ad_id"), "camp": x.get("campaign_id"), "form": f})
        except urllib.error.HTTPError:
            permissao = False
    return {"campanhas": campanhas, "anuncios": anuncios, "diario": diario,
            "leads_meta": leads_meta, "permissao_leads": permissao and bool(form_ids)}


# ---------------------------------------------------------------- tempo útil
def minutos_uteis(a, b):
    """Minutos de expediente entre dois instantes (seg a sex, 9h às 18h)."""
    if b <= a:
        return 0.0
    a, b = a.astimezone(TZ), b.astimezone(TZ)
    total, dia = 0.0, a.date()
    while dia <= b.date():
        if dia.weekday() < 5:
            ini = dt.datetime(dia.year, dia.month, dia.day, EXPEDIENTE[0], tzinfo=TZ)
            fim = dt.datetime(dia.year, dia.month, dia.day, EXPEDIENTE[1], tzinfo=TZ)
            s, e = max(a, ini), min(b, fim)
            if e > s:
                total += (e - s).total_seconds() / 60
        dia += dt.timedelta(days=1)
    return total


def fora_do_horario(t):
    t = t.astimezone(TZ)
    return t.weekday() >= 5 or not (EXPEDIENTE[0] <= t.hour < EXPEDIENTE[1])


def ts(x):
    return dt.datetime.fromtimestamp(x, TZ)



# ---------------------------------------------------------------- coleta
def gerar(env):
    k = Kommo(env["KOMMO_SUBDOMINIO"], env["KOMMO_TOKEN"])
    agora = dt.datetime.now(TZ)
    hoje = agora.date()
    inicio_d = hoje - dt.timedelta(days=DIAS_HISTORICO)
    inicio = dt.datetime.combine(inicio_d, dt.time(), TZ)

    print("Lendo leads do funil Meros Aceleradora…")
    leads = k.todos("leads", "leads", {
        "filter[pipeline_id]": FUNIL_ID,
        "filter[updated_at][from]": int(inicio.timestamp()),
    })
    # Leads que ainda estão em "Não triados" não aparecem na lista normal: busca um a um.
    vistos = {l["id"] for l in leads}
    nao_triados = k.todos("leads/unsorted", "unsorted", {"filter[pipeline_id]": FUNIL_ID})
    for u in nao_triados:
        for ref in u.get("_embedded", {}).get("leads", []):
            if ref["id"] not in vistos and u.get("created_at", 0) >= inicio.timestamp():
                leads.append(k.get(f"leads/{ref['id']}"))
                vistos.add(ref["id"])
                time.sleep(0.15)

    def tem_etiqueta(l):
        return any(t["id"] == ETIQUETA_ID for t in l.get("_embedded", {}).get("tags", []))
    do_anuncio = [l for l in leads if tem_etiqueta(l) and l["created_at"] >= inicio.timestamp()]
    print(f"  {len(leads)} leads no funil, {len(do_anuncio)} com a etiqueta do anúncio")

    # histórico de etapas e mensagens, só dos leads do anúncio (de 10 em 10)
    eventos = {}
    ids = [l["id"] for l in do_anuncio]
    if ids:
        print("Lendo histórico de etapas e mensagens…")
    for i in range(0, len(ids), 10):
        evs = k.todos("events", "events", {
            "filter[entity]": "lead",
            "filter[entity_id][]": ids[i:i + 10],
            "filter[type][]": ["lead_status_changed", "outgoing_chat_message", "outgoing_call"],
        }, limite=100)
        for e in evs:
            eventos.setdefault(e["entity_id"], []).append(e)
        time.sleep(0.15)

    def nivel(lead):
        n = NIVEL_ETAPA.get(lead["status_id"], 0)
        for e in eventos.get(lead["id"], []):
            if e["type"] == "lead_status_changed":
                for v in e.get("value_after") or []:
                    st = (v.get("lead_status") or {}).get("id")
                    n = max(n, NIVEL_ETAPA.get(st, 0))
        if n < 1 and FATURAMENTO_QUALIFICA and campo(lead, CAMPO_FATURAMENTO) in FATURAMENTO_QUALIFICA:
            n = 1
        return n

    def resposta(lead):
        # O relógio começa quando o lead entra no Kommo (envio do formulário ou 1ª mensagem)
        # e para no 1º contato do time: mensagem enviada ou ligação feita.
        inicio_l = ts(lead["created_at"])
        saidas = sorted(e["created_at"] for e in eventos.get(lead["id"], [])
                        if e["type"] in ("outgoing_chat_message", "outgoing_call")
                        and e["created_at"] >= lead["created_at"])
        minutos = round(minutos_uteis(inicio_l, ts(saidas[0])), 1) if saidas else None
        return minutos, fora_do_horario(inicio_l)

    print("Lendo campanhas e criativos no Meta Ads…")
    try:
        meta = meta_anuncios(env, inicio_d, hoje)
    except Exception as e:
        print("  campanhas indisponíveis:", e)
        meta = None
    if meta and not meta["permissao_leads"]:
        print("  sem permissão leads_retrieval: qualificados por criativo ficam em branco")

    # Liga cada lead do Kommo ao lead do Meta enviado no mesmo instante (até 10 min de diferença)
    livres = sorted(meta["leads_meta"], key=lambda x: x["t"]) if meta else []
    def origem(lead):
        melhor = None
        for m in livres:
            dif = abs(m["t"] - lead["created_at"])
            if dif <= 600 and (melhor is None or dif < abs(melhor["t"] - lead["created_at"])):
                melhor = m
        if melhor:
            livres.remove(melhor)
            return melhor["ad"], melhor["camp"]
        return None, None

    lista_leads = []
    for l in sorted(do_anuncio, key=lambda l: l["created_at"]):
        minutos, fora = resposta(l)
        ad, camp = origem(l)
        lista_leads.append({"d": ts(l["created_at"]).date().isoformat(), "nivel": nivel(l),
                            "min": minutos, "fora": fora, "ad": ad, "camp": camp})

    # vendas ganhas no funil (todas as origens), para "vendas por canal".
    # Canal = campo "Canal de aquisição"; se estiver vazio e o lead tiver a etiqueta do anúncio, conta como Tráfego.
    vendas = []
    for l in leads:
        if l["status_id"] == 142 and l.get("closed_at") and l["closed_at"] >= inicio.timestamp():
            canal = campo(l, CAMPO_CANAL) or ("Tráfego" if tem_etiqueta(l) else "Sem canal")
            vendas.append({"d": ts(l["closed_at"]).date().isoformat(), "canal": canal,
                           "valor": l.get("price") or 0})

    print("Lendo investimento no Meta Ads…")
    try:
        gasto = meta_gasto_por_dia(env, inicio_d, hoje)
        if gasto is None:
            print("  sem token do Meta ainda: investimento fica em branco")
    except Exception as e:
        print("  Meta Ads indisponível:", e)
        gasto = None

    return {"gerado_em": agora.isoformat(), "demo": False, "desde": inicio_d.isoformat(),
            "leads": sorted(lista_leads, key=lambda x: x["d"]),
            "vendas": sorted(vendas, key=lambda x: x["d"]), "gasto": gasto,
            "meta": {k: v for k, v in meta.items() if k != "leads_meta"} if meta else None}


# ---------------------------------------------------------------- demonstração
def gerar_demo():
    random.seed(7)
    hoje = dt.datetime.now(TZ).date()
    leads, vendas, gasto = [], [], {}
    for i in range(120):
        dia = hoje - dt.timedelta(days=i)
        gasto[dia.isoformat()] = round(random.uniform(330, 480), 2)
        for _ in range(random.randint(5, 13)):
            r = random.random()
            nivel = 4 if r < .03 else 3 if r < .09 else 2 if r < .14 else 1 if r < .31 else 0
            m = random.choice([random.uniform(0, 5)] * 5 + [random.uniform(5, 30), random.uniform(30, 120), random.uniform(120, 400)])
            leads.append({"d": dia.isoformat(), "nivel": nivel,
                          "min": None if random.random() < .04 else round(m, 1), "fora": random.random() < .25})
            if nivel == 4:
                vendas.append({"d": dia.isoformat(), "canal": "Tráfego", "valor": 1800})
        if random.random() < .08:
            vendas.append({"d": dia.isoformat(), "canal": random.choice(["Instagram", "Indicação"]),
                           "valor": random.choice([0, 2000])})
    return {"gerado_em": dt.datetime.now(TZ).isoformat(), "demo": True,
            "desde": (hoje - dt.timedelta(days=119)).isoformat(),
            "leads": sorted(leads, key=lambda x: x["d"]), "vendas": vendas, "gasto": gasto}


if __name__ == "__main__":
    demo = "--demo" in sys.argv
    dados = gerar_demo() if demo else gerar(carregar_env())
    with open(os.path.join(AQUI, "dados.js"), "w") as f:
        f.write("window.DADOS = " + json.dumps(dados, ensure_ascii=False) + ";\n")
    print("Pronto:", "dados de DEMONSTRAÇÃO" if demo else "dados reais", "gravados em dados.js")
