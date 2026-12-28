"""Ogni lingua deve avere tutto quello che ha l'italiano: è il controllo da far passare quando se ne aggiunge una."""
import re
import string
from pathlib import Path
from types import SimpleNamespace

import pytest

from sbob.config import ConfigError, load_settings
from sbob.core import prompts
from sbob.steps.notes import pipeline

DIR = Path(prompts.__file__).resolve().parent.parent / "prompts"
CARTELLE = sorted(p.name for p in DIR.iterdir() if p.is_dir())
BASE = sorted(p.name for p in (DIR / "it").glob("*.md") if p.name.count(".") == 1)      # le varianti (notes.deepseek.md) sono facoltative
CON_CAMPI = {"refiner", "notes", "mappa", "esame"}                                       # quelli che passano da str.format


def campi(testo: str) -> set[str]:
    return {f for _, f, _, _ in string.Formatter().parse(testo) if f}


@pytest.mark.parametrize("lingua", CARTELLE)
def test_lingua_completa(lingua):
    assert lingua in prompts.lingue(), "manca lingua.toml"
    assert prompts.lingue()[lingua].keys() == prompts.lingue()["it"].keys()
    assert all(v.strip() for v in prompts.lingue()[lingua].values())
    assert campi(prompts.parola(lingua, "pdf_pagine")) == {"first", "last", "total"}
    for nome in BASE:
        testo = (DIR / lingua / nome).read_text(encoding="utf-8")
        assert testo.strip(), nome
        if nome[:-3] in CON_CAMPI:
            assert campi(testo) == campi((DIR / "it" / nome).read_text(encoding="utf-8")), nome
    # il segnale delle figure che il codice scrive è lo stesso di cui parla il prompt
    segnale = prompts.parola(lingua, "pdf_figura").split(":")[0]
    assert segnale in prompts.load(lingua, "pdf_testo") and "[!figura]" in prompts.load(lingua, "pdf")


@pytest.mark.parametrize("lingua", CARTELLE)
def test_i_valori_letti_dal_codice_non_si_traducono(lingua):
    for nome, valori in {"mappa": ("riassunto", "concetti", "nome", "ruolo", "introdotto", "ripreso", "prerequisiti"),
                         "esame": ("data", "struttura", "tempo", "soglie", "parti", "descrizione", "punti", "esercizi", "numero",
                                   "parte", "tipo", "richiesta", "argomenti", "teoria", "vero_falso", "esercizio")}.items():
        testo = prompts.load(lingua, nome)
        assert not [v for v in valori if not re.search(rf'"{v}"', testo)], nome


def test_spagnolo_negli_appunti():
    assert pipeline.split_topics("## T\n\ntexto\n\nTEMAS: a; b\n", "es") == ("## T\n\ntexto\n", ["a", "b"])


def test_lingua_sconosciuta_si_dice_subito(tmp_path):
    cfg = tmp_path / "sbob.toml"
    cfg.write_text('lingua = "it"\n[corsi.x]\nnome = "X"\nanno_accademico = "2026-27"\nlingua = "es"\n')
    assert load_settings(cfg).corso("x").lingua == "es"
    cfg.write_text('lingua = "xx"\n')
    with pytest.raises(ConfigError, match="spagnolo"):
        load_settings(cfg)


class _Finto:
    """Un ruolo che non chiama nessuno: tiene le richieste e risponde sempre uguale."""
    provider_name, model, label, workers, available = "finto", "finto-1", "finto-1", 1, True

    def __init__(self, risposta: str):
        self.risposta, self.richieste = risposta, []

    def complete(self, messaggi, **_):
        self.richieste.append(str(messaggi[0]))
        return SimpleNamespace(ok=True, text=self.risposta, model=self.model, error=None)


def test_appunti_in_un_altra_lingua(tmp_path):
    cfg = tmp_path / "sbob.toml"
    corso = '[corsi.x]\nnome = "X"\nanno_accademico = "2026-27"\nlingua = "es"\n'
    cfg.write_text(corso)
    assert load_settings(cfg).corso("x").lingua_appunti == "es"                       # di norma la stessa
    cfg.write_text(corso + 'lingua_appunti = "it"\n')
    x = load_settings(cfg).corso("x")
    assert (x.lingua, x.lingua_appunti) == ("es", "it")
    cfg.write_text('lingua_appunti = "it"\n' + corso)                                 # anche per tutti i corsi
    assert load_settings(cfg).corso("x").lingua_appunti == "it"
    cfg.write_text(corso + 'lingua_appunti = "xx"\n')
    with pytest.raises(ConfigError, match="xx"):
        load_settings(cfg)

    def giro(lingua, appunti):
        refiner, notes = _Finto("hola a todos hoy"), _Finto("## Titolo\n\nciao a tutti oggi\n\nARGOMENTI: a; b")
        testo, argomenti, errori = pipeline.generate_notes("hola a todos hoy", refiner, notes, lingua, "x", 850, lingua_appunti=appunti)
        assert not errori
        return refiner.richieste[0], notes.richieste[0], argomenti

    pulizia, scrittura, argomenti = giro("es", "it")
    assert "Inicio" in pulizia and "Agisci come" in scrittura and "altra lingua" in scrittura and argomenti == ["a", "b"]
    assert "altra lingua" not in giro("it", None)[1] and giro("it", None)[1] == giro("it", "it")[1]
