"""Temi d'esame nella mappa: com'è fatto l'esame e dove si studia ogni esercizio.

Fonte: i temi convertiti in materiale_md/ (frontmatter `tipo: tde`). Per ogni appello il passo mappa chiede al modello una
scheda (struttura, esercizi con tipo e argomenti) e la salva in <corso>/mappa/esami.json; qui, SENZA LLM, si producono:
  mappa/esami/STRUTTURA.md       struttura tipica, argomenti degli esercizi e teoria chiesta, dal più frequente
  mappa/esami/<data>.md          un file per appello: ogni esercizio con gli argomenti e dove si studiano
e le righe che index.py aggiunge a INDICE.md e alle pagine dei concetti ("Agli esami").
Gli argomenti degli esercizi riusano i nomi dei concetti delle lezioni: il collegamento è per argomento.
Lo stesso testo, senza link locali, va nel taccuino NotebookLM come sorgente "Esami".
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from sbob.config import Course
from sbob.core import frontmatter
from sbob.core.batch import atomic_write_text, list_tree
from sbob.core.layout import Layout

TIPI = {"teoria": "teoria", "vero_falso": "vero/falso", "esercizio": "esercizio"}
_SOL = re.compile(r"[\s_\-]*(sol(uzion[ei])?|correzione|con[\s_\-]*risposte|svolt[oi])\b", re.IGNORECASE)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)

Linker = Callable[[str, Path], str]          # (testo, destinazione) → link; senza link per il taccuino


# ------------------------------------------------------------------ dati

def load(course: Course) -> dict[str, dict[str, Any]]:
    p = Layout.of(course).mappa / "esami.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save(course: Course, data: dict[str, dict[str, Any]]) -> None:
    atomic_write_text(Layout.of(course).mappa / "esami.json", json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))


def appello_key(name: str) -> str:
    """'AM2 27-01-26 SOL' e 'AM2 27-01-26' sono lo stesso appello."""
    return _SOL.sub("", name).strip(" _-").casefold()


def has_solutions(name: str) -> bool:
    return bool(_SOL.search(name))


def _name(p: Path | str) -> str:
    """'Temi/AM2 27-01-26 SOL.pdf.md' → 'AM2 27-01-26 SOL'."""
    stem = Path(p).stem
    return Path(stem).stem if Path(stem).suffix.lower() in (".pdf", ".docx", ".pptx", ".doc") else stem


def tde_files(course: Course) -> list[Path]:
    """Un file per appello tra i temi convertiti: se c'è anche la versione con le soluzioni si usa quella
    (contiene il testo e in più gli svolgimenti)."""
    lay = Layout.of(course)
    best: dict[str, Path] = {}
    for p in list_tree(lay.materiale_md, [".md"]):
        if frontmatter.read(p)[0].get("tipo") != "tde":
            continue
        name = _name(p)
        key = str(p.parent.relative_to(lay.materiale_md) / appello_key(name))
        if key not in best or (has_solutions(name) and not has_solutions(_name(best[key]))):
            best[key] = p
    return sorted(best.values())


def parse_exam(text: str) -> dict[str, Any] | None:
    """JSON della scheda di un tema, tollerando ```json e testo attorno. None se non valido o senza esercizi."""
    raw = _FENCE.sub("", text.strip())
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        data = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("esercizi"), list):
        return None
    from sbob.core.index import is_generic_concept

    esercizi = []
    for i, e in enumerate(data["esercizi"], 1):
        if not isinstance(e, dict):
            continue
        argomenti = [str(a).strip() for a in e.get("argomenti") or [] if str(a).strip() and not is_generic_concept(str(a))]
        esercizi.append({"numero": str(e.get("numero") or i).strip(), "parte": str(e.get("parte") or "").strip(),
                         "tipo": e.get("tipo") if e.get("tipo") in TIPI else "esercizio",
                         "richiesta": str(e.get("richiesta") or "").strip(), "argomenti": argomenti[:4],
                         "punti": e.get("punti") if isinstance(e.get("punti"), (int, float)) else None})
    if not esercizi:
        return None
    s: dict[str, Any] = data["struttura"] if isinstance(data.get("struttura"), dict) else {}
    parti = [{"nome": str(p.get("nome") or "").strip(), "descrizione": str(p.get("descrizione") or "").strip(),
              "punti": p.get("punti") if isinstance(p.get("punti"), (int, float)) else None}
             for p in s.get("parti") or [] if isinstance(p, dict)]
    giorno = str(data.get("data") or "").strip()
    try:
        giorno = date.fromisoformat(giorno).isoformat()
    except ValueError:
        giorno = ""
    return {"data": giorno, "struttura": {"tempo": str(s.get("tempo") or "").strip(),
                                          "soglie": str(s.get("soglie") or "").strip(), "parti": parti},
            "esercizi": esercizi}


# ------------------------------------------------------------------ viste

def anno_accademico(giorno: str) -> str:
    """'2026-01-27' → '2025-26'. La sessione di settembre chiude l'anno in corso ('2025-09-10' → '2024-25'):
    il nuovo anno accademico, per gli appelli, parte a ottobre."""
    d = date.fromisoformat(giorno)
    y = d.year if d.month >= 10 else d.year - 1
    return f"{y}-{(y + 1) % 100:02d}"


def it_date(giorno: str) -> str:
    return date.fromisoformat(giorno).strftime("%d/%m/%Y") if giorno else "senza data"


def exams(course: Course) -> list[dict[str, Any]]:
    """Le schede dei temi ancora presenti, in ordine di data, con il nome della pagina e i path."""
    lay = Layout.of(course)
    data = load(course)
    out = []
    for p in tde_files(course):
        rel = str(p.relative_to(lay.materiale_md))
        if rel not in data:
            continue
        e = dict(data[rel])
        orig = lay.materiale / Path(rel).with_suffix("")
        e |= {"rel": rel, "file": str(p), "originale": str(orig) if orig.exists() else None,
              "pagina": (e["data"] or appello_key(_name(rel)).replace(" ", "_")) + ".md"}
        out.append(e)
    out.sort(key=lambda e: (e["data"] or "9999", e["rel"]))
    seen: dict[str, int] = {}
    for e in out:                                    # due temi nello stesso giorno (es. due turni): pagine distinte
        seen[e["pagina"]] = seen.get(e["pagina"], 0) + 1
        if seen[e["pagina"]] > 1:
            e["pagina"] = e["pagina"].removesuffix(".md") + f"_{seen[e['pagina']]}.md"
    return out


def label(e: dict, ex: dict | None = None) -> str:
    base = f"Appello {it_date(e['data'])}" if e["data"] else _name(e["rel"])
    return base + (f" · Es. {ex['numero']}" if ex else "")


def by_topic(exs: list[dict], theory: bool) -> dict[str, list[tuple[dict, dict]]]:
    """{argomento: [(tema, esercizio)]} per gli esercizi di calcolo (theory=False) o di teoria/vero-falso (True)."""
    out: dict[str, list[tuple[dict, dict]]] = {}
    for e in exs:
        for ex in e["esercizi"]:
            if (ex["tipo"] != "esercizio") == theory:
                for a in ex["argomenti"]:
                    out.setdefault(a, []).append((e, ex))
    return out


def appelli(n: int) -> str:
    return f"{n} {'appello' if n == 1 else 'appelli'}"


def appelli_count(hits: list[tuple[dict, dict]]) -> int:
    return len({e["rel"] for e, _ in hits})


def _where(name: str, concepts: dict[str, dict[str, list[dict]]], lk: Linker, start: Path) -> str:
    """Dove si studia un argomento: lezioni dove è introdotto/ripreso, e le esercitazioni a parte."""
    c = concepts.get(name)
    if not c:
        return ""
    lessons = c["introdotto"] + [l for l in c["ripreso"] if l not in c["introdotto"]]

    def short(l: dict) -> str:
        t = l["titolo"].split(" — ")[0]
        target = l.get("appunti") or l.get("trascrizione")
        return lk(t, Path(target)) if target else t

    teoria = [short(l) for l in lessons if l.get("tipo") != "ese"][:4]
    ese = [short(l) for l in lessons if l.get("tipo") == "ese"][:4]
    parts = ([f"lezioni: {', '.join(teoria)}"] if teoria else []) + ([f"esercitazioni: {', '.join(ese)}"] if ese else [])
    return "; ".join(parts)


def _topic_section(title: str, topics: dict[str, list[tuple[dict, dict]]], n: int, concepts: dict, lk: Linker,
                   start: Path, concept_target: Callable[[str], Path] | None) -> list[str]:
    if not topics:
        return []
    lines = [f"## {title}", ""]
    for name in sorted(topics, key=lambda k: (-appelli_count(topics[k]), k.casefold())):
        hits = topics[name]
        last = max((e["data"] for e, _ in hits if e["data"]), default="")
        head = lk(name, concept_target(name)) if concept_target else name
        lines.append(f"- **{head}** — {appelli(appelli_count(hits))} su {n}" + (f", l'ultima volta il {it_date(last)}" if last else ""))
        es = ", ".join(lk(label(e, ex), start / "esami" / e["pagina"]) if concept_target else label(e, ex) for e, ex in hits)
        lines.append(f"  - esercizi: {es}")
        if w := _where(name, concepts, lk, start):
            lines.append(f"  - dove si studia: {w}")
    return lines + [""]


def render_summary(course: Course, exs: list[dict], concepts: dict, lk: Linker, start: Path,
                   concept_target: Callable[[str], Path] | None) -> str:
    """Com'è fatto l'esame. `lk`/`concept_target` danno i link (None = testo semplice, per il taccuino)."""
    n = len(exs)
    dated = [e for e in exs if e["data"]]
    lines = [f"# Com'è fatto l'esame — {course.nome} ({course.anno_accademico})", ""]
    if concept_target:
        lines += [("> Generato da `sbob mappa` dai temi d'esame in materiale (non modificare a mano). "
                   "Gli argomenti sono i concetti della mappa: da ognuno si arriva a lezioni ed esercitazioni."), ""]
    lines += [f"{n} temi d'esame" + (f", dal {it_date(dated[0]['data'])} al {it_date(dated[-1]['data'])}" if dated else "")
              + ". Per ogni argomento: in quanti appelli compare, in quali esercizi e dove si studia.", ""]
    latest = (dated or exs)[-1]
    s = latest["struttura"]
    lines += ["## Struttura", "", f"Dall'appello più recente ({label(latest)}):", ""]
    if s["tempo"]:
        lines.append(f"- **Tempo:** {s['tempo']}")
    if s["soglie"]:
        lines.append(f"- **Per superarlo:** {s['soglie']}")
    for p in s["parti"]:
        lines.append(f"- **{p['nome'] or 'Parte'}**" + (f" ({p['punti']:g} punti)" if p["punti"] is not None else "")
                     + (f": {p['descrizione']}" if p["descrizione"] else ""))
    lines += ["", "Appello per appello (esercizi di calcolo · domande di teoria o vero/falso):", ""]
    for e in exs:
        calc = sum(1 for x in e["esercizi"] if x["tipo"] == "esercizio")
        theo = len(e["esercizi"]) - calc
        name = lk(label(e), start / "esami" / e["pagina"]) if concept_target else label(e)
        lines.append(f"- {name}" + (f" ({anno_accademico(e['data'])})" if e["data"] else "") + f": {calc} · {theo}")
    lines.append("")
    lines += _topic_section("Argomenti degli esercizi (dal più frequente)", by_topic(exs, theory=False), n, concepts,
                            lk, start, concept_target)
    lines += _topic_section("Teoria chiesta (enunciati, dimostrazioni, vero/falso)", by_topic(exs, theory=True), n,
                            concepts, lk, start, concept_target)
    if not concept_target:                           # nel taccuino: anche il dettaglio degli esercizi, senza file da aprire
        for e in exs:
            lines += [f"## {label(e)}", ""] + [_exercise_line(ex) for ex in e["esercizi"]] + [""]
    return "\n".join(lines).rstrip() + "\n"


def _exercise_line(ex: dict) -> str:
    pts = f", {ex['punti']:g} punti" if ex["punti"] is not None else ""
    return (f"- Es. {ex['numero']} ({TIPI[ex['tipo']]}{pts}): {ex['richiesta']}"
            + (f" — argomenti: {', '.join(ex['argomenti'])}" if ex["argomenti"] else ""))


def render_exam(course: Course, e: dict, concepts: dict, edir: Path, concept_target: Callable[[str], Path],
                lk: Linker) -> str:
    lines = [f"# {label(e)} — {course.nome}", "",
             "Fonte: " + lk("tema convertito", Path(e["file"])) + (" · " + lk("PDF", Path(e["originale"])) if e["originale"] else "")
             + " · " + lk("com'è fatto l'esame", edir / "STRUTTURA.md"), ""]
    s = e["struttura"]
    if s["tempo"] or s["soglie"]:
        lines += [x for x in (f"- **Tempo:** {s['tempo']}" if s["tempo"] else "",
                              f"- **Per superarlo:** {s['soglie']}" if s["soglie"] else "") if x] + [""]
    for ex in e["esercizi"]:
        pts = f", {ex['punti']:g} punti" if ex["punti"] is not None else ""
        lines += [f"## Es. {ex['numero']}" + (f" — {ex['parte']}" if ex["parte"] else "") + f" ({TIPI[ex['tipo']]}{pts})", "",
                  ex["richiesta"] or "(richiesta non letta)", ""]
        if ex["argomenti"]:
            lines.append("**Argomenti:** " + ", ".join(lk(a, concept_target(a)) for a in ex["argomenti"]))
            for a in ex["argomenti"]:
                if w := _where(a, concepts, lk, edir):
                    lines.append(f"- {a} → {w}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_pages(course: Course, exs: list[dict], concepts: dict, link: Callable[[str, Path, Path], str],
                concept_file: Callable[[str], str]) -> None:
    """STRUTTURA.md e una pagina per appello in mappa/esami/ (rigenerata da zero)."""
    import shutil

    lay = Layout.of(course)
    edir = lay.mappa / "esami"
    if edir.exists():
        shutil.rmtree(edir)
    if not exs:
        return
    cdir = lay.mappa / "concetti"

    def lk_from(start: Path) -> Linker:
        return lambda text, target: link(text, target, start)

    atomic_write_text(edir / "STRUTTURA.md",
                      render_summary(course, exs, concepts, lk_from(edir), lay.mappa,
                                     lambda n: cdir / concept_file(n)))
    for e in exs:
        atomic_write_text(edir / e["pagina"], render_exam(course, e, concepts, edir, lambda n: cdir / concept_file(n),
                                                          lk_from(edir)))


def notebook_text(course: Course, concepts: dict) -> str | None:
    """La sorgente "Esami" del taccuino: la stessa sintesi, senza link a file locali."""
    exs = exams(course)
    if not exs:
        return None
    return render_summary(course, exs, concepts, lambda text, target: text, Layout.of(course).mappa, None)
