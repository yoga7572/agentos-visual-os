from __future__ import annotations

import threading
from datetime import datetime, timezone
from email.header import Header
from typing import Any, Callable
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from executor.io import atomic_write_json, locked, read_json, utc_now
from executor.remote import normalize_origin
from server.redact import redact_string


Sender = Callable[[str, bytes, dict[str, str], float], None]


def _validate_ntfy_url(value: str) -> str:
    parsed = urlsplit(str(value or "").strip())
    if not parsed.scheme or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("ntfy URL must be an absolute topic URL without credentials, query, or fragment")
    loopback = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    if parsed.scheme != "https" and not (loopback and parsed.scheme == "http"):
        raise ValueError("non-loopback ntfy URL must use https")
    if parsed.path in {"", "/"}:
        raise ValueError("ntfy URL must include a topic path")
    return str(value).strip()


def _default_sender(url: str, body: bytes, headers: dict[str, str], timeout: float) -> None:
    request = Request(url, data=body, headers=headers, method="POST")
    with urlopen(request, timeout=timeout) as response:  # noqa: S310 - URL is strictly validated above.
        if not 200 <= response.status < 300:
            raise OSError(f"ntfy returned HTTP {response.status}")


def _age_seconds(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds())


class NotificationDispatcher:
    def __init__(self, config: Any, store: Any, gate_loader: Callable[[str], list[dict[str, Any]]], *, sender: Sender | None = None) -> None:
        self.config = config
        self.store = store
        self.gate_loader = gate_loader
        self.sender = sender or _default_sender
        self.state_path = config.data_root / "runtime" / "notification-state.json"
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._mutex = threading.RLock()
        self._last_status = {
            "enabled": bool(config.ntfy_url),
            "provider": "ntfy",
            "running": False,
            "last_scan_at": None,
            "last_delivery_at": None,
            "last_error": None,
        }

    def _url(self) -> str | None:
        return _validate_ntfy_url(self.config.ntfy_url) if self.config.ntfy_url else None

    def status(self) -> dict[str, Any]:
        with self._mutex:
            result = dict(self._last_status)
        result["configured"] = self.config.ntfy_url is not None
        result["public_link_ready"] = bool(self.config.public_url)
        if not result["configured"]:
            result["delivery_state"] = "disabled"
        elif result.get("last_error"):
            result["delivery_state"] = "error"
        elif result.get("last_delivery_at"):
            result["delivery_state"] = "healthy"
        elif result.get("running"):
            result["delivery_state"] = "awaiting-first-delivery"
        else:
            result["delivery_state"] = "stopped"
        return result

    def start(self) -> None:
        if not self.config.ntfy_url:
            return
        self._url()
        with self._mutex:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="agentos-mobile-notifier")
            self._thread.start()
            self._last_status["running"] = True

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(1.0, float(self.config.notification_interval_s) + 1.0))
        with self._mutex:
            self._thread = None
            self._last_status["running"] = False

    def _loop(self) -> None:
        self.scan_once()
        while not self._stop.wait(float(self.config.notification_interval_s)):
            self.scan_once()

    def _seen(self) -> set[str]:
        try:
            value = read_json(self.state_path) if self.state_path.exists() else {}
        except (OSError, ValueError):
            value = {}
        rows = value.get("seen") if isinstance(value, dict) else []
        if not isinstance(rows, list):
            rows = []
        return {str(row) for row in rows[-2000:] if isinstance(row, str)}

    def _persist_seen(self, seen: set[str]) -> None:
        with locked(self.state_path.parent / ".notification-state.lock"):
            atomic_write_json(self.state_path, {"schema_version": "agentos.notification-state.v1", "updated_at": utc_now(), "seen": sorted(seen)[-2000:]})

    def _candidates(self) -> list[dict[str, Any]]:
        events = []
        for goal in self.store.list():
            goal_id = str(goal.get("goal_id", ""))
            title = redact_string(str(goal.get("redacted_title") or goal_id))[:180]
            effective = (goal.get("runtime") or {}).get("effective_state") or goal.get("state")
            if effective == "PAUSED_AT_GATE":
                for gate in self.gate_loader(goal_id):
                    if gate.get("answered"):
                        continue
                    gate_id = str(gate.get("gate_id", ""))
                    events.append(
                        {
                            "key": f"gate:{goal_id}:{gate_id}",
                            "kind": "gate",
                            "title": "AgentOS 等你拍板",
                            "body": f"{title}\n{redact_string(str(gate.get('question') or '人工 gate'))[:500]}",
                            "priority": "high",
                        }
                    )
            elif effective in {"CRASHED", "FAILED"} and (_age_seconds(goal.get("updated_at")) or 0) <= 3600:
                events.append({"key": f"failed:{goal_id}:{goal.get('updated_at')}", "kind": "failed", "title": "AgentOS 任务异常", "body": title, "priority": "urgent"})
            elif effective == "COMPLETED" and (_age_seconds(goal.get("updated_at")) or 0) <= 3600:
                events.append({"key": f"completed:{goal_id}", "kind": "completed", "title": "AgentOS 任务完成", "body": title, "priority": "default"})
        return events

    def scan_once(self) -> list[dict[str, Any]]:
        url = self._url()
        if url is None:
            return []
        seen = self._seen()
        initial_seen = set(seen)
        results = []
        for event in self._candidates():
            if event["key"] in seen:
                continue
            headers = {
                "Content-Type": "text/plain; charset=utf-8",
                "Title": Header(event["title"], "utf-8").encode(),
                "Priority": event["priority"],
                "Tags": "rotating_light" if event["kind"] != "completed" else "white_check_mark",
            }
            if self.config.public_url:
                headers["Actions"] = f"view, Open Cockpit, {normalize_origin(self.config.public_url)}"
            try:
                self.sender(url, event["body"].encode("utf-8"), headers, 4.0)
            except (OSError, ValueError) as exc:
                with self._mutex:
                    self._last_status.update({"last_scan_at": utc_now(), "last_error": exc.__class__.__name__})
                results.append({"kind": event["kind"], "result": "retry", "error_class": exc.__class__.__name__})
                continue
            seen.add(event["key"])
            delivered_at = utc_now()
            with self._mutex:
                self._last_status.update({"last_scan_at": delivered_at, "last_delivery_at": delivered_at, "last_error": None})
            results.append({"kind": event["kind"], "result": "delivered"})
        if seen != initial_seen:
            self._persist_seen(seen)
        with self._mutex:
            self._last_status["last_scan_at"] = utc_now()
        return results
