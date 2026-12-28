"""Pipeline di una lezione: chunk → refiner (parallelo) → notes (parallelo) → assemblaggio.

Resilienza (come nell'originale):
  - refiner fallito → si usa il chunk originale
  - notes fallito   → banner ERRORE nel testo; l'output va in <stem>.parziale.md (non _appunti.md) così il run dopo lo rifà
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from sbob.core import prompts
from sbob.core.batch import atomic_write_text
from sbob.core.report import NeedsHuman
from sbob.core.text import normalize_math
from sbob.llm.base import Message
from sbob.llm.registry import Role
from sbob.steps.notes.chunker import chunk_text

CONTEXT_WORDS = 100
# Gli appunti NON devono riassumere: un blocco molto più corto del suo input è contenuto perso (visto in prova:
# Gemini ha risposto con 1 token, senza errore, e il blocco è sparito in silenzio).
MIN_NOTES_RATIO = 0.5
MIN_REFINED_RATIO = 0.7
SEPARATOR = "\n\n---\n\n"


class ChunkCache:
    """Risultati per blocco già pagati, in .sbob/cache/<stem>/: se il run si interrompe (quota, crash) si riprende.
    La chiave include modello e testo in ingresso, quindi cambiare modello o trascrizione invalida la cache.
    Accanto a ogni blocco un file `.modello` dice chi l'ha scritto davvero: può essere stata la riserva."""

    def __init__(self, folder: Path | None):
        self.folder = folder

    def _path(self, kind: str, i: int, model: str, text: str) -> Path | None:
        if not self.folder:
            return None
        h = hashlib.sha256(f"{model}\0{text}".encode()).hexdigest()[:12]
        return self.folder / f"{kind}_{i:03d}_{h}.md"

    def get(self, kind: str, i: int, model: str, text: str) -> str | None:
        p = self._path(kind, i, model, text)
        return p.read_text(encoding="utf-8") if p and p.exists() else None

    def put(self, kind: str, i: int, model: str, text: str, result: str, used: str | None = None) -> None:
        """`model` è il principale del ruolo (fa parte della chiave), `used` quello che ha risposto."""
        if p := self._path(kind, i, model, text):
            atomic_write_text(p.with_suffix(".modello"), used or model)
            atomic_write_text(p, result)

    def used(self, kind: str, i: int, model: str, text: str) -> str | None:
        """Chi ha scritto il blocco in cache; None se non si sa (cache di versioni precedenti)."""
        p = self._path(kind, i, model, text)
        side = p.with_suffix(".modello") if p else None
        return side.read_text(encoding="utf-8").strip() if side and side.exists() else None


NO_CACHE = ChunkCache(None)

FROM_CACHE = "da cache"


class ModelTally:
    """Quale modello ha risposto davvero a ogni blocco (principale o riserva), per un'intestazione veritiera."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self._lock = Lock()

    def add(self, model: str | None, fallback: str = "") -> None:
        with self._lock:
            self.counts[model or fallback or "?"] += 1


def format_models(counts: Counter[str] | dict[str, int], default: str = "") -> str:
    """Un solo modello → 'a'; più modelli → 'a ×3, b ×9'. Senza blocchi (tutto vuoto) → `default`."""
    items = sorted((m, n) for m, n in counts.items() if n)
    if not items:
        return default
    if len(items) == 1:
        return items[0][0]
    return ", ".join(f"{m} ×{n}" for m, n in items)


def wall_of_text(text: str) -> str | None:
    """Validatore: output lungo senza a capo = formattazione scadente → il registry ritenta."""
    return "muro di testo" if len(text) > 500 and text.count("\n") < 5 else None


def notes_validator(chunk: str) -> Callable[[str], str | None]:
    """Muro di testo oppure blocco troppo corto rispetto all'input → rifiuta e ritenta."""
    need = int(len(chunk.split()) * MIN_NOTES_RATIO)

    def check(text: str) -> str | None:
        got = len(text.split())
        if got < need:
            return f"blocco troppo corto ({got} parole, ne servono almeno {need}): contenuto perso"
        return wall_of_text(text)
    return check


def split_topics(text: str, lingua: str) -> tuple[str, list[str]]:
    """Toglie un'eventuale riga `ARGOMENTI: a; b; c` (se il modello la aggiunge di sua iniziativa) e la restituisce.
    Gli argomenti non vanno più negli appunti: la mappa (`sbob mappa`) produce concetti uniformi a parte."""
    key = re.escape(prompts.parola(lingua, "argomenti"))
    rx = re.compile(rf"^\s*\**{key}\**\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
    topics: list[str] = []
    for m in rx.finditer(text):
        topics = [t.strip(" .*") for t in m.group(1).split(";") if t.strip(" .*")]
    return rx.sub("", text).rstrip() + "\n", topics


def refine_chunk(role: Role, i: int, chunks: list[str], lingua: str, item: str, cache: ChunkCache = NO_CACHE,
                 tally: ModelTally | None = None) -> str:
    prev = prompts.parola(lingua, "inizio") if i == 0 else " ".join(chunks[i - 1].split()[-CONTEXT_WORDS:])
    nxt = prompts.parola(lingua, "fine") if i >= len(chunks) - 1 else " ".join(chunks[i + 1].split()[:CONTEXT_WORDS])
    prompt = prompts.render(lingua, "refiner", previous_context=prev, current_chunk=chunks[i], next_context=nxt)
    if (hit := cache.get("refined", i, role.model, prompt)) is not None:
        if tally:
            tally.add(cache.used("refined", i, role.model, prompt) or FROM_CACHE)
        return hit
    res = role.complete([Message.user(prompt)], item=f"{item}#{i + 1}")
    if not res.ok or not res.text or len(res.text.split()) < MIN_REFINED_RATIO * len(chunks[i].split()):
        return chunks[i]                          # fallback sicuro: il testo originale (non in cache: si ritenta)
    if tally:
        tally.add(res.model, role.model)
    cache.put("refined", i, role.model, prompt, res.text, res.model)
    return res.text


def notes_chunk(role: Role, i: int, chunk: str, total: int, lingua: str, item: str,
                cache: ChunkCache = NO_CACHE, tally: ModelTally | None = None, da: str | None = None) -> tuple[str, str | None]:
    """(testo, errore). In caso di errore il testo è il banner da inserire.
    `lingua` è quella degli appunti; se la lezione è in un'altra (`da`), si chiede anche di tradurre."""
    prompt = prompts.render(lingua, "notes", variante=role.provider_name, chunk_text=chunk, part_number=str(i + 1),
                            total_parts=str(total))
    prompt += "\n\n" + prompts.load(lingua, "notes_extra", role.provider_name).strip()
    if da and da != lingua:
        prompt += "\n\n" + prompts.load(lingua, "traduzione", role.provider_name).strip()
    hit = cache.get("notes", i, role.model, prompt)
    written_by = cache.used("notes", i, role.model, prompt)

    def from_cache() -> tuple[str, None]:
        if tally:
            tally.add(written_by or FROM_CACHE)
        return normalize_math(hit or ""), None

    # un blocco scritto dalla riserva si rifà se intanto il principale è tornato disponibile, altrimenti va bene così
    if hit is not None and (written_by == role.model or not role.available):
        return from_cache()
    try:
        res = role.complete([Message.user(prompt)], item=f"{item}#{i + 1}", validate=notes_validator(chunk))
    except NeedsHuman:
        if hit is not None:
            return from_cache()
        raise
    if not res.ok and hit is not None:
        return from_cache()
    if res.ok and res.text:
        if tally:
            tally.add(res.model, role.model)
        cache.put("notes", i, role.model, prompt, res.text, res.model)
        return normalize_math(res.text), None
    return f"⚠️ ERRORE (blocco {i + 1}/{total}): {res.error}", res.error or "errore"


def _parallel(fn: Callable, args: list[tuple], workers: int) -> list:
    if workers <= 1 or len(args) <= 1:
        return [fn(*a) for a in args]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fn, *a) for a in args]
        try:
            return [f.result() for f in futures]
        except NeedsHuman:
            for f in futures:
                f.cancel()
            raise


def generate_notes(raw: str, refiner: Role, notes: Role, lingua: str, item: str, chunk_words: int,
                   log: Callable[[str], None] = lambda m: None,
                   cache: ChunkCache = NO_CACHE, refiner_tally: ModelTally | None = None,
                   notes_tally: ModelTally | None = None,
                   lingua_appunti: str | None = None) -> tuple[str, list[str], list[str]]:
    """(testo finale, argomenti, errori). Se errori non è vuoto l'output è parziale.
    I `*_tally` raccolgono il modello che ha risposto a ogni blocco."""
    scrittura = lingua_appunti or lingua
    chunks = chunk_text(raw, chunk_words)
    log(f"{item}: {len(chunks)} blocchi, raffinamento con {refiner.label}")
    refined = _parallel(refine_chunk, [(refiner, i, chunks, lingua, item, cache, refiner_tally) for i in range(len(chunks))],
                        refiner.workers)
    log(f"{item}: generazione appunti con {notes.label}")
    outs = _parallel(notes_chunk, [(notes, i, c, len(refined), scrittura, item, cache, notes_tally, lingua) for i, c in enumerate(refined)],
                     notes.workers)
    sections, topics, errors = [], [], []
    for text, err in outs:
        if err:
            errors.append(err)
            sections.append(text)
        else:
            body, t = split_topics(text, scrittura)
            sections.append(body.rstrip())
            topics += t
    return SEPARATOR.join(sections) + "\n", list(dict.fromkeys(topics)), errors
