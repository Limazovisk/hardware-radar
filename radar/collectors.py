from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import html
import re
import time
import unicodedata
from urllib.parse import quote_plus
import xml.etree.ElementTree as ET
from typing import Optional

from bs4 import BeautifulSoup
import httpx

from .db import SourceItem, WatchItem

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
}

_PRICE_RE = re.compile(
    r"R\$\s*([0-9]{1,3}(?:\.[0-9]{3})+|[0-9]{2,6})(?:,([0-9]{2}))?",
    re.IGNORECASE,
)
_COUPON_RE = re.compile(
    r"(?:cupom|c[oó]digo)\s*[:\-]?\s*([A-Z0-9][A-Z0-9_\-]{2,24})",
    re.IGNORECASE,
)

# Exclusões óbvias (0 chamadas de API)
_NON_HARDWARE_EXCLUSIONS = (
    "chave de windows",
    "chaves de windows",
    "gvgmall",
    "ativacao oem",
    "cupom esgotado",
    "cupons esgotados",
    "cupom ml",
    "seja muito bem vindo",
    "seja muito bem-vindo",
    "oculos de sol",
    "perfume",
    "tenis ",
    "camiseta",
    "sabao ",
    "fralda",
    "cerveja",
    "shampoo",
    "whey protein",
    "creatina",
    "chuteira",
    "sandalia",
    # Hardware claramente obsoleto
    "de tubo",
    "crt",
    "ddr2",
    "ddr3",
    "gt 210",
    "g210",
    "gt 610",
    "gt 710",
    "hd ide",
)

# Termos fortes de hardware e periféricos (após normalização sem acentos e minúscula)
_HARDWARE_TERMS_RE = re.compile(
    r"\b("
    r"rtx|gtx|radeon|rx\s*\d{3,4}|arc\s*[ab]\d{3}|placa\s+de\s+video|gpu|"
    r"ryzen|core\s*i[3579]|core\s+ultra|intel\s+core|processador|cpu|xeon|"
    r"ddr4|ddr5|memoria\s+ram|ram\s+\d+gb|sodimm|udimm|"
    r"ssd|nvme|m\.2|sata\s+iii|hd\s+\d+tb|"
    r"placa\s+mae|placa\-mae|motherboard|b550|b650|b760|b850|a520|a620|x570|x670|x870|h610|z790|z890|am4|am5|lga\s*1700|lga\s*1851|"
    r"fonte|80\s*plus|modular|psu|"
    r"gabinete|mid\s*tower|full\s*tower|aquario|water\s*cooler|air\s*cooler|fan\s+\d+mm|cooler|"
    r"monitor|mouse|teclado|mecanico|headset|fone\s+de\s+ouvido|fone\s+gamer|microfone|webcam|mousepad|controle\s+gamer"
    r")\b",
    re.IGNORECASE,
)


_IGNORED_LINK_DOMAINS = (
    "t.me/",
    "telegram.me/",
    "whatsapp.com/",
    "linktr.ee/",
    "instagram.com/",
    "youtube.com/",
    "youtu.be/",
    "tiktok.com/",
    "twitter.com/",
    "x.com/",
    "discord.gg/",
    "discord.com/",
)

_COUPON_CTX_MARKERS = (
    "resgate",
    "resgatem",
    "cupom",
    "cupons",
    "desta pagina",
    "dessa pagina",
    "link do carrinho",
    "carrinho",
    "todos os cupons",
)

_PRODUCT_CTX_MARKERS = (
    "link do produto",
    "link produto",
    "produto:",
    "compre aqui",
    "comprar",
    "oferta",
    "link:",
)

_PRODUCT_URL_DOMAINS = (
    "benchpromos.com.br/promocao",
    "kabum.com.br",
    "pichau.com.br",
    "terabyteshop.com.br",
    "amzn.to",
    "amazon.com.br",
    "mercadolivre.com.br",
    "meli.la",
    "tidd.ly",
    "ofertei.net",
)

_FOOTER_CTX_MARKERS = (
    "mais grupos",
    "todas as redes",
    "link geral",
    "nosso grupo",
    "entre no grupo",
    "canal de ofertas",
)


@dataclass
class RawOffer:
    offer_hash: str
    source: str
    title: str
    raw_text: str
    price_brl: Optional[float]
    coupon: Optional[str]
    url: str
    post_url: str
    coupon_url: Optional[str] = None
    all_links: list[str] = field(default_factory=list)


def normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    no_accents = "".join(c for c in nfkd if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", no_accents).lower().strip()


def extract_price_brl(text: str) -> Optional[float]:
    """Extrai o menor preço razoável em R$ encontrado no texto (ex: à vista vs parcelado)."""
    prices: list[float] = []
    for match in _PRICE_RE.finditer(text):
        whole = match.group(1).replace(".", "")
        cents = match.group(2) or "00"
        try:
            val = float(f"{whole}.{cents}")
            # Ignora valores muito baixos que costumam ser parcelas (ex: "6x R$ 53")
            prefix = text[max(0, match.start() - 12) : match.start()].lower()
            if re.search(r"\d+\s*x\s*(?:de)?\s*$", prefix):
                continue
            if val >= 20.0:
                prices.append(val)
        except ValueError:
            continue
    return min(prices) if prices else None


def extract_coupon(text: str) -> Optional[str]:
    m = _COUPON_RE.search(text)
    if not m:
        return None
    code = m.group(1).strip()
    if code.lower() in {"esgotado", "acabou", "ativo", "gratis", "frete"}:
        return None
    return code


def make_offer_hash(source: str, unique_key: str) -> str:
    return hashlib.sha256(f"{source}::{unique_key}".encode("utf-8")).hexdigest()[:24]


def classify_offer_links(
    full_text: str,
    links: list[str],
    fallback_url: str,
) -> tuple[str, Optional[str]]:
    """
    Separa o link principal do produto do link de página de cupom (Shopee/ML etc.)
    e descarta links de rodapé, redes sociais ou convites de grupo.
    Analisa o segmento de texto imediatamente anterior a cada link (entre o link anterior e o atual).
    """
    unique_links: list[str] = []
    seen_href: set[str] = set()
    for raw_href in links:
        href = raw_href.strip()
        if not href.startswith("http"):
            continue
        low = href.lower()
        if any(dom in low for dom in _IGNORED_LINK_DOMAINS):
            continue
        if href in seen_href:
            continue
        seen_href.add(href)
        unique_links.append(href)

    if not unique_links:
        return fallback_url, None

    # Localiza as posições de cada link no texto para analisar o segmento imediatamente anterior
    positions: list[tuple[str, int, int]] = []
    search_from = 0
    for href in unique_links:
        idx = full_text.find(href, search_from)
        if idx == -1:
            idx = full_text.find(href)
        if idx != -1:
            positions.append((href, idx, idx + len(href)))
            search_from = max(search_from, idx + len(href))
        else:
            positions.append((href, -1, -1))

    coupon_candidates: list[str] = []
    explicit_product_candidates: list[str] = []
    non_coupon_candidates: list[str] = []

    prev_end = 0
    for href, start, end in positions:
        low_href = href.lower()
        if start != -1:
            seg_raw = full_text[max(prev_end, start - 100) : start]
            prev_end = max(prev_end, end)
        else:
            seg_raw = ""
        seg_norm = normalize_text(seg_raw)

        # Ignora links claramente de rodapé/redes (ex: "Mais grupos de ofertas e cupons: https://nerdofert...")
        if any(m in seg_norm for m in _FOOTER_CTX_MARKERS):
            continue

        # Detecta contexto explícito de produto (inclui seta para baixo / carrinho de compra no texto cru)
        has_prod_emoji = ("\u2b07" in seg_raw) or ("\U0001f6d2" in seg_raw)
        has_prod_marker = any(m in seg_norm for m in _PRODUCT_CTX_MARKERS) or has_prod_emoji
        is_prod_domain = any(d in low_href for d in _PRODUCT_URL_DOMAINS)

        # Detecta contexto de página de cupom / carrinho
        is_coupon_ctx = any(m in seg_norm for m in _COUPON_CTX_MARKERS)

        # Se a mesma frase contiver "cupom" e depois "link do produto" / "⬇️" antes do link,
        # o marcador mais próximo do link vence.
        if is_coupon_ctx and (has_prod_marker or has_prod_emoji):
            last_coupon = max((seg_norm.rfind(m) for m in _COUPON_CTX_MARKERS), default=-1)
            last_prod = max((seg_norm.rfind(m) for m in _PRODUCT_CTX_MARKERS), default=-1)
            if has_prod_emoji:
                last_prod = max(last_prod, seg_raw.rfind("\u2b07"), seg_raw.rfind("\U0001f6d2"))
            if last_prod > last_coupon:
                is_coupon_ctx = False

        # Domínios diretos de loja raramente são apenas página de cupom (salvo se disser explicitamente "resgate")
        if is_prod_domain and not ("resgate" in seg_norm or "resgatem" in seg_norm):
            is_coupon_ctx = False

        if is_coupon_ctx:
            coupon_candidates.append(href)
        else:
            non_coupon_candidates.append(href)
            if has_prod_marker or is_prod_domain:
                explicit_product_candidates.append(href)

    coupon_url = coupon_candidates[0] if coupon_candidates else None

    if explicit_product_candidates:
        product_url = next(
            (u for u in explicit_product_candidates if u != coupon_url),
            explicit_product_candidates[0],
        )
    elif non_coupon_candidates:
        product_url = next(
            (u for u in non_coupon_candidates if u != coupon_url),
            non_coupon_candidates[0],
        )
    elif len(unique_links) > 1:
        product_url = unique_links[-1]
    else:
        product_url = unique_links[0]

    if coupon_url == product_url:
        coupon_url = None

    return product_url, coupon_url


def _is_shopee_coupon_dest(location: str) -> bool:
    low = location.lower()
    return (
        "/m/" in low
        or "/voucher" in low
        or "cupom-de-desconto" in low
        or "cupom" in low.split("?")[0]
    )


async def _resolve_shopee_redirect(client: httpx.AsyncClient, url: str) -> str:
    try:
        resp = await client.get(
            url,
            headers=BROWSER_HEADERS,
            follow_redirects=False,
            timeout=4.0,
        )
        loc = resp.headers.get("Location") or resp.headers.get("location") or ""
        return loc
    except Exception:
        return ""


async def verify_shopee_links(offer: RawOffer) -> None:
    """
    Dupla proteção real para links encurtados s.shopee.com.br:
    inspeciona o header Location (HTTP 301/302) e garante que links de página de cupom
    (/m/..., /voucher, cupom-de-desconto) nunca fiquem em offer.url ("Abrir produto").
    """
    candidates: list[str] = []
    for u in [offer.url, offer.coupon_url or ""] + list(offer.all_links or []):
        if u and "s.shopee.com.br" in u.lower() and u not in candidates:
            candidates.append(u)
    if not candidates:
        return

    product_links: list[str] = []
    coupon_links: list[str] = []
    async with httpx.AsyncClient(follow_redirects=False) as client:
        locations = await asyncio.gather(
            *(_resolve_shopee_redirect(client, u) for u in candidates),
            return_exceptions=True,
        )

    for u, loc in zip(candidates, locations):
        if isinstance(loc, str) and loc:
            if _is_shopee_coupon_dest(loc):
                coupon_links.append(u)
            else:
                product_links.append(u)

    if coupon_links and not offer.coupon_url:
        offer.coupon_url = coupon_links[0]

    # Se o link principal escolhido caiu em /m/ ou cupom, promove o link real de produto
    if offer.url in coupon_links:
        other_non_coupon = [
            u
            for u in (product_links + [x for x in offer.all_links if x not in coupon_links])
            if u and u not in coupon_links
        ]
        if offer.coupon_url != offer.url:
            offer.coupon_url = offer.url
        if other_non_coupon:
            offer.url = other_non_coupon[0]
            print(f"[Shopee] Redirect corrigido para produto: {offer.url}", flush=True)
        else:
            offer.url = offer.post_url
            print(f"[Shopee] Apenas cupom encontrado; fallback para post original: {offer.post_url}", flush=True)
    elif product_links and offer.url not in product_links and "s.shopee.com.br" in offer.url.lower():
        offer.url = product_links[0]

    if offer.coupon_url == offer.url:
        offer.coupon_url = None


async def fetch_olx_search(client: httpx.AsyncClient, url: str) -> list[RawOffer]:
    """
    Coleta anúncios recentes da OLX Brasil (todos os estados), exigindo Garantia da OLX / Entrega Fácil.
    """
    resp = await client.get(url, headers=BROWSER_HEADERS, timeout=10.0)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    offers: list[RawOffer] = []

    cards = soup.select("section.olx-adcard")
    for card in cards[:25]:
        card_text = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
        card_norm = normalize_text(card_text)

        # Exige Garantia da OLX / Entrega Fácil / OLX Pay
        if not any(
            badge in card_norm
            for badge in ("entrega facil", "garantia da olx", "garantia olx", "olx pay")
        ):
            continue

        link_el = card.select_one('a[href*=".olx.com.br/"]')
        if not link_el:
            continue
        href = (link_el.get("href") or "").strip()
        if not href.startswith("http"):
            continue

        title_el = card.select_one("h2")
        title = title_el.get_text(" ", strip=True) if title_el else ""
        if not title:
            title = (link_el.get("title") or "").strip()
        if not title or len(title) < 4:
            continue

        # Extrai o primeiro preço principal (ignorando parcelas "Nx de R$ ...")
        price: Optional[float] = None
        for m in _PRICE_RE.finditer(card_text):
            prefix = card_text[max(0, m.start() - 16) : m.start()].lower()
            if re.search(r"(\d+\s*x\s*(?:de)?|em\s+at[eé])\s*$", prefix):
                continue
            whole = m.group(1).replace(".", "")
            cents = m.group(2) or "00"
            try:
                val = float(f"{whole}.{cents}")
                if val >= 20.0:
                    price = val
                    break
            except ValueError:
                continue

        if price is None:
            continue

        id_match = re.search(r"-(\d{7,14})$", href.split("?")[0])
        ad_key = id_match.group(1) if id_match else href.split("?")[0]
        offer_hash = make_offer_hash("olx", ad_key)

        raw_text = (
            f"OLX Brasil [Garantia da OLX / Entrega Fácil]\n"
            f"{title}\n"
            f"Preço: R$ {price:,.2f}\n"
            f"Detalhes: {card_text[:450]}"
        )
        offers.append(
            RawOffer(
                offer_hash=offer_hash,
                source="OLX (Garantia)",
                title=title[:180],
                raw_text=raw_text[:1400],
                price_brl=price,
                coupon=None,
                url=href,
                post_url=href,
            )
        )

    return offers


async def fetch_kabum_category(
    client: httpx.AsyncClient, category_slug: str
) -> list[RawOffer]:
    """
    Consulta a API JSON oficial de catálogo da KaBuM! retornando apenas itens em estoque
    com oferta real de campanha ativa (`offer.price_with_discount < price_with_discount`) ou OpenBox.
    """
    api_url = (
        f"https://servicespub.prod.api.aws.grupokabum.com.br/catalog/v2/"
        f"products-by-category/{category_slug}?page_number=1&page_size=20&sort=most_searched"
    )
    resp = await client.get(api_url, headers=BROWSER_HEADERS, timeout=10.0)
    resp.raise_for_status()
    data = resp.json().get("data", [])
    offers: list[RawOffer] = []

    for item in data:
        item_id = str(item.get("id", "")).strip()
        attr = item.get("attributes") or {}
        if not item_id or not attr.get("available"):
            continue

        title = str(attr.get("title") or "").strip()
        base_pix = float(attr.get("price_with_discount") or attr.get("price") or 0)
        is_openbox = bool(attr.get("is_openbox"))
        offer_obj = attr.get("offer") if isinstance(attr.get("offer"), dict) else None

        offer_pix = 0.0
        offer_name = ""
        if offer_obj:
            offer_pix = float(
                offer_obj.get("price_with_discount") or offer_obj.get("price") or 0
            )
            offer_name = str(offer_obj.get("name") or "").strip()

        # Exige desconto real de campanha sobre o preço Pix normal, ou OpenBox
        real_disc = 0.0
        final_price = base_pix
        old_price = base_pix
        if offer_pix > 0 and base_pix > 0 and offer_pix < base_pix:
            real_disc = ((base_pix - offer_pix) / base_pix) * 100.0
            final_price = offer_pix
            old_price = base_pix

        if not ((real_disc >= 10.0) or is_openbox):
            continue
        if not title or final_price < 20.0:
            continue

        cond_tag = "OpenBox (seminovo/caixa aberta)" if is_openbox else "Novo"
        frete_tag = " | Frete grátis" if attr.get("has_free_shipping") else ""
        camp_tag = f" {offer_name}" if offer_name else ""
        disc_tag = f"{int(round(real_disc))}% OFF" if real_disc > 0 else "OpenBox"
        prod_url = f"https://www.kabum.com.br/produto/{item_id}"
        # Inclui preço inteiro no hash para re-alertar se o preço cair depois
        offer_hash = make_offer_hash("kabum", f"{item_id}:{int(final_price)}")

        raw_text = (
            f"KaBuM! [OFERTA{camp_tag} {disc_tag}] {title}\n"
            f"Preço no Pix: R$ {final_price:.2f} (antes R$ {old_price:.2f})\n"
            f"Condição: {cond_tag} | Em estoque{frete_tag}"
        )
        offers.append(
            RawOffer(
                offer_hash=offer_hash,
                source="KaBuM! (Direto)",
                title=title[:180],
                raw_text=raw_text[:1400],
                price_brl=final_price,
                coupon=None,
                url=prod_url,
                post_url=prod_url,
            )
        )

    return offers


async def fetch_guerradigital_category(
    client: httpx.AsyncClient, url: str
) -> list[RawOffer]:
    """
    Coleta produtos disponíveis em estoque da loja direta Guerra Digital (ignora esgotados).
    """
    resp = await client.get(url, headers=BROWSER_HEADERS, timeout=10.0)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    offers: list[RawOffer] = []

    for card in soup.select("div.item-product"):
        card_text = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
        card_norm = normalize_text(card_text)
        if "esgotado" in card_norm or "indisponivel" in card_norm:
            continue

        link_el = card.select_one('a[href*="/produtos/"]')
        if not link_el:
            continue
        href = (link_el.get("href") or "").strip()
        if not href.startswith("http"):
            continue

        # Extrai título evitando texto de selo/preço
        title_el = card.select_one(".item-name, .product-name, h2, h3, a[href*='/produtos/']")
        title = title_el.get_text(" ", strip=True) if title_el else card_text[:120]
        title = re.sub(r"\s+", " ", title).strip()
        if not title or len(title) < 6:
            continue

        price = extract_price_brl(card_text)
        if price is None or price < 20.0:
            continue

        offer_hash = make_offer_hash("guerradigital", f"{href.split('?')[0]}:{int(price)}")
        raw_text = f"Guerra Digital [Em estoque]\n{title}\nPreço à vista (Pix/Boleto): R$ {price:.2f}\n{card_text[:280]}"
        offers.append(
            RawOffer(
                offer_hash=offer_hash,
                source="Guerra Digital",
                title=title[:180],
                raw_text=raw_text[:1400],
                price_brl=price,
                coupon=None,
                url=href,
                post_url=href,
            )
        )
        if len(offers) >= 12:
            break

    return offers


async def fetch_telegram_channel(
    client: httpx.AsyncClient, channel: str
) -> list[RawOffer]:
    url = f"https://t.me/s/{channel}"
    resp = await client.get(url, headers={"User-Agent": USER_AGENT}, timeout=12.0)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    offers: list[RawOffer] = []

    for wrap in soup.select("div.tgme_widget_message"):
        post_id = wrap.get("data-post", "")
        text_div = wrap.select_one("div.tgme_widget_message_text")
        if not text_div:
            continue

        # Preserva quebras de linha para extrair titulo
        for br in text_div.find_all("br"):
            br.replace_with("\n")
        raw_text = html.unescape(text_div.get_text(" ", strip=False))
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw_text.splitlines()]
        lines = [ln for ln in lines if ln]
        if not lines:
            continue

        full_text = "\n".join(lines)
        # Escolhe a primeira linha informativa como titulo
        title = next(
            (ln for ln in lines if len(ln) >= 8 and not ln.startswith("http")),
            lines[0],
        )[:180]

        # Extrai links externos da oferta (classificando produto vs cupom e ignorando rodapé/redes)
        external_links: list[str] = []
        for a in text_div.find_all("a", href=True):
            href = a["href"].strip()
            if not href.startswith("http"):
                continue
            low = href.lower()
            if any(dom in low for dom in _IGNORED_LINK_DOMAINS):
                continue
            external_links.append(href)

        post_url = f"https://t.me/{post_id}" if post_id else url
        offer_url, coupon_url = classify_offer_links(full_text, external_links, post_url)
        price = extract_price_brl(full_text)
        coupon = extract_coupon(full_text)
        offer_hash = make_offer_hash(f"tg:@{channel}", post_id or title)

        offers.append(
            RawOffer(
                offer_hash=offer_hash,
                source=f"@{channel}",
                title=title,
                raw_text=full_text[:1400],
                price_brl=price,
                coupon=coupon,
                url=offer_url,
                post_url=post_url,
                coupon_url=coupon_url,
                all_links=external_links,
            )
        )

    return offers


async def fetch_rss_feed(client: httpx.AsyncClient, feed_url: str) -> list[RawOffer]:
    resp = await client.get(feed_url, headers={"User-Agent": USER_AGENT}, timeout=12.0)
    resp.raise_for_status()
    root = ET.fromstring(resp.text)
    offers: list[RawOffer] = []

    items = root.findall(".//item")
    if not items:
        # Suporte a Atom
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        items = root.findall(".//atom:entry", ns)

    for item in items[:25]:
        title = (item.findtext("title") or "").strip()
        desc = (
            item.findtext("description")
            or item.findtext("summary")
            or item.findtext("{http://www.w3.org/2005/Atom}summary")
            or ""
        )
        link = (item.findtext("link") or "").strip()
        if not link:
            link_el = item.find("{http://www.w3.org/2005/Atom}link")
            if link_el is not None:
                link = link_el.attrib.get("href", "")
        if not title:
            continue

        clean_desc = BeautifulSoup(desc, "html.parser").get_text(" ", strip=True)
        full_text = f"{title}\n{clean_desc}".strip()
        price = extract_price_brl(full_text)
        coupon = extract_coupon(full_text)
        offer_hash = make_offer_hash(f"rss:{feed_url}", link or title)

        offers.append(
            RawOffer(
                offer_hash=offer_hash,
                source=feed_url,
                title=title[:180],
                raw_text=full_text[:1400],
                price_brl=price,
                coupon=coupon,
                url=link or feed_url,
                post_url=link or feed_url,
            )
        )

    return offers


async def _fetch_single_source(
    client: httpx.AsyncClient,
    src: SourceItem,
    olx_sem: asyncio.Semaphore,
) -> list[RawOffer]:
    t0 = time.monotonic()
    try:
        if src.kind == "telegram":
            items = await fetch_telegram_channel(client, src.target)
        elif src.kind == "rss":
            items = await fetch_rss_feed(client, src.target)
        elif src.kind == "olx":
            async with olx_sem:
                items = await fetch_olx_search(client, src.target)
                await asyncio.sleep(0.35)
        elif src.kind == "kabum":
            items = await fetch_kabum_category(client, src.target)
        elif src.kind == "guerradigital":
            items = await fetch_guerradigital_category(client, src.target)
        else:
            items = []
        dt = time.monotonic() - t0
        print(f"[Coletor] {src.kind}:{src.target} -> {len(items)} itens ({dt:.1f}s)", flush=True)
        return items
    except Exception as exc:
        dt = time.monotonic() - t0
        print(f"[Coletor] Erro em {src.kind}:{src.target} ({dt:.1f}s): {exc}", flush=True)
        return []


async def collect_all_offers(
    sources: list[SourceItem],
    watches: Optional[list[WatchItem]] = None,
) -> list[RawOffer]:
    all_sources = list(sources)
    # Adiciona buscas dinâmicas na OLX com Garantia para até 5 metas específicas (/add)
    if watches:
        for idx, w in enumerate(watches[:5]):
            q = quote_plus(w.name.strip())
            olx_q_url = f"https://www.olx.com.br/informatica?q={q}&opst=2&sf=1"
            all_sources.append(
                SourceItem(id=-(idx + 1), kind="olx", target=olx_q_url, enabled=True)
            )

    olx_sem = asyncio.Semaphore(1)
    timeout = httpx.Timeout(connect=6.0, read=10.0, write=6.0, pool=6.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        results = await asyncio.gather(
            *(_fetch_single_source(client, src, olx_sem) for src in all_sources),
            return_exceptions=True,
        )
    all_offers: list[RawOffer] = []
    for res in results:
        if isinstance(res, list):
            all_offers.extend(res)
        elif isinstance(res, Exception):
            print(f"[Coletor] Excecao inesperada: {res}", flush=True)
    return all_offers


def looks_like_hardware_candidate(offer: RawOffer) -> bool:
    """
    Pré-filtro local ultrarrápido (0 chamadas de API) para o modo automático por categorias.
    Descarta avisos/spam/não-hardware óbvios antes de consultar o Gemini Decision 2.
    """
    haystack = normalize_text(offer.raw_text)
    if not haystack or len(haystack) < 12:
        return False

    for bad in _NON_HARDWARE_EXCLUSIONS:
        if bad in haystack:
            return False

    # Exige preço identificado OU link externo real de loja (não apenas o próprio post do canal)
    has_external_url = bool(offer.url and offer.url != offer.post_url and offer.url.startswith("http"))
    if offer.price_brl is None and not has_external_url:
        return False

    return _HARDWARE_TERMS_RE.search(haystack) is not None


def quick_match_offer(offer: RawOffer, watch: WatchItem) -> bool:
    """
    Pré-filtro local ultrarrápido (0 chamadas de API).
    Garante que todos os tokens relevantes do nome do alerta apareçam no texto da oferta,
    e aplica uma tolerância de +20% no preço bruto (para casos com cupom/desconto no texto)
    antes de enviar ao Gemini Decision 2.
    """
    haystack = normalize_text(offer.raw_text)
    tokens = [
        tok
        for tok in re.split(r"[^a-z0-9]+", normalize_text(watch.name))
        if len(tok) >= 2 or tok.isdigit()
    ]
    if not tokens:
        return False

    # Todos os tokens do produto precisam aparecer no anuncio
    for tok in tokens:
        if tok not in haystack:
            return False

    # Se ja detectou preco e esta muito acima do alvo (> +20%), descarta sem gastar API
    if offer.price_brl is not None and offer.price_brl > watch.max_price * 1.20:
        return False

    return True
