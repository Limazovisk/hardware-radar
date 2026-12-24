from __future__ import annotations

import asyncio
import base64
import hmac
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import sys
from typing import Optional
from urllib.parse import parse_qs, urlparse

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from radar.ai_filter import HardwareAIFilter
from radar.collectors import fetch_olx_search
from radar.db import RadarDB
from radar.main import run_scan_once
from radar.telegram_bot import TelegramRadarBot

OLX_PROBE_URL = "https://www.olx.com.br/informatica/pecas-de-hardware?opst=2&sf=1"
TMP_STATE_PATH = Path("/tmp/olx_vercel_state.json")
GH_STATE_PATH = "state/olx_vercel_state.json"


async def _load_state_from_github(
    token: str, repo: str, branch: str = "main"
) -> tuple[Optional[str], Optional[str]]:
    url = f"https://api.github.com/repos/{repo}/contents/{GH_STATE_PATH}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url, headers=headers, params={"ref": branch})
        if resp.status_code == 404:
            return None, None
        resp.raise_for_status()
        data = resp.json()
        raw_b64 = data.get("content", "")
        content = base64.b64decode(raw_b64).decode("utf-8")
        return content, data.get("sha")


async def _save_state_to_github(
    token: str,
    repo: str,
    content: str,
    sha: Optional[str],
    branch: str = "main",
) -> bool:
    url = f"https://api.github.com/repos/{repo}/contents/{GH_STATE_PATH}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    payload = {
        "message": "chore: update olx vercel state [skip ci]",
        "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.put(url, headers=headers, json=payload)
        if resp.status_code in (200, 201):
            return True
        print(f"[Vercel] Erro ao salvar estado no GitHub ({resp.status_code}): {resp.text[:200]}", flush=True)
        return False


async def _run_probe() -> dict:
    region = os.getenv("VERCEL_REGION", "local")
    timeout = httpx.Timeout(connect=6.0, read=12.0, write=6.0, pool=6.0)
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            items = await fetch_olx_search(client, OLX_PROBE_URL)
        return {
            "ok": True,
            "vercel_region": region,
            "olx_items_with_garantia": len(items),
            "samples": [
                {"title": it.title, "price_brl": it.price_brl, "url": it.url}
                for it in items[:3]
            ],
            "error": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "vercel_region": region,
            "olx_items_with_garantia": 0,
            "samples": [],
            "error": str(exc)[:300],
        }


async def _run_olx_scan() -> dict:
    region = os.getenv("VERCEL_REGION", "local")
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not gemini_key or not tg_token or not tg_chat_id:
        return {
            "ok": False,
            "vercel_region": region,
            "error": "Configure GEMINI_API_KEY, TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID na Vercel.",
        }

    gh_token = os.getenv("GH_STATE_TOKEN", "").strip()
    gh_repo = os.getenv("GH_STATE_REPO", "").strip()
    gh_branch = os.getenv("GH_STATE_BRANCH", "main").strip() or "main"

    TMP_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    before_content: Optional[str] = None
    gh_sha: Optional[str] = None

    if gh_token and gh_repo:
        try:
            loaded_content, gh_sha = await _load_state_from_github(gh_token, gh_repo, gh_branch)
            if loaded_content:
                TMP_STATE_PATH.write_text(loaded_content, encoding="utf-8")
                before_content = loaded_content
            elif TMP_STATE_PATH.exists():
                TMP_STATE_PATH.unlink()
        except Exception as exc:
            print(f"[Vercel] Aviso ao ler estado do GitHub: {exc}", flush=True)

    db = RadarDB(TMP_STATE_PATH)
    olx_sources = [s for s in db.list_sources(only_enabled=True) if s.kind == "olx"]
    ai_filter = HardwareAIFilter(api_key=gemini_key)

    async def _noop_check() -> str:
        return ""

    bot = TelegramRadarBot(
        token=tg_token,
        owner_chat_id=tg_chat_id,
        db=db,
        on_manual_check=_noop_check,
    )

    summary = await run_scan_once(
        db=db,
        ai_filter=ai_filter,
        bot=bot,
        max_alerts_per_run=5,
        bootstrap_max_alerts=3,
        max_ai_evals=8,
        bootstrap_max_ai_evals=6,
        time_budget_seconds=35.0,
        sources_override=olx_sources,
    )

    persisted = False
    if gh_token and gh_repo and TMP_STATE_PATH.exists():
        after_content = TMP_STATE_PATH.read_text(encoding="utf-8")
        if after_content != before_content:
            persisted = await _save_state_to_github(
                gh_token, gh_repo, after_content, gh_sha, gh_branch
            )

    return {
        "ok": True,
        "vercel_region": region,
        "persisted_to_github": persisted,
        "summary": summary,
    }


class handler(BaseHTTPRequestHandler):
    def _send_json(self, status_code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _is_authorized(self, query_params: dict[str, list[str]]) -> bool:
        expected = os.getenv("CRON_SECRET", "").strip()
        if not expected:
            return False
        provided = ""
        auth_header = (self.headers.get("Authorization") or "").strip()
        if auth_header.lower().startswith("bearer "):
            provided = auth_header[7:].strip()
        elif "secret" in query_params and query_params["secret"]:
            provided = query_params["secret"][0].strip()
        if not provided:
            return False
        return hmac.compare_digest(provided, expected)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if not self._is_authorized(params):
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return

        is_probe = params.get("probe", ["0"])[0].lower() in {"1", "true", "yes"}
        try:
            if is_probe:
                result = asyncio.run(_run_probe())
            else:
                result = asyncio.run(_run_olx_scan())
            self._send_json(200, result)
        except Exception as exc:
            self._send_json(
                500,
                {
                    "ok": False,
                    "vercel_region": os.getenv("VERCEL_REGION", "local"),
                    "error": str(exc)[:400],
                },
            )
