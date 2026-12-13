"""Operations helpers: structured logging with secret redaction, alerts (Telegram / webhook),
audit logging and health checks."""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone

from .config import Settings

log = logging.getLogger("ops")

_SECRET_RE = re.compile(r"(signature=|X-MBX-APIKEY[\"':\s]+|api[_-]?key[\"'=:\s]+|secret[\"'=:\s]+|bot)([A-Za-z0-9:_\-]{12,})",
                        re.IGNORECASE)


def redact(text: str) -> str:
    return _SECRET_RE.sub(lambda m: m.group(1) + "***", text)


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        red = redact(msg)
        if red != msg:
            record.msg, record.args = red, ()
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(), "level": record.levelname,
               "logger": record.name, "msg": record.getMessage()}
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


def setup_logging(s: Settings) -> None:
    handler = logging.StreamHandler()
    handler.addFilter(RedactFilter())
    handler.setFormatter(JsonFormatter() if s.log_json else
                         logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)


# ------------------------------------------------------------------ alerts
class Alerter:
    """Sends short operational alerts. Never raises: alerting must not break trading.
    Identical messages are suppressed for `dedupe_s` seconds."""

    def __init__(self, s: Settings, transport=None, dedupe_s: int = 300):
        self.s = s
        self.dedupe_s = dedupe_s
        self._sent: dict[str, float] = {}
        self._transport = transport  # injectable for tests: callable(url, json) -> None
        self.outbox: list[str] = []  # last messages, for tests and the dashboard

    @property
    def enabled(self) -> bool:
        return bool(self.s.telegram_bot_token.get_secret_value() and self.s.telegram_chat_id) or bool(self.s.alert_webhook_url)

    def _post(self, url: str, payload: dict) -> None:
        if self._transport:
            self._transport(url, payload)
            return
        import httpx
        httpx.post(url, json=payload, timeout=10).raise_for_status()  # a bad token must count as a failure

    def send(self, level: str, text: str, key: str | None = None) -> bool:
        text = redact(f"[{level.upper()}] tradebot ({self.s.mode}): {text}")[:3500]
        k = key or text
        now = time.time()
        if now - self._sent.get(k, 0) < self.dedupe_s:
            return False
        self._sent[k] = now
        self.outbox = (self.outbox + [text])[-50:]
        if not self.enabled:
            log.info("alert (no channel configured): %s", text)
            return False
        try:
            tok = self.s.telegram_bot_token.get_secret_value()
            if tok and self.s.telegram_chat_id:
                self._post(f"https://api.telegram.org/bot{tok}/sendMessage",
                           {"chat_id": self.s.telegram_chat_id, "text": text, "disable_web_page_preview": True})
            if self.s.alert_webhook_url:
                self._post(self.s.alert_webhook_url, {"text": text, "level": level})
            return True
        except Exception as e:  # never break the caller
            log.warning("alert delivery failed: %s", redact(str(e)))
            return False


def audit(conn, actor: str, action: str, detail: dict | None = None) -> None:
    conn.execute("INSERT INTO audit_log (actor, action, detail) VALUES (%s, %s, %s)",
                 (actor, action, json.dumps(detail or {}, default=str)))


def health(conn, s: Settings, now: datetime | None = None, venue: str | None = None) -> dict:
    """Health summary used by the CLI, the compose healthcheck, the watchdog and the dashboard."""
    from . import db
    now = now or datetime.now(timezone.utc)
    out: dict = {"ok": True, "problems": []}
    venue = venue or s.mode
    hb = db.get_state(conn, f"heartbeat:{venue}") or (db.get_state(conn, "heartbeat") if venue == "paper" else None)
    out["venue"] = venue
    if not hb:
        out["ok"] = False
        out["problems"].append("no trader heartbeat yet")
    else:
        age = (now - datetime.fromisoformat(hb["ts"])).total_seconds()
        out["heartbeat_age_s"] = round(age, 1)
        if age > s.heartbeat_alert_after_s:
            out["ok"] = False
            out["problems"].append(f"trader heartbeat is {age:.0f}s old")
        for sym, a in (hb.get("data_age_s") or {}).items():
            if a > s.max_data_staleness_s:
                out["problems"].append(f"{sym} price data is {a:.0f}s old")
        if hb.get("halted"):
            out["problems"].append(f"risk halt: {hb.get('halt_reason')}")
        if hb.get("reconciliation") and hb["reconciliation"] != "ok":
            out["ok"] = False
            out["problems"].append(f"reconciliation: {hb['reconciliation']}")
    col = db.get_state(conn, "collector_heartbeat")
    if col:
        age = (now - datetime.fromisoformat(col["ts"])).total_seconds()
        out["collector_age_s"] = round(age, 1)
        if age > s.heartbeat_alert_after_s:
            out["problems"].append(f"collector heartbeat is {age:.0f}s old")
    return out
