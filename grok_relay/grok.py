"""Minimal client for the Grok Responses API (stdlib only).

Every call goes through a persistent spend ledger, so a runaway loop stops at a
dollar cap you set instead of at the end of your prepaid credit.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Tuple

API_BASE = "https://api.x.ai/v1"
DEFAULT_MODEL = "grok-4.7"
LONG_PROMPT_TOKENS = 200_000

# USD per million tokens: (input, cached input, output), from the public price
# list for prompts under 200k tokens. Longer prompts bill every token at double.
PRICES = {
    "grok-4.7": (2.00, 0.50, 6.00),
    "grok-4.6": (2.00, 0.50, 6.00),
    "grok-4.5": (2.00, 0.30, 6.00),
    "grok-4.3": (1.25, 0.20, 2.50),
}
RETRY_STATUS = {429, 500, 502, 503, 504}


class GrokError(RuntimeError):
    pass


class BudgetExceeded(GrokError):
    pass


def estimate_cost(model: str, usage: dict) -> float:
    """Dollar cost of one response from its usage block.

    Uses the API's own charge when present; otherwise prices the tokens, with
    unknown models at the most expensive listed rate so the budget errs safe.
    """
    if usage.get("cost_in_usd_ticks") is not None:
        return int(usage["cost_in_usd_ticks"]) / 1e10
    price_in, price_cached, price_out = PRICES.get(model, max(PRICES.values(), key=lambda p: p[2]))
    prompt = int(usage.get("input_tokens") or 0)
    cached = int((usage.get("input_tokens_details") or {}).get("cached_tokens") or 0)
    output = int(usage.get("output_tokens") or 0)
    reasoning = int((usage.get("output_tokens_details") or {}).get("reasoning_tokens") or 0)
    total = int(usage.get("total_tokens") or 0)
    scale = 2.0 if prompt >= LONG_PROMPT_TOKENS else 1.0
    fresh = max(prompt - cached, 0)
    # Reasoning tokens bill as output. total - input counts them whether the
    # API reports them inside output_tokens or alongside it.
    billed_out = max(total - prompt, output) if total else output + reasoning
    return scale * (fresh * price_in + cached * price_cached + billed_out * price_out) / 1_000_000


def amount(value: Any) -> Optional[float]:
    """A JSON number as a finite float, or None (bools, text, NaN, infinities, huge integers)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def read_ledger(path: Path) -> Tuple[float, int]:
    """(spent_usd, calls) from a ledger file; a total that can't be trusted is an error, not zero."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise BudgetExceeded(f"{path.name} is unreadable ({exc}); fix it before making more calls") from None
    if not isinstance(data, dict):
        raise BudgetExceeded(f"{path.name} must hold a JSON object with spent_usd")
    spent, calls = data.get("spent_usd", 0.0), data.get("calls", 0)
    if amount(spent) is None or spent < 0:
        raise BudgetExceeded(f"{path.name}: spent_usd must be a finite number >= 0 (got {spent!r})")
    if isinstance(calls, bool) or not isinstance(calls, int) or calls < 0:
        raise BudgetExceeded(f"{path.name}: calls must be a whole number >= 0 (got {calls!r})")
    return float(spent), calls


class Ledger:
    """Running spend total stored on disk so the cap holds across runs."""

    def __init__(self, path: Optional[Path], limit_usd: float):
        self.path = path
        self.limit_usd = limit_usd
        self.spent_usd = 0.0
        self.calls = 0
        if path and path.exists():
            self.spent_usd, self.calls = read_ledger(path)

    def check(self) -> None:
        if self.path and self.path.exists():
            self.spent_usd, self.calls = read_ledger(self.path)
        # NaN compares false against everything, so an unchecked NaN cap would never be reached.
        if amount(self.limit_usd) is None:
            raise BudgetExceeded(f"max_usd must be a finite number (got {self.limit_usd!r})")
        if self.spent_usd >= self.limit_usd:
            raise BudgetExceeded(
                f"spend cap reached: ${self.spent_usd:.4f} of ${self.limit_usd:.2f}; "
                "raise max_usd in grok-relay.json to continue"
            )

    def add(self, cost: float) -> None:
        if not self.path:
            self.spent_usd += cost
            self.calls += 1
            return
        # Read-modify-write under a lock so concurrent workers never lose spend.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            spent, calls = read_ledger(self.path) if self.path.exists() else (0.0, 0)
            self.spent_usd = spent + cost
            self.calls = calls + 1
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"spent_usd": round(self.spent_usd, 6), "calls": self.calls}))
            os.replace(tmp, self.path)


@dataclass
class Reply:
    text: str
    data: Any
    usage: dict
    cost_usd: float
    response_id: str


def output_text(response: dict) -> str:
    parts = []
    for item in response.get("output") or []:
        if item.get("type") != "message":
            continue
        for block in item.get("content") or []:
            if block.get("type") == "output_text":
                parts.append(block.get("text", ""))
    return "".join(parts)


class Grok:
    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        ledger: Optional[Ledger] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        max_output_tokens: int = 8000,
        timeout: float = 180,
        retries: int = 3,
    ):
        self.model = model
        self.ledger = ledger or Ledger(None, 1.0)
        self._api_key = api_key if api_key is not None else os.environ.get("XAI_API_KEY", "")
        self.base_url = (base_url or os.environ.get("XAI_BASE_URL") or API_BASE).rstrip("/")
        self.max_output_tokens = max_output_tokens
        self.timeout = timeout
        self.retries = retries

    def ask(self, instructions: str, prompt: str, schema: Optional[dict] = None, name: str = "result") -> Reply:
        """One stateless call. With a schema, the reply is parsed JSON in `data`."""
        if not self._api_key:
            raise GrokError("XAI_API_KEY is not set")
        self.ledger.check()
        body: dict = {
            "model": self.model,
            "input": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": prompt},
            ],
            "max_output_tokens": self.max_output_tokens,
            "store": False,
        }
        if schema is not None:
            body["text"] = {"format": {"type": "json_schema", "name": name, "schema": schema}}
        response = self._post("/responses", body)
        usage = response.get("usage") or {}
        cost = estimate_cost(self.model, usage)
        self.ledger.add(cost)
        if response.get("status") not in (None, "completed"):
            reason = (response.get("incomplete_details") or {}).get("reason", response.get("status"))
            raise GrokError(f"response not completed: {reason}")
        text = output_text(response)
        data = None
        if schema is not None:
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise GrokError(f"structured reply was not JSON: {exc}") from None
        return Reply(text, data, usage, cost, str(response.get("id", "")))

    def _post(self, path: str, body: dict) -> dict:
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self._api_key}"}
        delay = 2.0
        for attempt in range(self.retries + 1):
            request = urllib.request.Request(self.base_url + path, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                detail = _error_detail(exc)
                if exc.code in RETRY_STATUS and attempt < self.retries:
                    wait = _retry_after(exc, delay)
                    time.sleep(wait)
                    delay *= 2
                    continue
                if exc.code in (401, 403):
                    raise GrokError(f"HTTP {exc.code}: check XAI_API_KEY and account access ({detail})") from None
                raise GrokError(f"HTTP {exc.code}: {detail}") from None
            except (urllib.error.URLError, socket.timeout, ConnectionError) as exc:
                if attempt < self.retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise GrokError(f"network error: {getattr(exc, 'reason', exc)}") from None
        raise GrokError("unreachable")


def _error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        payload = json.loads(exc.read() or b"{}")
    except (json.JSONDecodeError, OSError):
        return exc.reason or "no detail"
    error = payload.get("error", payload)
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or "no detail")[:300]
    return str(error)[:300]


def _retry_after(exc: urllib.error.HTTPError, default: float) -> float:
    value = exc.headers.get("Retry-After") if exc.headers else None
    try:
        return max(0.0, min(float(value), 60.0)) if value is not None else default
    except ValueError:
        return default
