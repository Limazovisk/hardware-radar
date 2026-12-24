from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from dotenv import load_dotenv

from .ai_filter import CategoryVerdict, FilterVerdict, HardwareAIFilter
from .collectors import (
    RawOffer,
    collect_all_offers,
    looks_like_hardware_candidate,
    quick_match_offer,
    verify_shopee_links,
)
from .db import CATEGORY_LABELS, RadarDB, WatchItem
from .telegram_bot import TelegramRadarBot, fmt_brl

DEFAULT_STATE_PATH = Path("state") / "radar_state.json"
DEFAULT_OLX_LOCAL_STATE_PATH = Path("state") / "olx_local_state.json"
HEADLESS_LOG_MAX_BYTES = 200_000


def _configure_headless_logging(
    project_root: Path, log_name: str = "olx_local.log"
) -> None:
    """
    Quando executado via pythonw.exe (sem console, ex.: Agendador de Tarefas do Windows),
    sys.stdout/sys.stderr são None. Redireciona para um log leve com rotação simples.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_path = project_root / "state" / log_name
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.exists() and log_path.stat().st_size > HEADLESS_LOG_MAX_BYTES:
        log_path.write_text("", encoding="utf-8")
    stream = open(log_path, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream
    print(f"\n=== [{datetime.now().isoformat(timespec='seconds')}] Run iniciado ===", flush=True)


def format_alert_message(
    watch: WatchItem,
    offer: RawOffer,
    verdict: FilterVerdict,
    is_record: bool,
) -> str:
    cond_label = "Novo" if verdict.condition == "novo" else "Usado (bom estado)"
    record_line = "🏆 <b>NOVO MENOR PREÇO!</b>\n" if is_record else ""

    savings_line = ""
    if verdict.price_brl is not None and watch.max_price > 0:
        diff = watch.max_price - verdict.price_brl
        if diff > 0:
            pct = (diff / watch.max_price) * 100
            savings_line = f" (<b>{fmt_brl(diff)}</b> / {pct:.0f}% abaixo da meta)"

    lines = [
        f"🎯 <b>BATEU SUA META!</b>\n{record_line}🔥 <b>{html.escape(verdict.clean_title)}</b>",
        "",
        f"💰 <b>Preço:</b> {fmt_brl(verdict.price_brl)}{savings_line}",
        f"📌 <b>Seu alerta:</b> {html.escape(watch.name)} (até {fmt_brl(watch.max_price)})",
        f"📦 <b>Condição:</b> {cond_label} · <i>confiança IA {verdict.confidence:.0%}</i>",
    ]
    if verdict.store:
        lines.append(f"🏬 <b>Loja:</b> {html.escape(verdict.store)}")
    if "olx" in offer.source.lower() or "olx.com.br" in offer.url.lower():
        lines.append("🛡️ <b>Garantia da OLX / Entrega Fácil</b>")
    if verdict.coupon:
        lines.append(f"🎟️ <b>Cupom:</b> <code>{html.escape(verdict.coupon)}</code>")
    if verdict.note:
        lines.append(f"📝 <b>Obs:</b> {html.escape(verdict.note)}")
    lines.append(f"📡 <b>Fonte:</b> {html.escape(offer.source)}")
    lines.append(f'🛒 <a href="{html.escape(offer.url)}">Abrir produto</a>')
    if offer.coupon_url and offer.coupon_url != offer.url:
        lines.append(f'🎟️ <a href="{html.escape(offer.coupon_url)}">Resgatar cupom da loja</a>')
    if offer.post_url and offer.post_url != offer.url:
        lines.append(f'💬 <a href="{html.escape(offer.post_url)}">Ver post original</a>')
    return "\n".join(lines)


def format_category_alert_message(
    offer: RawOffer,
    verdict: CategoryVerdict,
) -> str:
    cat_label = CATEGORY_LABELS.get(verdict.category, verdict.category.upper())
    cond_label = "Novo" if verdict.condition == "novo" else "Usado (bom estado)"

    lines = [
        f"{cat_label} · <b>{html.escape(verdict.clean_title)}</b>",
        "",
        f"💰 <b>Preço:</b> {fmt_brl(verdict.price_brl)}",
        f"📦 <b>Condição:</b> {cond_label} · <i>confiança IA {verdict.confidence:.0%}</i>",
    ]
    if verdict.store:
        lines.append(f"🏬 <b>Loja:</b> {html.escape(verdict.store)}")
    if "olx" in offer.source.lower() or "olx.com.br" in offer.url.lower():
        lines.append("🛡️ <b>Garantia da OLX / Entrega Fácil</b>")
    if verdict.coupon:
        lines.append(f"🎟️ <b>Cupom:</b> <code>{html.escape(verdict.coupon)}</code>")
    if verdict.note:
        lines.append(f"📝 <b>Obs:</b> {html.escape(verdict.note)}")
    lines.append(f"📡 <b>Fonte:</b> {html.escape(offer.source)}")
    lines.append(f'🛒 <a href="{html.escape(offer.url)}">Abrir produto</a>')
    if offer.coupon_url and offer.coupon_url != offer.url:
        lines.append(f'🎟️ <a href="{html.escape(offer.coupon_url)}">Resgatar cupom da loja</a>')
    if offer.post_url and offer.post_url != offer.url:
        lines.append(f'💬 <a href="{html.escape(offer.post_url)}">Ver post original</a>')
    return "\n".join(lines)


def _interleave_by_source(offers: list[RawOffer]) -> list[RawOffer]:
    """Intercala (round-robin) ofertas de diferentes fontes para evitar monopólio de um único canal/loja."""
    buckets: dict[str, list[RawOffer]] = {}
    for o in offers:
        buckets.setdefault(o.source, []).append(o)
    result: list[RawOffer] = []
    keys = list(buckets.keys())
    idx = 0
    while True:
        added = False
        for k in keys:
            if idx < len(buckets[k]):
                result.append(buckets[k][idx])
                added = True
        if not added:
            break
        idx += 1
    return result


async def run_scan_once(
    db: RadarDB,
    ai_filter: HardwareAIFilter,
    bot: TelegramRadarBot,
    max_alerts_per_run: int = 0,
    bootstrap_max_alerts: int = 5,
    max_ai_evals: int = 0,
    bootstrap_max_ai_evals: int = 12,
    time_budget_seconds: float = 240.0,
    sources_override: list | None = None,
) -> str:
    watches = db.list_watches(only_enabled=True)
    sources = (
        list(sources_override)
        if sources_override is not None
        else db.list_sources(only_enabled=True)
    )
    enabled_cats = db.get_categories()
    accepted_condition = db.get_auto_condition()
    any_cat_enabled = any(enabled_cats.values())

    if not sources:
        return "⚠️ Nenhuma fonte cadastrada. Use <code>/addchannel @canal</code>."
    if not watches and not any_cat_enabled:
        return (
            "⚠️ Nenhuma categoria automática nem meta específica está ativa.\n"
            "Use <code>/cats</code> ou <code>/add Produto Preco</code>."
        )

    is_bootstrap = not db.is_bootstrapped()
    alert_limit = bootstrap_max_alerts if is_bootstrap else max_alerts_per_run
    eval_limit = bootstrap_max_ai_evals if is_bootstrap else max_ai_evals
    start_ts = time.monotonic()

    alert_limit_label = "ilimitado" if alert_limit <= 0 else str(alert_limit)
    eval_limit_label = "ilimitado" if eval_limit <= 0 else str(eval_limit)
    print(
        f"[Radar] Iniciando varredura: {len(sources)} fontes, {len(watches)} metas, "
        f"bootstrap={is_bootstrap}, alert_limit={alert_limit_label}, "
        f"eval_limit={eval_limit_label}, budget={time_budget_seconds:.0f}s",
        flush=True,
    )

    offers = await collect_all_offers(sources, watches=watches)
    print(f"[Radar] Coletados {len(offers)} itens totais.", flush=True)
    # Processa as mais recentes primeiro e intercala por fonte (round-robin)
    offers_ordered = _interleave_by_source(list(reversed(offers)))

    checked_ai = 0
    sent_watch_alerts = 0
    sent_cat_alerts = 0
    skipped_seen = 0
    notified_hashes_this_run: set[str] = set()

    # 1) Metas específicas (/add) — sempre têm prioridade
    for offer in offers_ordered:
        for watch in watches:
            pair_hash = f"{offer.offer_hash}::w{watch.id}"
            if db.is_seen(pair_hash):
                skipped_seen += 1
                continue
            if not quick_match_offer(offer, watch):
                continue

            checked_ai += 1
            try:
                verdict = await asyncio.to_thread(ai_filter.evaluate_offer, offer, watch)
            except Exception as exc:
                print(f"[Radar] Erro IA (watch) em '{offer.title}': {exc}", flush=True)
                continue

            if verdict.approved:
                is_record = False
                if verdict.price_brl is not None:
                    is_record = db.update_best_price(watch.id, verdict.price_brl)
                dup = db.find_duplicate_notified(
                    verdict.clean_title, offer.url, verdict.price_brl
                )
                if dup and not is_record:
                    db.mark_seen(
                        pair_hash,
                        offer.source,
                        verdict.clean_title,
                        verdict.price_brl,
                        offer.url,
                        f"Duplicado de produto ja enviado ({dup.get('source', '')})",
                        notified=False,
                    )
                    print(
                        f"[Radar] Duplicata bloqueada (watch): "
                        f"'{verdict.clean_title[:55]}' == '{str(dup.get('title', ''))[:45]}' "
                        f"({dup.get('source', '')})",
                        flush=True,
                    )
                    continue
                await verify_shopee_links(offer)
                msg = format_alert_message(watch, offer, verdict, is_record)
                sent = await bot.send_message(msg)
                db.mark_seen(
                    pair_hash,
                    offer.source,
                    verdict.clean_title,
                    verdict.price_brl,
                    offer.url,
                    verdict.reason,
                    notified=sent,
                )
                if sent:
                    sent_watch_alerts += 1
                    notified_hashes_this_run.add(offer.offer_hash)
                    db.mark_seen(
                        offer.offer_hash,
                        offer.source,
                        verdict.clean_title,
                        verdict.price_brl,
                        offer.url,
                        f"Enviado via meta #{watch.id}",
                        notified=True,
                    )
                    await asyncio.sleep(0.4)
            else:
                db.mark_seen(
                    pair_hash,
                    offer.source,
                    offer.title,
                    verdict.price_brl,
                    offer.url,
                    verdict.reason,
                    notified=False,
                )

    # 2) Envio automático pelas categorias selecionadas
    if any_cat_enabled:
        for offer in offers_ordered:
            if offer.offer_hash in notified_hashes_this_run:
                continue
            if db.is_seen(offer.offer_hash):
                skipped_seen += 1
                continue

            if not looks_like_hardware_candidate(offer):
                db.mark_seen(
                    offer.offer_hash,
                    offer.source,
                    offer.title,
                    offer.price_brl,
                    offer.url,
                    "Descartado no pre-filtro local",
                    notified=False,
                )
                continue

            dup = db.find_duplicate_notified(offer.title, offer.url, offer.price_brl)
            if dup:
                db.mark_seen(
                    offer.offer_hash,
                    offer.source,
                    offer.title,
                    offer.price_brl,
                    offer.url,
                    f"Duplicado de oferta ja enviada ({dup.get('source', '')})",
                    notified=False,
                )
                print(
                    f"[Radar] Duplicata bloqueada (pre-IA): "
                    f"'{offer.title[:55]}' == '{str(dup.get('title', ''))[:45]}' "
                    f"({dup.get('source', '')})",
                    flush=True,
                )
                continue

            reached_alert_limit = alert_limit > 0 and sent_cat_alerts >= alert_limit
            reached_eval_limit = eval_limit > 0 and checked_ai >= eval_limit
            reached_time_budget = time_budget_seconds > 0 and (
                time.monotonic() - start_ts >= time_budget_seconds
            )
            if reached_alert_limit or reached_eval_limit or reached_time_budget:
                if is_bootstrap:
                    # No primeiro run (bootstrap), evita flood/atraso marcando as demais antigas como vistas
                    db.mark_seen(
                        offer.offer_hash,
                        offer.source,
                        offer.title,
                        offer.price_brl,
                        offer.url,
                        "Ignorado no bootstrap inicial (limite de tempo/eval)",
                        notified=False,
                    )
                    continue
                print(
                    f"[Radar] Encerrando ciclo graciosamente "
                    f"(alertas={sent_cat_alerts}/{alert_limit_label}, ia={checked_ai}/{eval_limit_label}, "
                    f"elapsed={time.monotonic() - start_ts:.1f}s).",
                    flush=True,
                )
                break

            checked_ai += 1
            try:
                verdict = await asyncio.to_thread(
                    ai_filter.evaluate_category_offer,
                    offer,
                    enabled_cats,
                    accepted_condition,
                )
            except Exception as exc:
                print(f"[Radar] Erro IA (categoria) em '{offer.title}': {exc}", flush=True)
                continue

            if verdict.approved:
                dup = db.find_duplicate_notified(
                    verdict.clean_title, offer.url, verdict.price_brl
                )
                if dup:
                    db.mark_seen(
                        offer.offer_hash,
                        offer.source,
                        verdict.clean_title,
                        verdict.price_brl,
                        offer.url,
                        f"Duplicado de produto ja enviado ({dup.get('source', '')})",
                        notified=False,
                    )
                    print(
                        f"[Radar] Duplicata bloqueada (pos-IA): "
                        f"'{verdict.clean_title[:55]}' == '{str(dup.get('title', ''))[:45]}' "
                        f"({dup.get('source', '')})",
                        flush=True,
                    )
                    continue
                await verify_shopee_links(offer)
                msg = format_category_alert_message(offer, verdict)
                sent = await bot.send_message(msg)
                db.mark_seen(
                    offer.offer_hash,
                    offer.source,
                    verdict.clean_title,
                    verdict.price_brl,
                    offer.url,
                    verdict.reason,
                    notified=sent,
                )
                if sent:
                    sent_cat_alerts += 1
                    notified_hashes_this_run.add(offer.offer_hash)
                    sent_label = (
                        f"#{sent_cat_alerts}"
                        if alert_limit <= 0
                        else f"{sent_cat_alerts}/{alert_limit}"
                    )
                    print(
                        f"[Radar] Alerta enviado ({sent_label}): "
                        f"[{verdict.category}] {verdict.clean_title[:55]} | {fmt_brl(verdict.price_brl)}",
                        flush=True,
                    )
                    await asyncio.sleep(0.4)
            else:
                db.mark_seen(
                    offer.offer_hash,
                    offer.source,
                    offer.title,
                    verdict.price_brl,
                    offer.url,
                    verdict.reason,
                    notified=False,
                )

    if is_bootstrap:
        db.set_bootstrapped(True)
    db.trim_seen(5000)

    total_sent = sent_watch_alerts + sent_cat_alerts
    summary = (
        f"✅ Varredura concluída:\n"
        f"• Fontes lidas: <b>{len(sources)}</b> ({len(offers)} posts)\n"
        f"• Avaliados pela IA: <b>{checked_ai}</b>\n"
        f"• Metas atingidas: <b>{sent_watch_alerts}</b>\n"
        f"• Ofertas por categoria: <b>{sent_cat_alerts}</b>"
        + (" (bootstrap inicial)" if is_bootstrap else "")
    )
    print(
        f"[Radar] Scan ok: fontes={len(sources)} posts={len(offers)} "
        f"ia={checked_ai} metas={sent_watch_alerts} cats={sent_cat_alerts} "
        f"total={total_sent} vistos={skipped_seen} bootstrap={is_bootstrap}",
        flush=True,
    )
    return summary


def trigger_cloud_workflow_if_due(
    repo: str,
    workflow: str = "hardware-radar.yml",
    min_interval_seconds: int = 210,
) -> None:
    """
    Dispara silenciosamente o workflow do GitHub Actions via `gh` CLI quando não há
    execução ativa/enfileirada nem execução recente dentro de `min_interval_seconds`.
    Nunca interrompe a varredura local da OLX em caso de falha.
    """
    repo = repo.strip()
    if not repo:
        return
    try:
        gh_bin = shutil.which("gh")
        if not gh_bin:
            for candidate in (
                r"C:\Program Files\GitHub CLI\gh.exe",
                r"C:\Program Files (x86)\GitHub CLI\gh.exe",
            ):
                if Path(candidate).exists():
                    gh_bin = candidate
                    break
        if not gh_bin:
            print("[CloudTrigger] gh CLI nao encontrado; pulando disparo.", flush=True)
            return

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        check = subprocess.run(
            [
                gh_bin,
                "run",
                "list",
                "-R",
                repo,
                "--workflow",
                workflow,
                "--limit",
                "1",
                "--json",
                "status,createdAt",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=creationflags,
        )
        if check.returncode == 0 and check.stdout.strip():
            try:
                runs = json.loads(check.stdout)
            except json.JSONDecodeError:
                runs = []
            if isinstance(runs, list) and runs:
                last = runs[0] or {}
                status = str(last.get("status") or "").lower()
                if status in {"in_progress", "queued", "waiting", "pending", "requested"}:
                    print(
                        f"[CloudTrigger] Execucao ja ativa/enfileirada ({status}); pulando disparo.",
                        flush=True,
                    )
                    return
                created_raw = str(last.get("createdAt") or "").strip()
                if created_raw:
                    try:
                        created_dt = datetime.fromisoformat(
                            created_raw.replace("Z", "+00:00")
                        )
                        age = (datetime.now(timezone.utc) - created_dt).total_seconds()
                        if age < min_interval_seconds:
                            print(
                                f"[CloudTrigger] Ultima execucao recente "
                                f"({age:.0f}s < {min_interval_seconds}s); pulando disparo.",
                                flush=True,
                            )
                            return
                    except ValueError:
                        pass

        run = subprocess.run(
            [gh_bin, "workflow", "run", workflow, "-R", repo],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=creationflags,
        )
        if run.returncode == 0:
            print(
                f"[CloudTrigger] Workflow '{workflow}' disparado em {repo}.",
                flush=True,
            )
        else:
            err = (run.stderr or run.stdout or "").strip().replace("\n", " ")[:180]
            print(
                f"[CloudTrigger] Falha ao disparar '{workflow}' em {repo} "
                f"(exit={run.returncode}): {err}",
                flush=True,
            )
    except Exception as exc:
        print(f"[CloudTrigger] Erro inesperado: {exc}", flush=True)


async def async_main(
    once: bool = False,
    cloud_once: bool = False,
    only_olx: bool = False,
    trigger_cloud_repo: str = "",
) -> None:
    project_root = Path(__file__).resolve().parent.parent
    load_dotenv(project_root / ".env")

    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    poll_interval = max(
        60,
        int(
            os.getenv("OLX_POLL_INTERVAL_SECONDS", "600")
            if only_olx
            else os.getenv("POLL_INTERVAL_SECONDS", "180")
        ),
    )
    max_alerts = max(
        0,
        int(os.getenv("MAX_ALERTS_PER_RUN", "0")),
    )
    bootstrap_max = max(
        0,
        int(os.getenv("BOOTSTRAP_MAX_ALERTS", "3" if only_olx else "5")),
    )
    max_ai_evals = max(
        0,
        int(os.getenv("MAX_AI_EVALS_PER_RUN", "0")),
    )
    bootstrap_max_ai_evals = max(
        0,
        int(os.getenv("BOOTSTRAP_MAX_AI_EVALS", "8" if only_olx else "12")),
    )
    time_budget = max(
        30.0,
        float(os.getenv("SCAN_TIME_BUDGET_SECONDS", "150" if only_olx else "240")),
    )
    default_state = DEFAULT_OLX_LOCAL_STATE_PATH if only_olx else DEFAULT_STATE_PATH
    state_file = (
        os.getenv("OLX_LOCAL_STATE_PATH", str(default_state))
        if only_olx
        else os.getenv("RADAR_STATE_PATH", str(default_state))
    )
    state_path = Path(state_file)
    if not state_path.is_absolute():
        state_path = project_root / state_path

    if not gemini_key:
        raise SystemExit("Erro: defina GEMINI_API_KEY no arquivo .env ou nos GitHub Secrets")
    if not tg_token:
        raise SystemExit("Erro: defina TELEGRAM_BOT_TOKEN no arquivo .env ou nos GitHub Secrets")

    db = RadarDB(state_path)
    ai_filter = HardwareAIFilter(api_key=gemini_key)

    scan_lock = asyncio.Lock()

    async def safe_scan() -> str:
        async with scan_lock:
            if only_olx:
                override = [s for s in db.list_sources(only_enabled=True) if s.kind == "olx"]
            elif cloud_once:
                # OLX bloqueia IPs de datacenter (403); fica a cargo do monitor local leve.
                override = [s for s in db.list_sources(only_enabled=True) if s.kind != "olx"]
            else:
                override = None
            return await run_scan_once(
                db,
                ai_filter,
                bot,
                max_alerts_per_run=max_alerts,
                bootstrap_max_alerts=bootstrap_max,
                max_ai_evals=max_ai_evals,
                bootstrap_max_ai_evals=bootstrap_max_ai_evals,
                time_budget_seconds=time_budget,
                sources_override=override,
            )

    bot = TelegramRadarBot(
        token=tg_token,
        owner_chat_id=tg_chat_id,
        db=db,
        on_manual_check=safe_scan,
    )

    if cloud_once:
        await bot.process_pending_updates()
        summary = await safe_scan()
        print(summary, flush=True)
        return

    if once:
        if trigger_cloud_repo.strip():
            await asyncio.to_thread(trigger_cloud_workflow_if_due, trigger_cloud_repo.strip())
        summary = await safe_scan()
        print(summary, flush=True)
        return

    if only_olx:
        print(
            f"[Radar OLX Local] Iniciado! Intervalo: {poll_interval}s | "
            f"Estado isolado: {state_path} (sem conflitar com GitHub Actions)",
            flush=True,
        )
        while True:
            try:
                if trigger_cloud_repo.strip():
                    await asyncio.to_thread(
                        trigger_cloud_workflow_if_due, trigger_cloud_repo.strip()
                    )
                await safe_scan()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[Radar OLX Local] Erro na varredura: {exc}", flush=True)
            await asyncio.sleep(poll_interval)

    print(
        f"[Radar] Iniciado! Intervalo de varredura: {poll_interval}s | "
        f"Modelos: Gemini Decision 2 + Gemini 3.5 Flash Lite | Estado: {state_path}",
        flush=True,
    )

    async def periodic_scanner() -> None:
        while True:
            try:
                await safe_scan()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[Radar] Erro na varredura periodica: {exc}", flush=True)
            await asyncio.sleep(poll_interval)

    await asyncio.gather(bot.poll_forever(), periodic_scanner())


def main() -> None:
    project_root = Path(__file__).resolve().parent.parent
    _configure_headless_logging(project_root)

    parser = argparse.ArgumentParser(description="Radar Automático de Hardware")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Executa apenas uma varredura e encerra.",
    )
    parser.add_argument(
        "--cloud-once",
        action="store_true",
        help="Processa comandos pendentes no Telegram, executa uma varredura e encerra (GitHub Actions 24/7).",
    )
    parser.add_argument(
        "--only-olx",
        action="store_true",
        help="Monitora apenas a OLX Brasil (com Garantia) usando estado isolado, sem disputar getUpdates do bot.",
    )
    parser.add_argument(
        "--trigger-cloud-repo",
        default="",
        help="Dispara também o workflow do GitHub Actions (ex.: owner/repo) quando não houver execução recente.",
    )
    args = parser.parse_args()
    try:
        asyncio.run(
            async_main(
                once=args.once,
                cloud_once=args.cloud_once,
                only_olx=args.only_olx,
                trigger_cloud_repo=args.trigger_cloud_repo,
            )
        )
    except KeyboardInterrupt:
        print("\n[Radar] Encerrado pelo usuario.", flush=True)


if __name__ == "__main__":
    main()
