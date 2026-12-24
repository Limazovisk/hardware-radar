from __future__ import annotations

import asyncio
import html
import re
from typing import Awaitable, Callable, Optional

import httpx

from .db import (
    AUTO_CATEGORY_ORDER,
    CATEGORY_LABELS,
    RadarDB,
    VALID_CATEGORIES,
    VALID_CONDITIONS,
)


def fmt_brl(value: Optional[float]) -> str:
    if value is None:
        return "não informado"
    s = f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {s}"


class TelegramRadarBot:
    def __init__(
        self,
        token: str,
        owner_chat_id: str,
        db: RadarDB,
        on_manual_check: Callable[[], Awaitable[str]],
    ) -> None:
        self.token = token.strip()
        self.owner_chat_id = str(owner_chat_id or "").strip()
        self.db = db
        self.on_manual_check = on_manual_check
        self.base_url = f"https://api.telegram.org/bot{self.token}"
        self._offset = self.db.get_telegram_offset()

    async def send_message(
        self,
        text: str,
        chat_id: Optional[str] = None,
        disable_preview: bool = False,
    ) -> bool:
        target = str(chat_id or self.owner_chat_id).strip()
        if not target:
            print("[Telegram] TELEGRAM_CHAT_ID ainda nao definido. Mande /start ao bot.", flush=True)
            return False
        payload = {
            "chat_id": target,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": disable_preview,
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            for attempt in range(2):
                resp = await client.post(
                    f"{self.base_url}/sendMessage",
                    json=payload,
                )
                if resp.status_code == 200:
                    return True
                if resp.status_code == 429 and attempt == 0:
                    retry_after = 3.0
                    try:
                        data = resp.json()
                        params = data.get("parameters") or {}
                        if "retry_after" in params:
                            retry_after = min(15.0, max(1.0, float(params["retry_after"])))
                    except Exception:
                        pass
                    print(
                        f"[Telegram] Rate limit (429), aguardando {retry_after + 0.5:.1f}s para reenviar...",
                        flush=True,
                    )
                    await asyncio.sleep(retry_after + 0.5)
                    continue
                print(f"[Telegram] Erro ao enviar ({resp.status_code}): {resp.text}", flush=True)
                return False
            return False

    async def process_pending_updates(self) -> int:
        """
        Consome de forma não-bloqueante todos os comandos enviados no Telegram desde a última execução.
        Ideal para o modo 24/7 no GitHub Actions (--cloud-once), persistindo o offset em JSON.
        """
        processed = 0
        async with httpx.AsyncClient(timeout=15.0) as client:
            while True:
                try:
                    resp = await client.get(
                        f"{self.base_url}/getUpdates",
                        params={"timeout": 0, "offset": self._offset, "limit": 50},
                    )
                    if resp.status_code != 200:
                        print(f"[Telegram] getUpdates HTTP {resp.status_code}", flush=True)
                        break
                    data = resp.json()
                    results = data.get("result", [])
                    if not results:
                        break
                    for upd in results:
                        next_offset = int(upd["update_id"]) + 1
                        if next_offset > self._offset:
                            self._offset = next_offset
                            self.db.set_telegram_offset(self._offset)
                        msg = upd.get("message") or {}
                        text = (msg.get("text") or "").strip()
                        chat = msg.get("chat") or {}
                        chat_id = str(chat.get("id", ""))
                        if text and chat_id:
                            await self._handle_command(chat_id, text)
                            processed += 1
                    if len(results) < 50:
                        break
                except Exception as exc:
                    print(f"[Telegram] Erro ao processar updates pendentes: {exc}", flush=True)
                    break
        if processed:
            print(f"[Telegram] {processed} comando(s) pendente(s) processado(s).", flush=True)
        return processed

    async def poll_forever(self) -> None:
        print("[Telegram] Bot escutando comandos...", flush=True)
        async with httpx.AsyncClient(timeout=35.0) as client:
            while True:
                try:
                    resp = await client.get(
                        f"{self.base_url}/getUpdates",
                        params={"timeout": 25, "offset": self._offset},
                    )
                    if resp.status_code != 200:
                        print(f"[Telegram] getUpdates HTTP {resp.status_code}", flush=True)
                        await asyncio.sleep(5)
                        continue
                    data = resp.json()
                    for upd in data.get("result", []):
                        next_offset = int(upd["update_id"]) + 1
                        if next_offset > self._offset:
                            self._offset = next_offset
                            self.db.set_telegram_offset(self._offset)
                        msg = upd.get("message") or {}
                        text = (msg.get("text") or "").strip()
                        chat = msg.get("chat") or {}
                        chat_id = str(chat.get("id", ""))
                        if text and chat_id:
                            await self._handle_command(chat_id, text)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"[Telegram] Erro no polling: {exc}", flush=True)
                    await asyncio.sleep(5)

    async def _handle_command(self, chat_id: str, text: str) -> None:
        # Se o dono ainda nao definiu TELEGRAM_CHAT_ID no .env, ajuda no setup
        if not self.owner_chat_id:
            self.owner_chat_id = chat_id
            await self.send_message(
                f"✅ <b>Chat conectado!</b>\n"
                f"Seu <code>TELEGRAM_CHAT_ID</code> é: <code>{chat_id}</code>\n"
                f"Salve esse número no seu arquivo <code>.env</code> (ou nos GitHub Secrets) para manter fixo nas próximas execuções.\n\n"
                + self._help_text(),
                chat_id=chat_id,
                disable_preview=True,
            )
            return

        # Seguranca: ignora comandos de terceiros
        if chat_id != self.owner_chat_id:
            return

        parts = text.split(maxsplit=1)
        cmd = parts[0].lower().split("@")[0]
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in {"/start", "/help", "/ajuda"}:
            await self.send_message(self._help_text(), disable_preview=True)
            return

        if cmd in {"/cats", "/categorias"}:
            await self._cmd_cats()
            return

        if cmd == "/toggle":
            await self._cmd_toggle(arg)
            return

        if cmd in {"/condicao", "/condition"}:
            await self._cmd_condition(arg)
            return

        if cmd == "/add":
            await self._cmd_add(arg)
            return

        if cmd == "/list":
            await self._cmd_list()
            return

        if cmd in {"/del", "/rm", "/remove"}:
            await self._cmd_del(arg)
            return

        if cmd in {"/channels", "/fontes"}:
            await self._cmd_channels()
            return

        if cmd == "/addchannel":
            if not arg:
                await self.send_message("Use: <code>/addchannel @nome_do_canal</code>")
                return
            added = self.db.add_source("telegram", arg)
            clean = arg.strip().lstrip("@").lower()
            msg = (
                f"✅ Canal <b>@{html.escape(clean)}</b> adicionado!"
                if added
                else f"ℹ️ Canal <b>@{html.escape(clean)}</b> já estava na lista."
            )
            await self.send_message(msg)
            return

        if cmd == "/delchannel":
            if not arg:
                await self.send_message("Use: <code>/delchannel @nome_do_canal</code>")
                return
            ok = self.db.delete_source(arg)
            msg = "🗑️ Fonte removida." if ok else "❌ Fonte não encontrada."
            await self.send_message(msg)
            return

        if cmd == "/addrss":
            if not arg.startswith("http"):
                await self.send_message("Use: <code>/addrss https://site.com/feed.xml</code>")
                return
            added = self.db.add_source("rss", arg)
            await self.send_message(
                "✅ Feed RSS adicionado!" if added else "ℹ️ Esse feed já estava cadastrado."
            )
            return

        if cmd == "/check":
            await self.send_message("🔎 Iniciando varredura manual agora...")
            summary = await self.on_manual_check()
            await self.send_message(summary, disable_preview=True)
            return

        if cmd == "/stats":
            st = self.db.stats()
            await self.send_message(
                f"📊 <b>Status do Radar de Hardware</b>\n"
                f"• Categorias automáticas ativas: <b>{st['categories']}/{len(AUTO_CATEGORY_ORDER)}</b>\n"
                f"• Condição global: <b>{self.db.get_auto_condition()}</b>\n"
                f"• Metas específicas (/add): <b>{st['watches']}</b>\n"
                f"• Fontes monitoradas: <b>{st['sources']}</b>\n"
                f"• Ofertas analisadas: <b>{st['seen']}</b>\n"
                f"• Alertas enviados: <b>{st['notified']}</b>"
            )
            return

        await self.send_message(
            "Comando não reconhecido. Envie /help para ver os comandos."
        )

    async def _cmd_cats(self) -> None:
        cats = self.db.get_categories()
        cond = self.db.get_auto_condition()
        lines = ["📦 <b>Envio automático por categorias:</b>"]
        for cat in AUTO_CATEGORY_ORDER:
            enabled = cats.get(cat, True)
            icon = "✅" if enabled else "❌"
            label = CATEGORY_LABELS.get(cat, cat)
            lines.append(f"{icon} {label} (<code>{cat}</code>)")
        lines.append(f"\n🔧 <b>Condição aceita:</b> <code>{cond}</code>")
        lines.append(
            "\nUse <code>/toggle gpu</code> para ligar/desligar ou "
            "<code>/condicao novo|usado|ambos</code>."
        )
        await self.send_message("\n".join(lines), disable_preview=True)

    async def _cmd_toggle(self, arg: str) -> None:
        cat = arg.strip().lower()
        result = self.db.toggle_category(cat)
        if result is None:
            valid = ", ".join(f"<code>{c}</code>" for c in AUTO_CATEGORY_ORDER)
            await self.send_message(
                f"❌ Categoria inválida.\nUse uma destas: {valid}\n"
                "Exemplo: <code>/toggle gabinete</code>"
            )
            return
        label = CATEGORY_LABELS.get(cat, cat)
        status = "✅ <b>ATIVADA</b>" if result else "❌ <b>DESATIVADA</b>"
        await self.send_message(f"{label} — {status}")

    async def _cmd_condition(self, arg: str) -> None:
        cond = arg.strip().lower()
        if not self.db.set_auto_condition(cond):
            await self.send_message(
                "❌ Condição inválida.\nUse: <code>/condicao novo</code>, "
                "<code>/condicao usado</code> ou <code>/condicao ambos</code>."
            )
            return
        await self.send_message(
            f"✅ Condição global do modo automático atualizada para: <b>{cond}</b>"
        )

    async def _cmd_add(self, arg: str) -> None:
        if not arg:
            await self.send_message(
                "Use um destes formatos:\n"
                "• <code>/add RTX 5070 4200</code>\n"
                "• <code>/add RTX 5070 4200 novo</code>\n"
                "• <code>/add Ryzen 7 9800X3D | 2900 | novo | cpu</code>",
                disable_preview=True,
            )
            return

        name = ""
        max_price: Optional[float] = None
        condition = "ambos"
        category = "geral"

        if "|" in arg:
            segs = [s.strip() for s in arg.split("|")]
            name = segs[0]
            if len(segs) >= 2:
                max_price = _parse_price(segs[1])
            if len(segs) >= 3 and segs[2].lower() in VALID_CONDITIONS:
                condition = segs[2].lower()
            if len(segs) >= 4 and segs[3].lower() in VALID_CATEGORIES:
                category = segs[3].lower()
        else:
            tokens = arg.split()
            if tokens and tokens[-1].lower() in VALID_CONDITIONS:
                condition = tokens.pop().lower()
            if tokens:
                max_price = _parse_price(tokens[-1])
                if max_price is not None:
                    tokens.pop()
            name = " ".join(tokens).strip()

        if not name or max_price is None or max_price <= 0:
            await self.send_message(
                "❌ Não consegui entender o produto e o preço.\n"
                "Exemplo: <code>/add RX 9070 XT 4500 novo</code>"
            )
            return

        item = self.db.add_watch(name, max_price, condition, category)
        await self.send_message(
            f"✅ <b>Alerta #{item.id} criado!</b>\n"
            f"• Produto: <b>{html.escape(item.name)}</b>\n"
            f"• Preço máximo: <b>{fmt_brl(item.max_price)}</b>\n"
            f"• Condição: <b>{item.condition_pref}</b>\n"
            f"• Categoria: <b>{item.category}</b>"
        )

    async def _cmd_list(self) -> None:
        items = self.db.list_watches()
        if not items:
            await self.send_message(
                "📭 Nenhuma meta específica cadastrada.\n"
                "O envio automático por categorias continua ativo (veja com /cats).\n"
                "Para criar uma meta com preço-alvo: <code>/add RTX 4060 1900 novo</code>"
            )
            return

        lines = ["🎯 <b>Suas metas específicas de hardware:</b>"]
        for it in items:
            best = f" · menor visto: {fmt_brl(it.best_price_seen)}" if it.best_price_seen else ""
            lines.append(
                f"<b>#{it.id}</b> — {html.escape(it.name)} | até <b>{fmt_brl(it.max_price)}</b> "
                f"({it.condition_pref}){best}"
            )
        await self.send_message("\n".join(lines), disable_preview=True)

    async def _cmd_del(self, arg: str) -> None:
        if not arg.isdigit():
            await self.send_message("Use: <code>/del 1</code> (informe o número do alerta visto no /list)")
            return
        ok = self.db.delete_watch(int(arg))
        await self.send_message(
            f"🗑️ Alerta #{arg} removido." if ok else f"❌ Alerta #{arg} não encontrado."
        )

    async def _cmd_channels(self) -> None:
        sources = self.db.list_sources(only_enabled=False)
        grouped: dict[str, list[str]] = {}
        for s in sources:
            prefix = "@" if s.kind == "telegram" else ""
            grouped.setdefault(s.kind, []).append(f"{prefix}{s.target}")

        lines = [f"📡 <b>Fontes monitoradas ({len(sources)}):</b>"]
        labels = {
            "telegram": "💬 Canais Telegram",
            "olx": "🛡️ OLX Brasil (Garantia)",
            "kabum": "🛒 KaBuM! (API oficial)",
            "guerradigital": "⚔️ Guerra Digital",
            "rss": "📰 Feeds RSS",
        }
        for kind in ("telegram", "olx", "kabum", "guerradigital", "rss"):
            items = grouped.pop(kind, [])
            if not items:
                continue
            lines.append(f"\n<b>{labels.get(kind, kind)} ({len(items)}):</b>")
            if kind == "telegram":
                lines.append(", ".join(f"<code>{html.escape(x)}</code>" for x in items))
            else:
                for x in items:
                    short = x if len(x) <= 58 else x[:55] + "..."
                    lines.append(f"• <code>{html.escape(short)}</code>")
        for kind, items in grouped.items():
            lines.append(f"\n<b>{html.escape(kind)} ({len(items)}):</b>")
            for x in items:
                lines.append(f"• <code>{html.escape(x[:58])}</code>")
        lines.append("\nPara adicionar: <code>/addchannel @canal</code> ou <code>/addrss https://...</code>")
        await self.send_message("\n".join(lines), disable_preview=True)

    @staticmethod
    def _help_text() -> str:
        return (
            "🤖 <b>Radar Automático de Hardware (24/7)</b>\n\n"
            "<b>Envio automático por categorias:</b>\n"
            "• <code>/cats</code> — mostra categorias ligadas e condição global\n"
            "• <code>/toggle gpu</code> — liga/desliga uma categoria\n"
            "• <code>/condicao ambos</code> — escolhe <code>novo</code>, <code>usado</code> ou <code>ambos</code>\n\n"
            "<b>Metas com preço-alvo:</b>\n"
            "• <code>/add RTX 5070 4200 novo</code> — alerta quando bater o preço\n"
            "• <code>/list</code> — lista suas metas e menores preços vistos\n"
            "• <code>/del 1</code> — remove uma meta\n\n"
            "<b>Fontes e controle:</b>\n"
            "• <code>/check</code> — faz uma varredura imediata agora\n"
            "• <code>/channels</code> — lista fontes/canais monitorados\n"
            "• <code>/addchannel @canal</code> — adiciona canal público do Telegram\n"
            "• <code>/delchannel @canal</code> — remove fonte\n"
            "• <code>/addrss https://...</code> — adiciona feed RSS\n"
            "• <code>/stats</code> — estatísticas do radar"
        )


def _parse_price(raw: str) -> Optional[float]:
    cleaned = re.sub(r"[^0-9.,]", "", raw.strip())
    if not cleaned:
        return None
    # Formato BR (ex: 4.200,50 ou 4.200)
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif cleaned.count(".") == 1 and len(cleaned.split(".")[1]) == 3:
        cleaned = cleaned.replace(".", "")
    elif cleaned.count(".") > 1:
        cleaned = cleaned.replace(".", "")
    try:
        return float(cleaned)
    except ValueError:
        return None
