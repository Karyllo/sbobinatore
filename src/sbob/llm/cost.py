"""Registro costi: una riga JSON per chiamata in <corso>/.sbob/costs.jsonl, più riepilogo per il report."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

from sbob.llm import cooldown
from sbob.llm.base import LLMResult


@dataclass
class Prices:
    """USD per milione di token. Se mancano in config il costo resta 0 ma i token vengono contati."""
    input: float = 0.0
    output: float = 0.0
    cached_input: float | None = None

    def cost(self, r: LLMResult) -> float:
        u = r.usage
        cached_price = self.input if self.cached_input is None else self.cached_input
        fresh_in = max(u.input_tokens - u.cached_tokens, 0)
        return (fresh_in * self.input + u.cached_tokens * cached_price
                + (u.output_tokens + u.thinking_tokens) * self.output) / 1_000_000


@dataclass
class CostTracker:
    log_path: Path | None = None
    totals: dict[str, dict[str, float]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)      # cose da dire all'utente a fine passo (es. una chiave rifiutata)
    log: Callable[[str], None] | None = None               # dove dire subito attese e ritenti (nei passi: ctx.log)
    _lock: Lock = field(default_factory=Lock, repr=False)

    def say(self, text: str) -> None:
        if self.log:
            self.log(text)

    def record(self, role: str, result: LLMResult, prices: Prices, item: str | None = None,
               seconds: float | None = None) -> None:
        usd = prices.cost(result)
        u = result.usage
        with self._lock:
            t = self.totals.setdefault(f"{role}:{result.provider}/{result.model}",
                                       {"calls": 0, "input_tokens": 0, "output_tokens": 0, "usd": 0.0})
            t["calls"] += 1
            t["input_tokens"] += u.input_tokens
            t["output_tokens"] += u.output_tokens + u.thinking_tokens
            t["usd"] += usd
            if self.log_path:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps({
                        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "role": role, "item": item,
                        "provider": result.provider, "model": result.model,
                        "in": u.input_tokens, "out": u.output_tokens, "cached": u.cached_tokens,
                        "thinking": u.thinking_tokens, "usd": round(usd, 6),
                        "error": result.error_kind,
                        **({"s": round(seconds, 1)} if seconds is not None else {}),
                        **({"msg": (result.error or "")[:300], **cooldown.quota_info(result.error),
                            **({"retry_s": int(w)} if (w := cooldown.parse_raw_wait(result.error)) else {})}
                           if result.error_kind else {}),
                    }, ensure_ascii=False) + "\n")

    def warn(self, text: str) -> None:
        with self._lock:
            if text not in self.warnings:
                self.warnings.append(text)

    def lesson(self, role: str, item: str, n: int, done: bool = False, autori: dict[int, str] | None = None) -> None:
        """Segna nel log l'inizio e la fine di una lezione divisa in `n` blocchi. Serve a core.verify.models_from_log:
        un rifacimento interrotto non ha cambiato gli appunti, e uno con meno blocchi ne lascia di vecchi in più.
        `autori` (blocco → modello) quando se ne rifanno solo alcuni: vale al posto delle righe del giro."""
        if self.log_path:
            with self._lock:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "role": role, "item": item,
                                        "blocchi": n, "finita": done,
                                        **({"autori": {str(i): m for i, m in sorted(autori.items())}} if autori else {})}, ensure_ascii=False) + "\n")

    def summary(self) -> dict:
        return {"per_modello": self.totals,
                "usd_totale": round(sum(t["usd"] for t in self.totals.values()), 4)}
