"""Prompt in src/sbob/prompts/<lingua>/<nome>.md (placeholder str.format). Fuori dal codice: si modificano senza toccarlo.
Una lingua = una cartella con gli stessi file di `it/` e un `lingua.toml` (nome e parole usate dal codice): per aggiungerne
una non serve toccare il codice, e tests/test_lingue.py controlla che non manchi niente."""

from __future__ import annotations

import tomllib
from functools import cache
from pathlib import Path

_DIR = Path(__file__).resolve().parent.parent / "prompts"
PREDEFINITA = "it"


@cache
def lingue() -> dict[str, dict[str, str]]:
    """Le lingue disponibili: codice → contenuto di lingua.toml. La predefinita per prima."""
    found = {p.parent.name: tomllib.loads(p.read_text(encoding="utf-8")) for p in sorted(_DIR.glob("*/lingua.toml"))}
    return {PREDEFINITA: found[PREDEFINITA], **found}


def parola(lingua: str, chiave: str) -> str:
    """Una parola o frase breve di lingua.toml."""
    return lingue()[lingua][chiave]


@cache
def load(lingua: str, nome: str, variante: str | None = None) -> str:
    """`variante` (es. il provider): se esiste <nome>.<variante>.md si usa quella, altrimenti <nome>.md.
    Serve a tarare il prompt su modelli che interpretano le stesse istruzioni in modo diverso."""
    if variante and (v := _DIR / lingua / f"{nome}.{variante}.md").exists():
        return v.read_text(encoding="utf-8")
    path = _DIR / lingua / f"{nome}.md"
    if not path.exists():
        raise FileNotFoundError(f"Prompt '{nome}' non disponibile per la lingua '{lingua}' (lingue: {', '.join(lingue())})")
    return path.read_text(encoding="utf-8")


def render(lingua: str, nome: str, variante: str | None = None, **values: str) -> str:
    return load(lingua, nome, variante).format(**values)
