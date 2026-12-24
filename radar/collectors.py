from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import html
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from typing import Optional

from bs4 import BeautifulSoup
import httpx

from .db import SourceItem, WatchItem

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HardwareRadar/1.0"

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

        # Extrai links externos da oferta (evitando links de convite/grupo do Telegram)
        external_links: list[str] = []
        for a in text_div.find_all("a", href=True):
            href = a["href"].strip()
            if not href.startswith("http"):
                continue
            low = href.lower()
            if "t.me/" in low or "telegram.me/" in low or "whatsapp.com/" in low:
                continue
            external_links.append(href)

        post_url = f"https://t.me/{post_id}" if post_id else url
        offer_url = external_links[0] if external_links else post_url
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
    client: httpx.AsyncClient, src: SourceItem
) -> list[RawOffer]:
    t0 = time.monotonic()
    try:
        if src.kind == "telegram":
            items = await fetch_telegram_channel(client, src.target)
        elif src.kind == "rss":
            items = await fetch_rss_feed(client, src.target)
        else:
            items = []
        dt = time.monotonic() - t0
        print(f"[Coletor] {src.kind}:{src.target} -> {len(items)} posts ({dt:.1f}s)", flush=True)
        return items
    except Exception as exc:
        dt = time.monotonic() - t0
        print(f"[Coletor] Erro em {src.kind}:{src.target} ({dt:.1f}s): {exc}", flush=True)
        return []


async def collect_all_offers(sources: list[SourceItem]) -> list[RawOffer]:
    timeout = httpx.Timeout(connect=6.0, read=10.0, write=6.0, pool=6.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        results = await asyncio.gather(
            *(_fetch_single_source(client, src) for src in sources),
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
