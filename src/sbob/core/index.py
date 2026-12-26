"""Livello di navigazione per l'agente, generato SENZA LLM a partire da <corso>/mappa/schede.json e dai file.

Per ogni corso:   <corso>/mappa/INDICE.md          lezioni in ordine, riassunto, concetti, prerequisiti, link ai file
                  <corso>/mappa/concetti/<Nome>.md dove un concetto è introdotto, ripreso, e per cosa è prerequisito
Temi d'esame:     <corso>/mappa/esami/STRUTTURA.md e una pagina per appello (core.esami), "Agli esami" nei concetti
Globale (root):   <root>/mappa/INDICE.md           tutti i corsi + concetti condivisi tra corsi
                  <root>/mappa/catalog.json        lo stesso in JSON, per agenti/script

I link sono Markdown relativi `[testo](<percorso>)`: funzionano in Obsidian e un agente li può seguire come path.
Gli appunti non vengono mai toccati.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from sbob.config import Course, Settings
from sbob.core import esami, frontmatter, naming
from sbob.core.archivio import archives_of
from sbob.core.batch import atomic_write_text, list_inputs, list_tree
from sbob.core.layout import Layout

SHORT = {"lez": "Lezione", "ese": "Esercitazione", "lab": "Laboratorio", "sem": "Seminario", "tde": "Tema d'esame"}
_UNSAFE = re.compile(r'[\\/:*?"<>|#^\[\]]+')


# Nomi che non sono concetti ma etichette della lezione: non servono a navigare e inquinano la mappa
GENERIC_CONCEPTS = {"argomento", "argomenti", "lezione", "esercizio", "esercizi", "esempio", "esempi", "introduzione",
                    "teoria", "ripasso", "richiamo", "richiami", "definizione", "definizioni", "dimostrazione", "teorema",
                    "osservazione", "osservazioni", "note", "appunti", "conclusione", "conclusioni", "riepilogo"}


def is_generic_concept(name: str) -> bool:
    return name.strip().casefold() in GENERIC_CONCEPTS


def load_schede(course: Course) -> dict[str, dict[str, Any]]:
    p = Layout.of(course).mappa / "schede.json"
    schede = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    for card in schede.values():             # vale anche per le schede già fatte
        card["concetti"] = [c for c in card.get("concetti", []) if not is_generic_concept(c["nome"])]
        card["prerequisiti"] = [p for p in card.get("prerequisiti", []) if not is_generic_concept(p)]
    return schede


def save_schede(course: Course, schede: dict[str, dict[str, Any]]) -> None:
    atomic_write_text(Layout.of(course).mappa / "schede.json",
                      json.dumps(schede, ensure_ascii=False, indent=2, sort_keys=True))


def concept_file(name: str) -> str:
    return (_UNSAFE.sub("-", name).strip(" .-") or "concetto") + ".md"


def link(text: str, target: Path, start: Path) -> str:
    """Link Markdown relativo da `start` (cartella del file che lo contiene) a `target`."""
    return f"[{text}](<{os.path.relpath(target, start)}>)"


def lesson_title(stem: str) -> str:
    n = naming.parse(stem)
    return f"{SHORT[n.tipo]} {n.num:02d}" + (f" (parte {n.parte})" if n.parte else "") if n else stem


def _lessons(course: Course) -> list[dict[str, Any]]:
    """Tutte le lezioni con almeno una trascrizione o un appunto, con i path e la scheda se c'è."""
    lay = Layout.of(course)
    schede = load_schede(course)
    stems: set[str] = {p.stem for p in list_inputs(lay.trascrizioni, [".md"])}
    stems |= {p.stem.removesuffix(naming.NOTES_SUFFIX) for p in list_inputs(lay.appunti, [".md"])
              if p.stem.endswith(naming.NOTES_SUFFIX)}
    out = []
    for stem in sorted(stems):
        n = naming.parse(stem)
        notes = lay.appunti / f"{stem}{naming.NOTES_SUFFIX}.md"
        tr = lay.trascrizioni / f"{stem}.md"
        s = schede.get(stem, {})
        src = notes if notes.exists() else tr
        argomento = frontmatter.read(src)[0].get("argomento") if src.exists() else None
        out.append({
            "edizione": course.anno_accademico,
            "lezione": stem, "titolo": lesson_title(stem) + (f" — {argomento}" if argomento else ""),
            "argomento": argomento,
            "data": n.data.isoformat() if n else None, "tipo": n.tipo if n else None, "numero": n.num if n else None,
            "appunti": str(notes) if notes.exists() else None, "trascrizione": str(tr) if tr.exists() else None,
            "riassunto": s.get("riassunto"), "concetti": s.get("concetti", []), "prerequisiti": s.get("prerequisiti", []),
        })
    return out


def _concept_map(lessons: list[dict[str, Any]]) -> dict[str, dict[str, list[dict]]]:
    concepts: dict[str, dict[str, list[dict]]] = {}
    for l in lessons:
        for c in l["concetti"]:
            role = "introdotto" if c.get("ruolo") == "introdotto" else "ripreso"
            concepts.setdefault(c["nome"], {"introdotto": [], "ripreso": [], "prerequisito_per": []})[role].append(l)
        for p in l["prerequisiti"]:
            concepts.setdefault(p, {"introdotto": [], "ripreso": [], "prerequisito_per": []})["prerequisito_per"].append(l)
    return concepts


def _lesson_link(l: dict, start: Path, current: str | None = None) -> str:
    label = f"{l['titolo']} · {l['data']}" if l["data"] else l["titolo"]
    if current and l.get("edizione") and l["edizione"] != current:       # lezione di un'edizione passata: si vede
        label += f" · edizione {l['edizione']}"
    target = l["appunti"] or l["trascrizione"]
    return link(label, Path(target), start) if target else label


def _materiale(course: Course) -> list[dict[str, Any]]:
    """File convertiti in materiale_md/, con tipo e modalità di conversione dal frontmatter."""
    lay = Layout.of(course)
    out = []
    for p in list_tree(lay.materiale_md, [".md"]):
        meta = frontmatter.read(p)[0]
        rel = p.relative_to(lay.materiale_md)
        orig = lay.materiale / rel.with_suffix("") if rel.suffix == ".md" else None
        out.append({"file": str(p), "originale": str(orig) if orig and orig.exists() else None,
                    "sezione": rel.parts[0] if len(rel.parts) > 1 else "", "nome": rel.with_suffix("").name,
                    "tipo": meta.get("tipo", "slide"), "conversione": meta.get("conversione")})
    return out


def _lesson_lines(l: dict, mappa: Path, cdir: Path, level: str, current: str,
                  exam_counts: dict[str, int] | None = None) -> list[str]:
    lines = [f"{level} {_lesson_link(l, mappa, current)}"]
    if l["riassunto"]:
        lines += ["", l["riassunto"]]
    if l["concetti"]:
        names = [link(c["nome"], cdir / concept_file(c["nome"]), mappa) +
                 (" *(nuovo)*" if c.get("ruolo") == "introdotto" else "") for c in l["concetti"]]
        lines += ["", "**Concetti:** " + ", ".join(names)]
    if l["prerequisiti"]:
        lines += ["", "**Prerequisiti:** " + ", ".join(l["prerequisiti"])]
    hot = sorted(((c["nome"], exam_counts[c["nome"]]) for c in l["concetti"] if exam_counts and exam_counts.get(c["nome"])),
                 key=lambda x: (-x[1], x[0].casefold()))
    if hot:
        lines += ["", "**Agli esami:** " + ", ".join(f"{n} ({esami.appelli(k)})" for n, k in hot)]
    files = [link(k, Path(l[k]), mappa) for k in ("appunti", "trascrizione") if l[k]]
    if files:
        lines += ["", "File: " + " · ".join(files)]
    return lines + [""]


def _materiale_lines(course: Course, materiale: list[dict], mappa: Path, level: str) -> list[str]:
    if not materiale:
        return []
    solo_testo = sum(1 for m in materiale if m["conversione"] in ("testo", "misto"))
    lines = [f"{level} Materiale", "", f"{len(materiale)} file convertiti in Markdown"
             + (f" · {solo_testo} in modalità solo testo (figure non trascritte: si rifanno con `sbob materiale {course.slug}`)"
                if solo_testo else ""), ""]
    by_section: dict[str, list[dict]] = {}
    for m in materiale:
        by_section.setdefault(m["sezione"] or "Generale", []).append(m)
    for sez in sorted(by_section):
        lines.append(f"{level}# {sez}")
        for m in by_section[sez]:
            orig = f" · {link('originale', Path(m['originale']), mappa)}" if m["originale"] else ""
            flag = " *(solo testo)*" if m["conversione"] in ("testo", "misto") else ""
            lines.append(f"- {link(m['nome'], Path(m['file']), mappa)} — {m['tipo']}{flag}{orig}")
        lines.append("")
    return lines


def render_course(course: Course, archives: list[Course] | tuple = ()) -> dict[str, Any]:
    """Mappa del corso. `archives`: edizioni passate (stesso docente) incluse come sezioni e nei concetti incrociati."""
    lay = Layout.of(course)
    mappa, cdir = lay.mappa, lay.mappa / "concetti"
    lessons = _lessons(course)
    editions = [(a, _lessons(a), _materiale(a)) for a in archives if a.cartella.exists()]
    concepts = _concept_map(lessons + [l for _, ls, _ in editions for l in ls])
    year = course.anno_accademico
    exs = esami.exams(course)
    exam_hits: dict[str, list[tuple[dict, dict]]] = {}
    for e in exs:
        for ex in e["esercizi"]:
            for a in ex["argomenti"]:
                exam_hits.setdefault(a, []).append((e, ex))
                concepts.setdefault(a, {"introdotto": [], "ripreso": [], "prerequisito_per": []})
    exam_counts = {a: esami.appelli_count(h) for a, h in exam_hits.items()}

    lines = [f"# Mappa — {course.nome} ({year})", "",
             "> Mappa per la navigazione (generata da `sbob indice`, non modificare a mano).",
             "> Per un agente: leggi prima questo file, poi apri solo gli appunti pertinenti.", ""]
    missing = [l for l in lessons if l["riassunto"] is None]
    lines.append(f"**{len(lessons)} lezioni** · {len(concepts)} concetti" +
                 (f" · {len(missing)} senza scheda (lancia `sbob mappa {course.slug}`)" if missing else "") +
                 (f" · edizioni passate: {', '.join(a.anno_accademico for a, _, _ in editions)}" if editions else ""))
    lines.append("")
    if exs:
        how = link("Com'è fatto l'esame", mappa / "esami" / "STRUTTURA.md", mappa)
        lines += [f"**Esami:** {how} — {len(exs)} temi analizzati: struttura, argomenti più frequenti e dove si studiano", ""]
    for l in lessons:
        lines += _lesson_lines(l, mappa, cdir, "##", year, exam_counts)
    materiale = _materiale(course)
    lines += _materiale_lines(course, materiale, mappa, "##")
    for a, a_lessons, a_materiale in editions:
        lines += [f"## Edizione {a.anno_accademico} (anno precedente, stesso docente)", "",
                  f"{len(a_lessons)} lezioni · {len(a_materiale)} file di materiale. Utile per confrontare come lo stesso "
                  f"argomento è stato spiegato: i concetti sono collegati tra le edizioni.", ""]
        for l in a_lessons:
            lines += _lesson_lines(l, mappa, cdir, "###", year)
        lines += _materiale_lines(a, a_materiale, mappa, "###")
    if concepts:
        lines += ["## Concetti del corso", ""]
        for name in sorted(concepts, key=str.casefold):
            c = concepts[name]
            n = len(c["introdotto"]) + len(c["ripreso"])
            lines.append(f"- {link(name, cdir / concept_file(name), mappa)} — "
                         + (f"{n} {'lezione' if n == 1 else 'lezioni'}" if n else "solo nei temi d'esame")
                         + (f", prerequisito per {len(c['prerequisito_per'])}" if c["prerequisito_per"] else "")
                         + (f", {esami.appelli(exam_counts[name])}" if exam_counts.get(name) else ""))
    atomic_write_text(mappa / "INDICE.md", "\n".join(lines).rstrip() + "\n")

    if cdir.exists():
        shutil.rmtree(cdir)                      # rigenerata da zero: niente concetti orfani
    for name, c in concepts.items():
        body = [f"# {name}", "", f"Corso: {link(course.nome, mappa / 'INDICE.md', cdir)}", ""]
        for key, title in (("introdotto", "Introdotto in"), ("ripreso", "Ripreso in"),
                           ("prerequisito_per", "Prerequisito per")):
            if c[key]:
                body += [f"## {title}", ""] + [f"- {_lesson_link(l, cdir, year)}" for l in c[key]] + [""]
        if hits := exam_hits.get(name):
            body += [f"## Agli esami ({esami.appelli(exam_counts[name])} su {len(exs)})", ""]
            body += [f"- {link(esami.label(e, ex), mappa / 'esami' / e['pagina'], cdir)} ({esami.TIPI[ex['tipo']]}): "
                     f"{ex['richiesta']}" for e, ex in hits] + [""]
        atomic_write_text(cdir / concept_file(name), "\n".join(body).rstrip() + "\n")

    esami.write_pages(course, exs, concepts, link, concept_file)

    return {"slug": course.slug, "nome": course.nome, "anno": year,
            "cartella": str(course.cartella), "indice": str(mappa / "INDICE.md"), "lezioni": lessons,
            "materiale": materiale,
            "esami": [{k: e[k] for k in ("rel", "data", "struttura", "esercizi", "pagina")} for e in exs],
            "edizioni": [{"anno": a.anno_accademico, "cartella": str(a.cartella), "lezioni": ls, "materiale": ms}
                         for a, ls, ms in editions],
            "concetti": sorted(concepts, key=str.casefold)}


def render_all(settings: Settings, only: list[str] | None = None) -> dict[str, Any]:
    courses = [c for s, c in settings.corsi.items() if not only or s in only]
    rendered = [render_course(c, archives_of(c)) for c in courses if c.cartella.exists()]
    root = settings.root / "mappa"
    shared: dict[str, list[str]] = {}
    for r in rendered:
        for name in r["concetti"]:
            shared.setdefault(name, []).append(r["slug"])
    lines = ["# Mappa di tutti i corsi", "",
             "> Punto di partenza per un agente: da qui ogni corso ha la sua mappa con riassunti e concetti.",
             f"> Generata il {datetime.now().strftime('%Y-%m-%d %H:%M')} da `sbob indice`.", ""]
    for r in rendered:
        n_sum = sum(1 for l in r["lezioni"] if l["riassunto"])
        lines.append(f"- {link(r['nome'], Path(r['indice']), root)} ({r['anno']}) — "
                     f"{len(r['lezioni'])} lezioni, {n_sum} con scheda, {len(r['concetti'])} concetti"
                     + (f" · edizioni passate: {', '.join(e['anno'] for e in r['edizioni'])}" if r["edizioni"] else ""))
    cross = {k: v for k, v in shared.items() if len(v) > 1}
    if cross:
        lines += ["", "## Concetti condivisi tra corsi", ""]
        for name in sorted(cross, key=str.casefold):
            lines.append(f"- **{name}**: " + ", ".join(cross[name]))
    if not only:                                 # l'indice globale solo quando li abbiamo tutti
        atomic_write_text(root / "INDICE.md", "\n".join(lines).rstrip() + "\n")
        atomic_write_text(root / "catalog.json", json.dumps(
            {"generato": datetime.now().isoformat(timespec="seconds"), "corsi": rendered},
            ensure_ascii=False, indent=2))
    return {"corsi": rendered, "indice_globale": str(root / "INDICE.md") if not only else None}
