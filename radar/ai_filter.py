from __future__ import annotations

from dataclasses import dataclass
import json
import re
import time
from typing import Any, Optional

from google import genai

from .collectors import RawOffer
from .db import WatchItem

DECISION_MODEL_CANDIDATES = ["models/gemini-decision-2", "gemini-decision-2"]
EXTRACT_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemma-4-31b-it",
    "gemma-4-26b-a4b-it",
]


@dataclass
class FilterVerdict:
    approved: bool
    reason: str
    condition: str  # "novo" | "usado_bom" | "defeito_ou_sucata" | "desconhecido"
    confidence: float
    clean_title: str
    price_brl: Optional[float]
    store: Optional[str]
    coupon: Optional[str]
    note: Optional[str]


@dataclass
class CategoryVerdict:
    approved: bool
    reason: str
    category: str
    condition: str
    confidence: float
    clean_title: str
    price_brl: Optional[float]
    store: Optional[str]
    coupon: Optional[str]
    note: Optional[str]


class HardwareAIFilter:
    def __init__(self, api_key: str) -> None:
        self.client_beta = genai.Client(
            api_key=api_key,
            http_options={"api_version": "v1beta", "timeout": 20_000},
        )
        self.client_v1 = genai.Client(
            api_key=api_key,
            http_options={"timeout": 20_000},
        )
        self._decision_model = DECISION_MODEL_CANDIDATES[0]

    def _call_decisions(
        self,
        context: str,
        questions: dict[str, Any],
    ) -> Any:
        models_to_try = [self._decision_model] + [
            m for m in DECISION_MODEL_CANDIDATES if m != self._decision_model
        ]
        last_exc: Optional[Exception] = None
        for idx, model_name in enumerate(models_to_try):
            retried_rate_limit = False
            while True:
                try:
                    resp = self.client_beta.decisions.create(
                        model=model_name,
                        input=context,
                        questions=questions,
                        timeout=20.0,
                    )
                    self._decision_model = model_name
                    return resp
                except Exception as exc:
                    last_exc = exc
                    msg = str(exc)
                    msg_low = msg.lower()
                    if not retried_rate_limit and (
                        "429" in msg_low or "resource_exhausted" in msg_low
                    ):
                        retried_rate_limit = True
                        print(
                            f"[IA] Decision model '{model_name}' atingiu rate limit ({msg[:120]}), aguardando 3s...",
                            flush=True,
                        )
                        time.sleep(3.0)
                        continue
                    # Só faz fallback de nome do modelo em erro de modelo não encontrado/inválido (400/404)
                    if idx == 0 and len(models_to_try) > 1 and (
                        "404" in msg or "400" in msg or "not found" in msg_low or "invalid" in msg_low
                    ):
                        print(
                            f"[IA] Decision model '{model_name}' falhou ({msg[:120]}), tentando '{models_to_try[1]}'...",
                            flush=True,
                        )
                        break
                    raise
        raise last_exc if last_exc else RuntimeError("Falha ao chamar Decisions API")

    def evaluate_offer(self, offer: RawOffer, watch: WatchItem) -> FilterVerdict:
        """
        Modo Watchlist (meta específica):
        Etapa 1: Gemini Decision 2 valida se é oferta real, se bate o modelo exato e condição.
        Etapa 2: Gemma 4 31B (fallback Gemini 3.5 Flash Lite) extrai dados limpos.
        """
        context = (
            f"=== ALERTA DO USUARIO ===\n"
            f"Produto desejado: {watch.name}\n"
            f"Categoria: {watch.category}\n"
            f"Preco maximo desejado: R$ {watch.max_price:.2f}\n"
            f"Condicao aceita: {watch.condition_pref}\n\n"
            f"=== ANUNCIO COLETADO ===\n"
            f"Fonte: {offer.source}\n"
            f"Preco detectado por regex: {f'R$ {offer.price_brl:.2f}' if offer.price_brl else 'nao identificado'}\n"
            f"Cupom detectado: {offer.coupon or 'nenhum'}\n"
            f"Texto completo do anuncio:\n{offer.raw_text}\n"
        )

        t0 = time.monotonic()
        decision_resp = self._call_decisions(
            context=context,
            questions={
                "is_valid_offer": {
                    "type": "choice",
                    "instructions": (
                        "Verifique se o texto representa uma oferta real de compra ativa de hardware/eletronico."
                    ),
                    "criteria": {
                        "oferta_valida": (
                            "Anuncio real de venda/promocao de um produto fisico com loja ou link de compra."
                        ),
                        "nao_oferta": (
                            "Aviso de cupom esgotado, boas-vindas, noticia, chave OEM de software/Windows, "
                            "anuncio sem produto ou spam."
                        ),
                    },
                },
                "matches_product": {
                    "type": "choice",
                    "instructions": (
                        "Verifique se o produto anunciado corresponde exatamente ao produto desejado pelo usuario. "
                        "Nao confunda variantes diferentes (ex: RX 7600 vs RX 7600 XT, RTX 4060 vs 4060 Ti, "
                        "Ryzen 5 vs Ryzen 7) e nao aceite acessorios/cabos/suportes/caixas vazias."
                    ),
                    "criteria": {
                        "sim": "O produto anunciado e o mesmo hardware/modelo desejado pelo usuario.",
                        "nao": "Produto diferente, variante incorreta, acessorio, cabo, suporte ou caixa vazia.",
                    },
                },
                "condition": {
                    "type": "choice",
                    "instructions": "Classifique a condicao do produto anunciado.",
                    "criteria": {
                        "novo": "Produto novo/lacrado de loja oficial ou varejo.",
                        "usado_bom": "Produto usado, seminovo ou open-box funcionando perfeitamente.",
                        "defeito_ou_sucata": (
                            "Produto com defeito, no estado, para retirada de pecas, queimado, "
                            "quebrado, sucata ou apenas a caixa."
                        ),
                    },
                },
            },
        )
        dt = time.monotonic() - t0

        answers = decision_resp.answers or {}
        valid_ans = answers.get("is_valid_offer")
        match_ans = answers.get("matches_product")
        cond_ans = answers.get("condition")

        valid_choice = getattr(valid_ans, "choice", "nao_oferta")
        match_choice = getattr(match_ans, "choice", "nao")
        cond_choice = getattr(cond_ans, "choice", "defeito_ou_sucata")
        match_conf = float(getattr(match_ans, "confidence", 0.0))
        print(
            f"[IA] Decision2 watch ({dt:.1f}s) '{offer.title[:40]}' -> "
            f"valid={valid_choice} match={match_choice}({match_conf:.2f}) cond={cond_choice}",
            flush=True,
        )

        if valid_choice != "oferta_valida":
            return FilterVerdict(
                approved=False,
                reason=f"Descartado pela IA: nao e oferta ativa ({valid_choice})",
                condition=cond_choice,
                confidence=match_conf,
                clean_title=offer.title,
                price_brl=offer.price_brl,
                store=None,
                coupon=offer.coupon,
                note=None,
            )

        if match_choice != "sim" or match_conf < 0.65:
            return FilterVerdict(
                approved=False,
                reason=f"Produto nao corresponde ao alvo (match={match_choice}, conf={match_conf:.2f})",
                condition=cond_choice,
                confidence=match_conf,
                clean_title=offer.title,
                price_brl=offer.price_brl,
                store=None,
                coupon=offer.coupon,
                note=None,
            )

        if cond_choice == "defeito_ou_sucata":
            return FilterVerdict(
                approved=False,
                reason="Descartado: produto com defeito, sucata ou apenas caixa",
                condition=cond_choice,
                confidence=match_conf,
                clean_title=offer.title,
                price_brl=offer.price_brl,
                store=None,
                coupon=offer.coupon,
                note=None,
            )

        if watch.condition_pref == "novo" and cond_choice != "novo":
            return FilterVerdict(
                approved=False,
                reason=f"Descartado: usuario pediu 'novo', anuncio e '{cond_choice}'",
                condition=cond_choice,
                confidence=match_conf,
                clean_title=offer.title,
                price_brl=offer.price_brl,
                store=None,
                coupon=offer.coupon,
                note=None,
            )

        if watch.condition_pref == "usado" and cond_choice != "usado_bom":
            return FilterVerdict(
                approved=False,
                reason=f"Descartado: usuario pediu 'usado', anuncio e '{cond_choice}'",
                condition=cond_choice,
                confidence=match_conf,
                clean_title=offer.title,
                price_brl=offer.price_brl,
                store=None,
                coupon=offer.coupon,
                note=None,
            )

        extracted = self._extract_structured(offer)
        final_price = extracted.get("preco_brl")
        if final_price is None:
            final_price = offer.price_brl

        if final_price is not None and final_price > watch.max_price:
            return FilterVerdict(
                approved=False,
                reason=f"Acima da meta (R$ {final_price:.2f} > R$ {watch.max_price:.2f})",
                condition=cond_choice,
                confidence=match_conf,
                clean_title=extracted.get("titulo") or offer.title,
                price_brl=final_price,
                store=extracted.get("loja"),
                coupon=extracted.get("cupom") or offer.coupon,
                note=extracted.get("observacao"),
            )

        return FilterVerdict(
            approved=True,
            reason="Aprovado pelo Gemini Decision 2",
            condition=cond_choice,
            confidence=match_conf,
            clean_title=extracted.get("titulo") or offer.title,
            price_brl=final_price,
            store=extracted.get("loja"),
            coupon=extracted.get("cupom") or offer.coupon,
            note=extracted.get("observacao"),
        )

    def evaluate_category_offer(
        self,
        offer: RawOffer,
        enabled_categories: dict[str, bool],
        accepted_condition: str = "ambos",
    ) -> CategoryVerdict:
        """
        Modo Automático por Categorias:
        Etapa 1: Uma única chamada ao Gemini Decision 2 classifica oferta, categoria, condição e qualidade.
        Etapa 2: Apenas se aprovado, Gemma 4 31B extrai título limpo, preço, loja, cupom e observação.
        """
        context = (
            f"=== ANUNCIO COLETADO ===\n"
            f"Fonte: {offer.source}\n"
            f"Preco detectado por regex: {f'R$ {offer.price_brl:.2f}' if offer.price_brl else 'nao identificado'}\n"
            f"Cupom detectado: {offer.coupon or 'nenhum'}\n"
            f"Texto completo do anuncio:\n{offer.raw_text}\n"
        )

        t0 = time.monotonic()
        decision_resp = self._call_decisions(
            context=context,
            questions={
                "is_valid_offer": {
                    "type": "choice",
                    "instructions": (
                        "Verifique se o texto representa uma oferta real de compra ativa de hardware ou periferico."
                    ),
                    "criteria": {
                        "oferta_valida": (
                            "Anuncio real de promocao/venda de produto fisico com preco ou link de loja."
                        ),
                        "nao_oferta": (
                            "Aviso de cupom esgotado, boas-vindas, noticia, chave OEM de Windows/Office, "
                            "lista generica de cupons sem produto especifico ou spam."
                        ),
                    },
                },
                "category": {
                    "type": "choice",
                    "instructions": (
                        "Classifique o produto principal anunciado em uma unica categoria de hardware de PC. "
                        "Use 'outro' para qualquer produto fora dessas 8 categorias."
                    ),
                    "criteria": {
                        "gpu": "Placa de video dedicada (GeForce RTX/GTX, Radeon RX, Intel Arc).",
                        "cpu": "Processador para PC (AMD Ryzen, Intel Core, Xeon) ou Kit Upgrade com processador + placa-mae (+ memoria RAM).",
                        "ram": "Memoria RAM DDR4/DDR5 para desktop ou notebook (nao inclui placa de video ou SSD).",
                        "ssd": "Armazenamento SSD SATA, NVMe M.2 ou HD interno para PC.",
                        "mobo": "Placa-mae para PC desktop (AM4, AM5, LGA1700, B550, B650, B760, etc).",
                        "fonte": "Fonte de alimentacao para PC (PSU, 80 Plus, modular/semi-modular).",
                        "gabinete": "Gabinete/case para PC ou cooler/water cooler/kit de fans para gabinete.",
                        "periferico": (
                            "Monitor, mouse gamer, teclado mecanico/gamer, headset, fone gamer, "
                            "microfone de mesa, webcam ou controle gamer para PC."
                        ),
                        "outro": (
                            "Celular, notebook completo, TV, eletrodomestico, roupa, oculos, software/chave OEM, "
                            "cadeira, cabo simples, suporte ou qualquer item que nao se encaixe nas 8 categorias."
                        ),
                    },
                },
                "condition": {
                    "type": "choice",
                    "instructions": "Classifique a condicao do produto anunciado.",
                    "criteria": {
                        "novo": "Produto novo/lacrado de loja oficial ou varejo.",
                        "usado_bom": "Produto usado, seminovo ou open-box funcionando perfeitamente.",
                        "defeito_ou_sucata": (
                            "Produto com defeito, no estado, para retirada de pecas, queimado, "
                            "quebrado, sucata ou apenas a caixa vazia."
                        ),
                    },
                },
                "deal_quality": {
                    "type": "choice",
                    "instructions": (
                        "Avalie se o anuncio parece uma boa oferta/promocao real de hardware moderno ou com bom custo-beneficio. "
                        "Rejeite ('comum_ou_ruim') hardware claramente obsoleto/antigo: monitores de tubo CRT, monitores antigos "
                        "15-19\" apenas VGA/60Hz de escritorio usados caros, memorias DDR2/DDR3 antigas, GPUs muito antigas "
                        "(GT 210/710, GTX 550/750 usadas caras), fontes genericas bomba sem selo 80 Plus, ou anuncios incompletos. "
                        "Aprove ('boa_oferta') hardware atual/gamer ou bom custo-beneficio (DDR4/DDR5, SSD NVMe/SATA moderno, "
                        "GPUs/CPUs relevantes, monitores Full HD/QHD/4K ou alta taxa de atualizacao, perifericos de marca), "
                        "incluindo KaBuM com desconto >= 10%/OpenBox e OLX com Garantia da OLX a preco justo."
                    ),
                    "criteria": {
                        "boa_oferta": (
                            "Hardware moderno/atual ou gamer com preco informado em contexto de promocao/cupom, "
                            "KaBuM com desconto real ou OpenBox, ou OLX com Garantia da OLX a preco justo."
                        ),
                        "comum_ou_ruim": (
                            "Hardware obsoleto/antigo (CRT, VGA 60Hz velho, DDR2/DDR3, GT 210/710, fonte generica bomba), "
                            "anuncio incompleto, preco absurdo/inflacionado/suspeito, OLX sem garantia ou spam."
                        ),
                    },
                },
            },
        )
        dt = time.monotonic() - t0

        answers = decision_resp.answers or {}
        valid_choice = getattr(answers.get("is_valid_offer"), "choice", "nao_oferta")
        cat_ans = answers.get("category")
        cat_choice = getattr(cat_ans, "choice", "outro")
        cat_conf = float(getattr(cat_ans, "confidence", 0.0))
        cond_choice = getattr(answers.get("condition"), "choice", "defeito_ou_sucata")
        quality_choice = getattr(answers.get("deal_quality"), "choice", "comum_ou_ruim")
        print(
            f"[IA] Decision2 ({dt:.1f}s) '{offer.title[:45]}' -> "
            f"valid={valid_choice} cat={cat_choice}({cat_conf:.2f}) cond={cond_choice} qual={quality_choice}",
            flush=True,
        )

        if valid_choice != "oferta_valida":
            return CategoryVerdict(
                approved=False,
                reason=f"Descartado: nao e oferta ativa ({valid_choice})",
                category=cat_choice,
                condition=cond_choice,
                confidence=cat_conf,
                clean_title=offer.title,
                price_brl=offer.price_brl,
                store=None,
                coupon=offer.coupon,
                note=None,
            )

        if cat_choice == "outro" or not enabled_categories.get(cat_choice, False):
            return CategoryVerdict(
                approved=False,
                reason=f"Categoria '{cat_choice}' fora das ativas",
                category=cat_choice,
                condition=cond_choice,
                confidence=cat_conf,
                clean_title=offer.title,
                price_brl=offer.price_brl,
                store=None,
                coupon=offer.coupon,
                note=None,
            )

        if cat_conf < 0.65:
            return CategoryVerdict(
                approved=False,
                reason=f"Baixa confianca de categoria ({cat_choice}, conf={cat_conf:.2f})",
                category=cat_choice,
                condition=cond_choice,
                confidence=cat_conf,
                clean_title=offer.title,
                price_brl=offer.price_brl,
                store=None,
                coupon=offer.coupon,
                note=None,
            )

        if cond_choice == "defeito_ou_sucata":
            return CategoryVerdict(
                approved=False,
                reason="Descartado: defeito, sucata ou apenas caixa",
                category=cat_choice,
                condition=cond_choice,
                confidence=cat_conf,
                clean_title=offer.title,
                price_brl=offer.price_brl,
                store=None,
                coupon=offer.coupon,
                note=None,
            )

        if accepted_condition == "novo" and cond_choice != "novo":
            return CategoryVerdict(
                approved=False,
                reason=f"Filtro exige 'novo', anuncio e '{cond_choice}'",
                category=cat_choice,
                condition=cond_choice,
                confidence=cat_conf,
                clean_title=offer.title,
                price_brl=offer.price_brl,
                store=None,
                coupon=offer.coupon,
                note=None,
            )

        if accepted_condition == "usado" and cond_choice != "usado_bom":
            return CategoryVerdict(
                approved=False,
                reason=f"Filtro exige 'usado', anuncio e '{cond_choice}'",
                category=cat_choice,
                condition=cond_choice,
                confidence=cat_conf,
                clean_title=offer.title,
                price_brl=offer.price_brl,
                store=None,
                coupon=offer.coupon,
                note=None,
            )

        if quality_choice != "boa_oferta":
            return CategoryVerdict(
                approved=False,
                reason=f"Descartado: qualidade '{quality_choice}'",
                category=cat_choice,
                condition=cond_choice,
                confidence=cat_conf,
                clean_title=offer.title,
                price_brl=offer.price_brl,
                store=None,
                coupon=offer.coupon,
                note=None,
            )

        extracted = self._extract_structured(offer)
        final_price = extracted.get("preco_brl")
        if final_price is None:
            final_price = offer.price_brl

        return CategoryVerdict(
            approved=True,
            reason=f"Aprovado ({cat_choice}, {cond_choice})",
            category=cat_choice,
            condition=cond_choice,
            confidence=cat_conf,
            clean_title=extracted.get("titulo") or offer.title,
            price_brl=final_price,
            store=extracted.get("loja"),
            coupon=extracted.get("cupom") or offer.coupon,
            note=extracted.get("observacao"),
        )

    def _extract_structured(self, offer: RawOffer) -> dict:
        prompt = (
            "Extraia os dados da oferta de hardware abaixo e responda APENAS um JSON valido "
            "(sem markdown, sem texto extra) com exatamente estas chaves:\n"
            '{"titulo": "nome limpo do produto", '
            '"preco_brl": 1234.56 ou null, '
            '"loja": "nome da loja ou null", '
            '"cupom": "codigo do cupom ou null", '
            '"observacao": "detalhe curto util (ex: parcelado sem juros, pix, frete gratis) ou null"}\n\n'
            f"Anuncio:\n{offer.raw_text}"
        )

        for model_name in EXTRACT_MODELS:
            try:
                interaction = self.client_v1.interactions.create(
                    model=model_name,
                    input=prompt,
                    store=False,
                )
                text = (interaction.output_text or "").strip()
                match = re.search(r"\{.*\}", text, re.S)
                if match:
                    data = json.loads(match.group(0))
                    if isinstance(data, dict):
                        if data.get("preco_brl") is not None:
                            try:
                                data["preco_brl"] = float(
                                    str(data["preco_brl"]).replace("R$", "").replace(",", ".").strip()
                                )
                            except ValueError:
                                data["preco_brl"] = offer.price_brl
                        return data
            except Exception as exc:
                print(f"[IA] Fallback de extracao apos erro em {model_name}: {exc}", flush=True)
        return {}
