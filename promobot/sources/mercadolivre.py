"""Ofertas do Mercado Livre pela API oficial (api.mercadolibre.com).

A página pública de ofertas e a busca /sites/MLB/search passaram a bloquear
acesso automatizado (login obrigatório / 403). O caminho que funciona é:

1. /highlights/MLB/category/{categoria}  -> mais vendidos de cada categoria
2. /products/{id}                       -> nome, fotos, link e o vencedor da
                                           "buy box" (preço atual e preço "de")

Precisa de um app em developers.mercadolivre.com.br.
Secrets: ML_CLIENT_ID e ML_CLIENT_SECRET (obrigatórios);
ML_REFRESH_TOKEN (opcional — se existir, é usado e renovado sozinho).
"""
from __future__ import annotations

import logging
import re
import time

import requests

from ..config import env
from ..models import Deal
from ..secrets_store import save_secret

log = logging.getLogger(__name__)
API = "https://api.mercadolibre.com"
MAX_PRODUTOS_POR_CATEGORIA = 20


class MLAuthError(RuntimeError):
    pass


# ---------------------------------------------------------------- token
def _token() -> str:
    cid, secret, refresh = env("ML_CLIENT_ID"), env("ML_CLIENT_SECRET"), env("ML_REFRESH_TOKEN")
    if not (cid and secret):
        raise MLAuthError("ML_CLIENT_ID / ML_CLIENT_SECRET não configurados")
    if refresh:
        data = {"grant_type": "refresh_token", "client_id": cid, "client_secret": secret, "refresh_token": refresh}
    else:
        data = {"grant_type": "client_credentials", "client_id": cid, "client_secret": secret}
    r = requests.post(f"{API}/oauth/token", data=data, headers={"Accept": "application/json"}, timeout=30)
    if r.status_code != 200:
        raise MLAuthError(f"falha ao obter token ({r.status_code}): {r.text[:300]}")
    body = r.json()
    if refresh and body.get("refresh_token") and body["refresh_token"] != refresh:
        save_secret("ML_REFRESH_TOKEN", body["refresh_token"])
    return body["access_token"]


class _Client:
    def __init__(self, token: str):
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})
        self.chamadas = 0
        self.status: dict[int, int] = {}
        self.exemplo_erro = ""

    def get(self, path: str, **params):
        for tentativa in range(3):
            self.chamadas += 1
            r = self.s.get(f"{API}{path}", params=params or None, timeout=30)
            if r.status_code == 429:
                time.sleep(2 + tentativa * 3)
                continue
            self.status[r.status_code] = self.status.get(r.status_code, 0) + 1
            if r.status_code >= 400:
                log.debug("ML %s -> %s", path, r.status_code)
                if not self.exemplo_erro:
                    self.exemplo_erro = f"{path} -> {r.status_code} {r.text[:200]}"
                return None
            return r.json()
        return None


# ---------------------------------------------------------------- parsing
def _hi_res(url: str) -> str:
    url = (url or "").replace("http://", "https://")
    return re.sub(r"-[A-Z]\.(jpg|webp|png)$", r"-O.jpg", url)


def parse_highlights(data: dict | None) -> list[tuple[str, int]]:
    """Retorna [(product_id, posição)] só dos itens do tipo PRODUCT."""
    out = []
    for c in (data or {}).get("content", []):
        if c.get("type", "PRODUCT") == "PRODUCT" and c.get("id"):
            out.append((c["id"], int(c.get("position") or len(out) + 1)))
    return out


def parse_sale_price(sp: dict | None) -> tuple[float | None, float | None]:
    """/items/{id}/sale_price -> (preço atual, preço "de")."""
    if not sp:
        return None, None
    return sp.get("amount"), sp.get("regular_amount")


def parse_product_items(data: dict | None) -> dict:
    """/products/{id}/items -> o anúncio mais barato, no formato do buy_box_winner."""
    res = [r for r in (data or {}).get("results", []) if r.get("price")]
    return min(res, key=lambda r: r["price"]) if res else {}


def parse_product(p: dict | None, posicao: int, categoria: str, preco_extra: tuple | None = None) -> Deal | None:
    if not p:
        return None
    bb = p.get("buy_box_winner") or {}
    preco = bb.get("price")
    original = bb.get("original_price")
    if preco_extra and preco_extra[0] and preco_extra[1]:
        preco, original = preco_extra
    if not preco or not original or original <= preco:
        return None
    pics = p.get("pictures") or []
    imagem = _hi_res(pics[0].get("url") or pics[0].get("secure_url", "")) if pics else ""
    pid = p.get("id", "")
    marca = next((a.get("value_name") for a in (p.get("attributes") or [])
                  if a.get("id") == "BRAND" and a.get("value_name")), "")
    link = p.get("permalink") or f"https://www.mercadolivre.com.br/p/{pid}"
    return Deal(
        loja="Mercado Livre",
        id=pid,
        titulo=p.get("name", "").strip(),
        preco=float(preco),
        preco_original=float(original),
        imagem=imagem,
        url=link,
        categoria=categoria,
        frete_gratis=bool((bb.get("shipping") or {}).get("free_shipping")),
        popularidade=max(0, 60 - posicao) * 2,  # posição no ranking de mais vendidos
        extras={"fonte": "api_highlights", "item_id": bb.get("item_id"), "posicao": posicao, "marca": marca,
                "fotos": [_hi_res(x.get("url") or x.get("secure_url", "")) for x in pics[:5]]},
    )


def fotos_produto(pid: str, limite: int = 5) -> list[str]:
    """URLs das fotos de um produto (para montar o Reel)."""
    try:
        p = _Client(_token()).get(f"/products/{pid}") or {}
    except MLAuthError as e:
        log.warning("ML fotos: %s", e)
        return []
    return [_hi_res(x.get("url") or x.get("secure_url", "")) for x in (p.get("pictures") or [])[:limite]]


def diagnostico(categoria: str = "MLB1000", n: int = 3) -> None:
    """Mostra no log onde estão vídeos/clips nos dados de alguns produtos."""
    import json as _json

    cli = _Client(_token())
    prods = parse_highlights(cli.get(f"/highlights/MLB/category/{categoria}"))[:n]
    for pid, _ in prods:
        p = cli.get(f"/products/{pid}") or {}
        bb = p.get("buy_box_winner") or {}
        iid = bb.get("item_id")
        log.info("PRODUTO %s chaves=%s", pid, sorted(p.keys()))
        for k, v in p.items():
            if re.search(r"video|clip|media|short", k, re.I):
                log.info("  produto.%s = %s", k, _json.dumps(v, ensure_ascii=False)[:400])
        log.info("  buy_box chaves=%s", sorted(bb.keys()))
        for path in (f"/items/{iid}", f"/items/{iid}/clips", f"/items/{iid}/videos", f"/products/{pid}/clips",
                     f"/marketplace/items/{iid}/clips", f"/clips/items/{iid}"):
            if not iid and "items" in path:
                continue
            r = cli.s.get(f"{API}{path}", timeout=30)
            corpo = r.text[:300].replace("\n", " ")
            achou = re.findall(r'"([^"]*(?:video|clip)[^"]*)"\s*:', r.text, re.I)[:10]
            log.info("  GET %s -> %s chaves_video=%s corpo=%s", path, r.status_code, achou, corpo if r.status_code < 400 else "")


# ---------------------------------------------------------------- coleta
MAX_PRODUTOS_POR_SUBCATEGORIA = 10


def _coletar(cli: _Client, cat_id: str, cat_nome: str, raiz: str, limite: int, vistos: set[str], deals: list[Deal],
             sub: bool = False) -> int:
    produtos = parse_highlights(cli.get(f"/highlights/MLB/category/{cat_id}"))
    achados = 0
    for pid, pos in produtos[:limite]:
        if pid in vistos:
            continue
        vistos.add(pid)
        p = cli.get(f"/products/{pid}")
        if not p:
            continue
        bb = p.get("buy_box_winner") or {}
        if not bb and not getattr(cli, "_mostrou", False):
            cli._mostrou = True
            log.warning("ML produto sem buy box %s: status=%s chaves=%s price_range=%s", pid, p.get("status"),
                        sorted(p.keys())[:40], p.get("buy_box_winner_price_range"))
        extra = None
        if not (bb.get("price") and bb.get("original_price")):
            if not bb:  # sem buy box: pega o anúncio mais barato do produto
                bb = parse_product_items(cli.get(f"/products/{pid}/items"))
                p = {**p, "buy_box_winner": bb}
            if bb.get("item_id") and not bb.get("original_price"):
                extra = parse_sale_price(cli.get(f"/items/{bb['item_id']}/sale_price", context="channel_marketplace"))
        d = parse_product(p, pos, cat_nome, extra)
        if d:
            d.extras["cat_raiz"] = raiz
            d.extras["subcategoria"] = sub
            deals.append(d)
            achados += 1
    log.info("ML %s (%s): %s mais vendidos, %s com desconto", cat_nome, cat_id, len(produtos), achados)
    return achados


def subcategorias(cli: _Client, cat_id: str, n: int) -> list[tuple[str, str]]:
    info = cli.get(f"/categories/{cat_id}") or {}
    filhos = info.get("children_categories") or []
    filhos.sort(key=lambda c: c.get("total_items_in_this_category") or 0, reverse=True)
    return [(c["id"], c.get("name", c["id"])) for c in filhos[:n] if c.get("id")]


def fetch(categorias: dict[str, str], explorar: dict[str, int] | None = None) -> list[Deal]:
    try:
        cli = _Client(_token())
    except MLAuthError as e:
        log.error("Mercado Livre: %s", e)
        return []
    deals: list[Deal] = []
    vistos: set[str] = set()
    for cat_id, cat_nome in categorias.items():
        _coletar(cli, cat_id, cat_nome, cat_id, MAX_PRODUTOS_POR_CATEGORIA, vistos, deals)
    for raiz, n in (explorar or {}).items():
        for sub_id, sub_nome in subcategorias(cli, raiz, n):
            _coletar(cli, sub_id, sub_nome, raiz, MAX_PRODUTOS_POR_SUBCATEGORIA, vistos, deals, sub=True)
    log.info("ML: %s ofertas com desconto (%s chamadas à API)", len(deals), cli.chamadas)
    if len(deals) < 10:
        log.warning("ML: só %s ofertas. Respostas da API: %s. Exemplo de erro: %s", len(deals), cli.status, cli.exemplo_erro)
    return deals


def atualizar(deals: list[Deal]) -> list[Deal]:
    """Confere de novo o preço atual de ofertas antigas (para o carrossel da semana)."""
    try:
        cli = _Client(_token())
    except MLAuthError as e:
        log.error("Mercado Livre: %s", e)
        return []
    out = []
    for d in deals:
        p = cli.get(f"/products/{d.id}")
        if not p:
            continue
        bb = p.get("buy_box_winner") or {}
        extra = None
        if bb.get("item_id") and not bb.get("original_price"):
            extra = parse_sale_price(cli.get(f"/items/{bb['item_id']}/sale_price", context="channel_marketplace"))
        novo = parse_product(p, int(d.extras.get("posicao") or 10), d.categoria, extra)
        if novo:
            novo.extras = {**d.extras, **novo.extras, "posicao": d.extras.get("posicao")}
            novo.link_afiliado = d.link_afiliado
            out.append(novo)
    return out


def _norm(t: str) -> str:
    import unicodedata
    return unicodedata.normalize("NFKD", (t or "").lower()).encode("ascii", "ignore").decode()


def _tem(nome: str, termo: str) -> bool:
    """Palavra inteira no nome; 'ps5|playstation 5' aceita qualquer uma das opções."""
    n = _norm(nome)
    return any(re.search(rf"\b{re.escape(_norm(t.strip()))}\b", n) for t in termo.split("|") if t.strip())


def produto_por_id(pid: str, item_id: str = "", preco_manual: float | None = None, categoria: str = "Games") -> Deal | None:
    """Produto do catálogo pelo código (MLB…) da página /p/; item_id = anúncio (wid) se não houver buy box."""
    aviso = logging.getLogger("promobot.aviso")
    cli = _Client(_token())
    p = cli.get(f"/products/{pid}")
    if not p:
        aviso.info("produto %s não encontrado", pid)
        return None
    bb = p.get("buy_box_winner") or parse_product_items(cli.get(f"/products/{pid}/items")) or {}
    preco, original = bb.get("price"), bb.get("original_price")
    iid = bb.get("item_id") or item_id
    if iid and (not preco or not original):
        sp = cli.get(f"/items/{iid}/sale_price", context="channel_marketplace") or {}
        preco = preco or sp.get("amount")
        original = original or sp.get("regular_amount")
    if iid and not preco:
        for path, params in ((f"/items/{iid}/sale_price", {}), (f"/items/{iid}/prices", {}), (f"/items/{iid}", {}),
                             ("/items", {"ids": iid, "attributes": "price,original_price,status"})):
            r = cli.s.get(f"{API}{path}", params=params or None, timeout=30)
            aviso.info("diag %s -> %s %s", path, r.status_code, r.text[:160].replace("\n", " "))
            if r.status_code == 200:
                j = r.json()
                j = j[0].get("body", {}) if isinstance(j, list) and j else j
                preco = preco or j.get("amount") or j.get("price") or next(
                    (x.get("amount") for x in j.get("prices", []) if x.get("type") == "standard"), None)
                original = original or j.get("regular_amount") or j.get("original_price")
                if preco:
                    break
    if not preco and preco_manual:
        preco = preco_manual  # preço informado à mão (anúncio que a API não deixa ler)
    aviso.info("produto %s | %s | preço=%s de=%s | item=%s", pid, p.get("name"), preco, original, iid)
    if not preco:
        return None
    original = max(original or preco, preco)
    d = parse_product({**p, "buy_box_winner": {**bb, "price": preco, "original_price": original + 0.0001, "item_id": iid}}, 1, categoria)
    if d and d.preco_original - d.preco < 0.01:
        d.preco_original = d.preco
    return d


def buscar_produto(busca: str, exigir: list[str], preco_manual: float | None = None) -> Deal | None:
    """Procura um produto no catálogo do ML e devolve o anúncio vencedor (aceita sem desconto)."""
    if busca.upper().startswith("MLB"):  # códigos diretos: "MLB74108173" ou "MLB74108173,MLB7413456100"
        ids = [x.strip().upper() for x in busca.split(",")]
        return produto_por_id(ids[0], ids[1] if len(ids) > 1 else "", preco_manual)
    cli = _Client(_token())
    r = cli.s.get(f"{API}/products/search", params={"status": "active", "site_id": "MLB", "q": busca, "limit": 20}, timeout=30)
    if r.status_code != 200:
        log.error("ML /products/search -> %s: %s", r.status_code, r.text[:200])
    res = r.json() if r.status_code == 200 else {}
    ids = [r.get("id") for r in res.get("results", []) if r.get("id")]
    aviso = logging.getLogger("promobot.aviso")
    aviso.info("ML busca '%s': %s produtos no catálogo (%s)", busca, len(ids), [r.get("name", "")[:40] for r in res.get("results", [])][:6])
    melhores = []
    for pid in ids[:15]:
        p = cli.get(f"/products/{pid}")
        if not p or not all(_tem(p.get("name", ""), x) for x in exigir):
            continue
        itens = None
        bb = p.get("buy_box_winner") or {}
        if not bb.get("price"):
            r_it = cli.s.get(f"{API}/products/{pid}/items", timeout=30)
            itens = r_it.json() if r_it.status_code == 200 else None
            bb = parse_product_items(itens)
            if not bb.get("price"):
                aviso.info("sem preço %s | status=%s | buy_box=%s | items=%s %s | price_range=%s", pid, p.get("status"),
                           p.get("buy_box_winner"), r_it.status_code, r_it.text[:150],
                           p.get("buy_box_winner_price_range"))
                continue
        preco, original = bb["price"], bb.get("original_price")
        if bb.get("item_id") and not original:
            _, original = parse_sale_price(cli.get(f"/items/{bb['item_id']}/sale_price", context="channel_marketplace"))
        p = {**p, "buy_box_winner": {**bb, "price": preco, "original_price": max(original or preco, preco) + 0.0001}}
        d = parse_product(p, 1, "Games")
        if d:
            if d.preco_original - d.preco < 0.01:
                d.preco_original = d.preco
            aviso.info("candidato %s | %s | R$ %.2f", pid, d.titulo[:70], d.preco)
            melhores.append(d)
    return min(melhores, key=lambda d: d.preco) if melhores else None
