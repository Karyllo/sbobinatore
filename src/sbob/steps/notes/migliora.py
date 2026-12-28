"""`sbob migliora`: rifà solo i blocchi di appunti scritti da una riserva, con il modello principale.

Chi ha scritto ogni blocco lo dice il log (`core.verify.blocks_from_log`). Ogni blocco nasce da un pezzo di trascrizione e
senza vedere gli altri, quindi se ne può cambiare uno solo. Regole:
  - se i blocchi degli appunti non corrispondono ai pezzi della trascrizione, la lezione non si tocca
  - niente riserva: se il principale non risponde resta il blocco di prima
  - la versione precedente degli appunti si salva in .sbob/prima/
"""

from __future__ import annotations

import math
import re
import shutil
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from sbob.core import frontmatter, naming
from sbob.core.batch import atomic_write_text, list_inputs
from sbob.core.report import NeedsHuman, QuotaExhausted, StepReport
from sbob.core.text import strip_timestamps
from sbob.core.verify import blocks_from_log
from sbob.llm.cost import CostTracker
from sbob.llm.registry import Registry
from sbob.steps.base import StepContext
from sbob.steps.notes.chunker import DEFAULT_CHUNK_WORDS, chunk_text
from sbob.steps.notes.pipeline import SEPARATOR, format_models, notes_chunk, refine_chunk, split_topics

# quanto un blocco deve somigliare al suo pezzo di trascrizione rispetto al pezzo più simile di tutti (1 = è il più simile).
# Provato su 486 blocchi veri: 485 sono proprio il più simile, l'altro arriva a 0,92.
MIN_MATCH = 0.8


@dataclass
class Lesson:
    stem: str
    path: Path
    chunks: list[str]
    sections: list[str]
    authors: dict[int, str]                 # blocco (da 1) → modello
    weak: list[int]                         # blocchi da rifare (da 1)
    new: dict[int, str] = field(default_factory=dict)
    errors: dict[int, str] = field(default_factory=dict)


def _words(text: str) -> set[str]:
    return set(re.findall(r"[^\W\d_]{4,}", text.lower()))


def match(section: str, i: int, chunks: list[str]) -> float:
    """Quanto `section` corrisponde al pezzo `i` (da 0), in rapporto al pezzo che le somiglia di più. Le parole rare contano di più."""
    words = [_words(c) for c in chunks]
    df = Counter(w for ws in words for w in ws)
    sec = _words(section)
    scores = [sum(math.log((len(chunks) + 1) / df[w]) for w in sec & ws) for ws in words]
    return scores[i] / best if (best := max(scores)) > 0 else 0.0


def _load(notes_path: Path, transcript: Path, authors: dict[int, str], weak: list[int], chunk_words: int) -> Lesson | str:
    """La lezione pronta da rifare, oppure il motivo per cui non si può."""
    text = notes_path.read_text(encoding="utf-8")
    if frontmatter.is_broken(text):
        return "l'intestazione degli appunti non si legge"
    if not transcript.exists():
        return "manca la trascrizione"
    chunks = chunk_text(strip_timestamps(frontmatter.read(transcript)[1]), chunk_words)
    sections = frontmatter.split(text)[1].rstrip().split(SEPARATOR)
    if not len(chunks) == len(sections) == len(authors):
        return (f"i blocchi non corrispondono: {len(chunks)} dalla trascrizione, {len(sections)} negli appunti, "
                f"{len(authors)} nel log")
    if off := [i for i in weak if match(sections[i - 1], i - 1, chunks) < MIN_MATCH]:
        return f"i blocchi {off} non corrispondono al loro pezzo di trascrizione"
    return Lesson(notes_path.name.removesuffix(f"{naming.NOTES_SUFFIX}.md"), notes_path, chunks, sections, authors, weak)


def _save(ctx: StepContext, les: Lesson, tracker: CostTracker) -> None:
    """Scrive i blocchi riusciti (gli altri restano com'erano), dopo aver messo da parte la versione di prima."""
    keep = ctx.layout.state / "prima"
    keep.mkdir(parents=True, exist_ok=True)
    shutil.copy2(les.path, keep / f"{les.path.stem}_{time.strftime('%Y%m%d-%H%M%S')}.md")
    meta, _ = frontmatter.read(les.path)
    meta["modello"] = format_models(Counter(les.authors.values()))
    body = SEPARATOR.join(les.new.get(i, s) for i, s in enumerate(les.sections, 1))
    atomic_write_text(les.path, frontmatter.join(meta, body + "\n"))
    tracker.lesson("notes", les.stem, len(les.sections), done=True, autori=les.authors)


def run(ctx: StepContext) -> StepReport:
    rep = ctx.report("migliora")
    lay = ctx.layout
    primary = str(ctx.settings.modelli.get("notes", {}).get("model", ""))
    chunk_words = int(ctx.settings.raw.get("appunti", {}).get("parole_per_blocco", DEFAULT_CHUNK_WORDS))
    log = blocks_from_log(lay)

    todo: list[Lesson] = []
    unknown = 0
    for p in list_inputs(lay.appunti, [".md"]):
        if not p.stem.endswith(naming.NOTES_SUFFIX):
            continue
        stem = p.stem.removesuffix(naming.NOTES_SUFFIX)
        if ctx.only and stem not in ctx.only:
            continue
        authors = log.get(stem)
        if not authors:
            unknown += 1
            continue
        weak = sorted(i for i, m in authors.items() if m != primary)
        if not weak:
            rep.skipped.append(stem)
            continue
        if len(weak) == len(authors) and not ctx.only:          # tutta di un altro modello: può essere una scelta (--notes)
            rep.notes.append(f"{stem}: scritta tutta da {format_models(Counter(authors.values()))}. Se non è una tua scelta, "
                             f"rifalla con --solo {stem}")
            continue
        if (lay.state / "cache" / stem).exists():
            rep.fail(stem, f"c'è un rifacimento a metà: finiscilo con sbob appunti {ctx.course.slug} --solo {stem} --force")
            continue
        les = _load(p, lay.trascrizioni / f"{stem}.md", authors, weak, chunk_words)
        if isinstance(les, str):
            rep.fail(stem, f"{les}: non la tocco. Per rifarla intera: sbob appunti {ctx.course.slug} --solo {stem} --force")
            continue
        todo.append(les)
    if unknown:
        rep.notes.append(f"{unknown} lezioni: il log non dice chi ha scritto i blocchi, non le considero")

    if todo:
        weak_n = sum(len(les.weak) for les in todo)
        rep.notes.append(f"{weak_n} blocchi da rifare con {primary} su {sum(len(les.sections) for les in todo)}: "
                         f"{weak_n} chiamate refiner + {weak_n} chiamate notes")
        for les in todo:
            who = format_models(Counter(les.authors[i] for i in les.weak))
            rep.notes.append(f"{les.stem}: {'blocco' if len(les.weak) == 1 else 'blocchi'} {', '.join(map(str, les.weak))} di {len(les.sections)} ({who})")
    if ctx.dry_run:
        rep.done = [les.stem for les in todo]
        return rep
    if not todo:
        return rep

    tracker = CostTracker(log_path=lay.costs, log=ctx.log)
    reg = Registry(ctx.settings, tracker)
    refiner = reg.role("refiner")
    notes = reg.role("notes", {"riserva": None})            # un'altra riserva al posto della riserva non migliora niente
    lingua, scrittura = ctx.course.lingua, ctx.course.lingua_appunti

    def redo(les: Lesson, i: int) -> tuple[str, str | None]:
        if not notes.available:                             # finita a metà giro: inutile spendere anche il refiner
            raise QuotaExhausted(f"Quota di {notes.label} esaurita su tutte le chiavi",
                                 action="aspetta che torni (`sbob quota` dice quando) e rilancia sbob migliora")
        chunk = refine_chunk(refiner, i - 1, les.chunks, lingua, les.stem)
        return notes_chunk(notes, i - 1, chunk, len(les.chunks), scrittura, les.stem, da=lingua)

    left = {les.stem: len(les.weak) for les in todo}
    stopped: NeedsHuman | None = None

    def close(les: Lesson) -> None:
        if les.new:
            _save(ctx, les, tracker)
            rep.outputs.append(str(les.path))
        if len(les.new) == len(les.weak):
            rep.done.append(les.stem)
        elif les.errors:
            rep.fail(les.stem, f"rifatti {len(les.new)} blocchi su {len(les.weak)}, gli altri restano com'erano "
                               f"({next(iter(les.errors.values()))})")
        ctx.log(f"{les.stem}: rifatti {len(les.new)} blocchi su {len(les.weak)}")

    for les in todo:                                        # segna l'inizio: le righe di un giro interrotto non contano
        tracker.lesson("notes", les.stem, len(les.sections))
    pool = ThreadPoolExecutor(max_workers=max(1, notes.workers))
    futures = {pool.submit(redo, les, i): (les, i) for les in todo for i in les.weak}
    try:
        for f in as_completed(futures):
            les, i = futures[f]
            try:
                text, error = f.result()
            except NeedsHuman as e:
                stopped, error = stopped or e, str(e)
            except Exception as e:  # noqa: BLE001 — un blocco con un problema non ferma gli altri
                error = f"{type(e).__name__}: {e}"
            if error:
                les.errors[i] = error
            else:
                les.new[i] = split_topics(text, scrittura)[0].strip()
                les.authors[i] = notes.model
            left[les.stem] -= 1
            if not left[les.stem]:
                close(les)
    except BaseException:                                   # Ctrl+C: i blocchi già arrivati si salvano
        pool.shutdown(wait=False, cancel_futures=True)
        for les in todo:
            if left[les.stem] and les.new:
                close(les)
        raise
    finally:
        rep.close_costs(tracker)
    pool.shutdown()
    if rep.outputs:
        rep.notes.append(f"la versione di prima è in {lay.state / 'prima'}; ora aggiorna la mappa: sbob mappa {ctx.course.slug}")
    if stopped:
        rep.failed = []                                     # il motivo è uno solo e lo dice `needs_human`
        rep.notes.append(f"rifatti {sum(len(les.new) for les in todo)} blocchi su {sum(len(les.weak) for les in todo)}: "
                         "gli altri restano com'erano, al prossimo giro si riparte da quelli")
        raise stopped
    return rep
