from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Optional
import unicodedata

DEFAULT_TELEGRAM_CHANNELS = [
    "guigapromos",
    "benchpromos",
    "peperaiohardware",
    "promocoesdehardware",
    "iskandarsouza",
    "ofertaspcgamer",
    "meupcnet",
    "mw_informatica",
    "promobit",
    "escolhasegura",
]

DEFAULT_EXTRA_SOURCES = [
    # OLX Brasil com Garantia da OLX / Entrega Fácil (todos os estados)
    ("olx", "https://www.olx.com.br/informatica/pecas-de-hardware?opst=2&sf=1"),
    ("olx", "https://www.olx.com.br/informatica/perifericos-de-computador?opst=2&sf=1"),
    ("olx", "https://www.olx.com.br/informatica/monitores?opst=2&sf=1"),
    # KaBuM! API JSON oficial (9 categorias)
    ("kabum", "hardware/placa-de-video-vga"),
    ("kabum", "hardware/processadores"),
    ("kabum", "hardware/memoria-ram"),
    ("kabum", "hardware/ssd-2-5"),
    ("kabum", "hardware/placas-mae"),
    ("kabum", "hardware/fontes"),
    ("kabum", "perifericos/gabinetes"),
    ("kabum", "perifericos"),
    ("kabum", "computadores/monitores"),
]

AUTO_CATEGORY_ORDER = [
    "gpu",
    "cpu",
    "ram",
    "ssd",
    "mobo",
    "fonte",
    "gabinete",
    "periferico",
]

CATEGORY_LABELS = {
    "gpu": "🎮 GPU",
    "cpu": "🧠 CPU",
    "ram": "⚡ RAM",
    "ssd": "💾 SSD/NVMe",
    "mobo": "🔌 Placa-mãe",
    "fonte": "🔋 Fonte",
    "gabinete": "🖥️ Gabinete",
    "periferico": "🎧 Periférico",
}

VALID_CONDITIONS = {"novo", "usado", "ambos"}
VALID_CATEGORIES = set(AUTO_CATEGORY_ORDER) | {"geral"}

_DEDUP_STOPWORDS = {
    "placa", "de", "video", "mae", "processador", "memoria", "ram", "monitor",
    "gamer", "gabinete", "fonte", "ssd", "hd", "kit", "com", "para", "pc",
    "novo", "usado", "original", "promocao", "oferta", "off", "desconto",
    "frete", "gratis", "revisao", "rev", "edicao", "edition", "nvidia", "amd",
    "intel", "geforce", "radeon", "series", "rgb", "argb", "full", "quad",
    "ultra", "preto", "branco", "black", "white", "gddr6", "gddr7", "gddr6x",
    "do", "da", "em", "no", "na", "por", "sem", "fio",
}

_DEDUP_SINGULAR_MAP = {
    "ventoinhas": "ventoinha",
    "coolers": "cooler",
    "fans": "fan",
    "teclados": "teclado",
    "mouses": "mouse",
    "monitores": "monitor",
    "memorias": "memoria",
    "placas": "placa",
    "fontes": "fonte",
    "gabinetes": "gabinete",
    "processadores": "processador",
}

_CRITICAL_VARIANTS = {"ti", "xt", "xtx", "super", "x3d", "lite", "mini", "pro"}
_SPEC_UNIT_RE = re.compile(r"^\d+(?:gb|tb|mb|hz|w|ms)$")


def canonical_product_key(url: str) -> Optional[str]:
    """
    Extrai chave canônica apenas de URLs diretas de loja (nunca de encurtadores
    como s.shopee.com.br, amzn.to, meli.la ou tidd.ly).
    """
    raw = (url or "").strip()
    if not raw:
        return None
    low = raw.lower()
    if any(short in low for short in ("s.shopee.com.br", "amzn.to", "meli.la", "tidd.ly")):
        return None

    m = re.search(r"kabum\.com\.br/produto/(\d+)", low)
    if m:
        return f"kabum:{m.group(1)}"

    m = re.search(r"olx\.com\.br/.*-(\d{7,14})(?:$|\?)", low)
    if m:
        return f"olx:{m.group(1)}"

    m = re.search(r"amazon\.com\.br/(?:.*/)?(?:dp|gp/product)/([a-z0-9]{10})", low)
    if m:
        return f"amazon:{m.group(1)}"

    m = re.search(r"mercadolivre\.com\.br/.*(mlb-?\d+)", low)
    if m:
        return f"ml:{m.group(1).replace('-', '')}"

    m = re.search(r"terabyteshop\.com\.br/produto/(\d+)", low)
    if m:
        return f"terabyte:{m.group(1)}"

    m = re.search(r"pichau\.com\.br/([^?#]+)", low)
    if m:
        path = m.group(1).strip("/")
        if len(path) >= 8:
            return f"pichau:{path}"

    return None


def _normalize_title_raw(title: str) -> str:
    nfkd = unicodedata.normalize("NFKD", title or "")
    s = "".join(c for c in nfkd if not unicodedata.combining(c)).lower()
    s = s.replace("wi-fi", "wifi").replace("m.2", "m2")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _normalize_product_tokens(title: str) -> set[str]:
    norm = _normalize_title_raw(title)
    if not norm:
        return set()
    tokens: set[str] = set()
    for tok in norm.split():
        if len(tok) < 2:
            continue
        tok = _DEDUP_SINGULAR_MAP.get(tok, tok)
        if tok in _DEDUP_STOPWORDS:
            continue
        tokens.add(tok)
    return tokens


def _extract_model_codes(tokens: set[str]) -> set[str]:
    codes: set[str] = set()
    for tok in tokens:
        if len(tok) >= 3 and any(ch.isdigit() for ch in tok):
            if _SPEC_UNIT_RE.match(tok):
                continue
            codes.add(tok)
    return codes


def _extract_unit_specs(norm: str) -> dict[str, set[str]]:
    return {
        "mem": set(re.findall(r"\b\d+(?:gb|tb|mb)\b", norm)),
        "hz": set(re.findall(r"\b\d+hz\b", norm)),
        "w": set(re.findall(r"\b\d+w\b", norm)),
    }


def is_same_product_title(title_a: str, title_b: str) -> bool:
    """
    Compara dois títulos de anúncio tentando evitar tanto duplicatas entre canais/lojas
    quanto falsos positivos entre modelos/variantes diferentes.
    """
    norm_a = _normalize_title_raw(title_a)
    norm_b = _normalize_title_raw(title_b)
    if not norm_a or not norm_b:
        return False

    # 1) Variantes críticas (ex.: Ti vs não-Ti, XT vs não-XT, X3D, Super, Lite, Mini, Pro)
    raw_set_a = set(norm_a.split())
    raw_set_b = set(norm_b.split())
    if (raw_set_a & _CRITICAL_VARIANTS) != (raw_set_b & _CRITICAL_VARIANTS):
        return False

    # 2) Capacidades/especificações numéricas por unidade (GB/TB/MB, Hz, W)
    specs_a = _extract_unit_specs(norm_a)
    specs_b = _extract_unit_specs(norm_b)
    for unit_key in ("mem", "hz", "w"):
        if specs_a[unit_key] and specs_b[unit_key] and specs_a[unit_key] != specs_b[unit_key]:
            return False

    toks_a = _normalize_product_tokens(title_a)
    toks_b = _normalize_product_tokens(title_b)
    if not toks_a or not toks_b:
        return False

    # 3) Códigos de modelo (tokens com dígitos de 3+ chars, excluindo unidades)
    codes_a = _extract_model_codes(toks_a)
    codes_b = _extract_model_codes(toks_b)
    if codes_a and codes_b:
        if not (codes_a & codes_b):
            return False
        long_a = {c for c in codes_a if len(c) >= 4}
        long_b = {c for c in codes_b if len(c) >= 4}
        if long_a and long_b and long_a != long_b:
            return False

    # 4) Similaridade de tokens significativos
    inter = toks_a & toks_b
    union = toks_a | toks_b
    if not union:
        return False
    jaccard = len(inter) / len(union)
    containment = len(inter) / min(len(toks_a), len(toks_b))

    if jaccard >= 0.72 and len(inter) >= 3:
        return True
    if containment >= 0.88 and len(inter) >= 4:
        return True
    return False


@dataclass
class WatchItem:
    id: int
    name: str
    max_price: float
    condition_pref: str
    category: str
    best_price_seen: Optional[float]
    enabled: bool


@dataclass
class SourceItem:
    id: int
    kind: str  # "telegram" | "rss"
    target: str
    enabled: bool


def _default_state() -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    sources: list[dict[str, Any]] = []
    sid = 1
    for ch in DEFAULT_TELEGRAM_CHANNELS:
        sources.append(
            {
                "id": sid,
                "kind": "telegram",
                "target": ch.lower(),
                "enabled": True,
                "created_at": now,
            }
        )
        sid += 1
    for kind, target in DEFAULT_EXTRA_SOURCES:
        sources.append(
            {
                "id": sid,
                "kind": kind,
                "target": target,
                "enabled": True,
                "created_at": now,
            }
        )
        sid += 1
    return {
        "version": 4,
        "next_watch_id": 1,
        "next_source_id": sid,
        "telegram_offset": 0,
        "bootstrapped": False,
        "auto_condition": "ambos",
        "auto_categories": {cat: True for cat in AUTO_CATEGORY_ORDER},
        "watchlist": [],
        "sources": sources,
        "seen_offers": {},
    }


class RadarDB:
    """Persistência JSON atômica versionável (compatível com GitHub Actions e uso local)."""

    def __init__(self, state_path: str | Path = "state/radar_state.json") -> None:
        self.state_path = Path(state_path)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state: dict[str, Any] = self._load()
        self._ensure_defaults()

    def _load(self) -> dict[str, Any]:
        if not self.state_path.exists():
            data = _default_state()
            self._write_atomic(data)
            return data
        try:
            raw = self.state_path.read_text(encoding="utf-8")
            data = json.loads(raw) if raw.strip() else _default_state()
            if not isinstance(data, dict):
                return _default_state()
            return data
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[DB] Aviso ao ler {self.state_path}: {exc}. Recriando estado padrão.", flush=True)
            data = _default_state()
            self._write_atomic(data)
            return data

    def _ensure_defaults(self) -> None:
        changed = False
        defaults = _default_state()
        for key, val in defaults.items():
            if key not in self._state:
                self._state[key] = val
                changed = True

        cats = self._state.get("auto_categories")
        if not isinstance(cats, dict):
            self._state["auto_categories"] = {c: True for c in AUTO_CATEGORY_ORDER}
            changed = True
        else:
            for c in AUTO_CATEGORY_ORDER:
                if c not in cats:
                    cats[c] = True
                    changed = True

        if self._state.get("auto_condition") not in VALID_CONDITIONS:
            self._state["auto_condition"] = "ambos"
            changed = True

        if not self._state.get("sources"):
            self._state["sources"] = defaults["sources"]
            self._state["next_source_id"] = defaults["next_source_id"]
            changed = True

        if not isinstance(self._state.get("seen_offers"), dict):
            self._state["seen_offers"] = {}
            changed = True

        if not isinstance(self._state.get("watchlist"), list):
            self._state["watchlist"] = []
            changed = True

        # Migração segura v2 -> v3: adiciona novos canais Telegram e fontes diretas (OLX/KaBuM/Guerra Digital)
        if int(self._state.get("version", 0)) < 3:
            existing_targets = {
                (str(s.get("kind", "")).lower(), str(s.get("target", "")).lower())
                for s in self._state["sources"]
            }
            next_id = max(
                [int(self._state.get("next_source_id", 1))]
                + [int(s.get("id", 0)) + 1 for s in self._state["sources"]]
            )
            now = datetime.now(timezone.utc).isoformat()
            desired = [("telegram", ch.lower()) for ch in DEFAULT_TELEGRAM_CHANNELS] + list(
                DEFAULT_EXTRA_SOURCES
            )
            for kind, target in desired:
                key = (kind.lower(), target.lower())
                if key not in existing_targets:
                    self._state["sources"].append(
                        {
                            "id": next_id,
                            "kind": kind,
                            "target": target,
                            "enabled": True,
                            "created_at": now,
                        }
                    )
                    existing_targets.add(key)
                    next_id += 1
            self._state["next_source_id"] = next_id
            self._state["version"] = 3
            changed = True

        # Migração segura v3 -> v4: remove Guerra Digital (páginas esgotadas)
        if int(self._state.get("version", 0)) < 4:
            before = len(self._state["sources"])
            self._state["sources"] = [
                s
                for s in self._state["sources"]
                if str(s.get("kind", "")).lower() != "guerradigital"
            ]
            if len(self._state["sources"]) != before:
                changed = True
            self._state["version"] = 4
            changed = True

        if changed:
            self._save()

    def _write_atomic(self, data: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".radar_state_",
            suffix=".tmp",
            dir=str(self.state_path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.state_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _save(self) -> None:
        self._write_atomic(self._state)

    # ---- Watchlist ----

    def add_watch(
        self,
        name: str,
        max_price: float,
        condition_pref: str = "ambos",
        category: str = "geral",
    ) -> WatchItem:
        cond = condition_pref.lower().strip()
        if cond not in VALID_CONDITIONS:
            cond = "ambos"
        cat = category.lower().strip()
        if cat not in VALID_CATEGORIES:
            cat = "geral"
        watch_id = int(self._state.get("next_watch_id", 1))
        self._state["next_watch_id"] = watch_id + 1
        now = datetime.now(timezone.utc).isoformat()
        record = {
            "id": watch_id,
            "name": name.strip(),
            "max_price": float(max_price),
            "condition_pref": cond,
            "category": cat,
            "best_price_seen": None,
            "enabled": True,
            "created_at": now,
        }
        self._state["watchlist"].append(record)
        self._save()
        return WatchItem(
            id=watch_id,
            name=record["name"],
            max_price=record["max_price"],
            condition_pref=cond,
            category=cat,
            best_price_seen=None,
            enabled=True,
        )

    def list_watches(self, only_enabled: bool = False) -> list[WatchItem]:
        rows = self._state.get("watchlist", [])
        if only_enabled:
            rows = [r for r in rows if r.get("enabled", True)]
        return [
            WatchItem(
                id=int(r["id"]),
                name=r["name"],
                max_price=float(r["max_price"]),
                condition_pref=r.get("condition_pref", "ambos"),
                category=r.get("category", "geral"),
                best_price_seen=float(r["best_price_seen"]) if r.get("best_price_seen") is not None else None,
                enabled=bool(r.get("enabled", True)),
            )
            for r in sorted(rows, key=lambda x: int(x["id"]))
        ]

    def delete_watch(self, watch_id: int) -> bool:
        before = len(self._state["watchlist"])
        self._state["watchlist"] = [
            r for r in self._state["watchlist"] if int(r["id"]) != int(watch_id)
        ]
        if len(self._state["watchlist"]) != before:
            self._save()
            return True
        return False

    def update_best_price(self, watch_id: int, price: float) -> bool:
        """Atualiza o menor preço visto. Retorna True se bateu um novo recorde."""
        for r in self._state["watchlist"]:
            if int(r["id"]) == int(watch_id):
                prev = r.get("best_price_seen")
                if prev is None or price < float(prev):
                    r["best_price_seen"] = float(price)
                    self._save()
                    return prev is not None
                return False
        return False

    # ---- Sources ----

    def list_sources(self, only_enabled: bool = True) -> list[SourceItem]:
        rows = self._state.get("sources", [])
        if only_enabled:
            rows = [r for r in rows if r.get("enabled", True)]
        return [
            SourceItem(
                id=int(r["id"]),
                kind=r["kind"],
                target=r["target"],
                enabled=bool(r.get("enabled", True)),
            )
            for r in sorted(rows, key=lambda x: int(x["id"]))
        ]

    def add_source(self, kind: str, target: str) -> bool:
        clean = target.strip().lstrip("@")
        if kind == "telegram":
            clean = clean.lower()
        for r in self._state["sources"]:
            if r["target"].lower() == clean.lower():
                return False
        src_id = int(self._state.get("next_source_id", 1))
        self._state["next_source_id"] = src_id + 1
        now = datetime.now(timezone.utc).isoformat()
        self._state["sources"].append(
            {
                "id": src_id,
                "kind": kind,
                "target": clean,
                "enabled": True,
                "created_at": now,
            }
        )
        self._save()
        return True

    def delete_source(self, target: str) -> bool:
        clean = target.strip().lstrip("@").lower()
        before = len(self._state["sources"])
        self._state["sources"] = [
            r for r in self._state["sources"] if r["target"].lower() != clean
        ]
        if len(self._state["sources"]) != before:
            self._save()
            return True
        return False

    # ---- Categorias Automáticas ----

    def get_categories(self) -> dict[str, bool]:
        cats = self._state.get("auto_categories", {})
        return {cat: bool(cats.get(cat, True)) for cat in AUTO_CATEGORY_ORDER}

    def toggle_category(self, category: str) -> Optional[bool]:
        cat = category.strip().lower()
        if cat not in AUTO_CATEGORY_ORDER:
            return None
        current = bool(self._state["auto_categories"].get(cat, True))
        new_val = not current
        self._state["auto_categories"][cat] = new_val
        self._save()
        return new_val

    def get_auto_condition(self) -> str:
        val = str(self._state.get("auto_condition", "ambos")).lower()
        return val if val in VALID_CONDITIONS else "ambos"

    def set_auto_condition(self, condition: str) -> bool:
        cond = condition.strip().lower()
        if cond not in VALID_CONDITIONS:
            return False
        self._state["auto_condition"] = cond
        self._save()
        return True

    # ---- Estado Cloud / Telegram ----

    def get_telegram_offset(self) -> int:
        return int(self._state.get("telegram_offset", 0))

    def set_telegram_offset(self, offset: int) -> None:
        new_off = int(offset)
        if new_off != int(self._state.get("telegram_offset", 0)):
            self._state["telegram_offset"] = new_off
            self._save()

    def is_bootstrapped(self) -> bool:
        return bool(self._state.get("bootstrapped", False))

    def set_bootstrapped(self, value: bool = True) -> None:
        if bool(self._state.get("bootstrapped", False)) != bool(value):
            self._state["bootstrapped"] = bool(value)
            self._save()

    # ---- Seen Offers ----

    def is_seen(self, offer_hash: str) -> bool:
        return offer_hash in self._state["seen_offers"]

    def find_duplicate_notified(
        self,
        title: str,
        url: str = "",
        price_brl: Optional[float] = None,
        window_hours: float = 168.0,
        min_price_drop_pct: float = 20.0,
    ) -> Optional[dict[str, Any]]:
        """
        Verifica se um produto equivalente já foi enviado recentemente (padrão: 7 dias)
        por URL canônica de loja OU similaridade segura de título.
        Libera novo envio somente se o preço cair pelo menos `min_price_drop_pct`%
        abaixo do menor preço já enviado.
        """
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=window_hours)
        cand_key = canonical_product_key(url)

        matches: list[dict[str, Any]] = []
        for rec in self._state.get("seen_offers", {}).values():
            if not isinstance(rec, dict) or not rec.get("notified"):
                continue
            created_raw = str(rec.get("created_at") or "").strip()
            if created_raw:
                try:
                    created_dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                    if created_dt.tzinfo is None:
                        created_dt = created_dt.replace(tzinfo=timezone.utc)
                    if created_dt < cutoff:
                        continue
                except ValueError:
                    pass

            rec_url = str(rec.get("url") or "")
            rec_title = str(rec.get("title") or "")
            rec_key = canonical_product_key(rec_url)

            if cand_key and rec_key and cand_key == rec_key:
                matches.append(rec)
            elif title and rec_title and is_same_product_title(title, rec_title):
                matches.append(rec)

        if not matches:
            return None

        if price_brl is not None and price_brl > 0:
            prev_prices = [
                float(m["price"])
                for m in matches
                if m.get("price") is not None and float(m["price"]) > 0
            ]
            if prev_prices:
                prev_min = min(prev_prices)
                if price_brl <= prev_min * (1.0 - min_price_drop_pct / 100.0):
                    return None

        return matches[0]

    def mark_seen(
        self,
        offer_hash: str,
        source: str,
        title: str,
        price: Optional[float],
        url: str,
        decision: str,
        notified: bool = False,
    ) -> None:
        if offer_hash in self._state["seen_offers"]:
            return
        now = datetime.now(timezone.utc).isoformat()
        self._state["seen_offers"][offer_hash] = {
            "source": source,
            "title": title[:200],
            "price": price,
            "url": url[:400],
            "decision": decision[:160],
            "notified": bool(notified),
            "created_at": now,
        }
        self._save()

    def trim_seen(self, max_entries: int = 5000) -> int:
        """Mantém o arquivo de estado enxuto preservando as ofertas mais recentes."""
        seen: dict[str, Any] = self._state["seen_offers"]
        if len(seen) <= max_entries:
            return 0
        ordered = sorted(
            seen.items(),
            key=lambda kv: kv[1].get("created_at", ""),
            reverse=True,
        )
        removed = len(ordered) - max_entries
        self._state["seen_offers"] = dict(ordered[:max_entries])
        self._save()
        return removed

    def stats(self) -> dict[str, int]:
        seen = self._state.get("seen_offers", {})
        total_seen = len(seen)
        total_notified = sum(1 for v in seen.values() if v.get("notified"))
        total_watches = sum(1 for w in self._state.get("watchlist", []) if w.get("enabled", True))
        total_sources = sum(1 for s in self._state.get("sources", []) if s.get("enabled", True))
        enabled_cats = sum(1 for v in self.get_categories().values() if v)
        return {
            "seen": total_seen,
            "notified": total_notified,
            "watches": total_watches,
            "sources": total_sources,
            "categories": enabled_cats,
        }
