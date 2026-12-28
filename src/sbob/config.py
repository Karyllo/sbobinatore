"""Caricamento configurazione: sbob.toml + .env.

Risoluzione del file di config (il primo che esiste):
  1. $SBOB_CONFIG
  2. ./sbob.toml
  3. ~/.config/sbob/sbob.toml

Il file .env viene cercato accanto a sbob.toml (poi nella cwd). Le variabili già
presenti nell'ambiente non vengono sovrascritte.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from sbob.core import prompts

CONFIG_HOME = Path.home() / ".config" / "sbob"
# Downloader delle registrazioni: fork con le correzioni (pacchetto installabile, archivio recman, click < 8.2).
# Con un indirizzo git uv lo installa da solo in un ambiente isolato: nessun clone manuale.
# TODO quando il fork è pubblicato su GitHub: verificare che questo indirizzo esista.
DEFAULT_ROOT = "~/sbob"

# Tipi di sorgente registrazioni supportati dal passo download
SOURCE_TYPES = {"txt", "webeep", "webpage-url", "webpage-html", "archives", "archivio"}
TRANSCRIBE_BACKENDS = {"gemini", "whisper"}  # whisper: non mantenuto


class ConfigError(Exception):
    pass


@dataclass
class Course:
    """Un corso: identità, dove stanno i suoi file e come vanno trattati."""

    slug: str                       # chiave in [corsi.<slug>], usata nei nomi file
    nome: str
    anno_accademico: str            # "2025-26"
    cartella: Path                  # assoluta, già risolta contro root
    lingua: str = "it"              # in cui parla il docente
    lingua_appunti: str = ""        # in cui si scrivono appunti e mappa; vuota = la stessa della lezione
    sorgente: dict[str, Any] = field(default_factory=dict)       # la prima fonte (compatibilità)
    sorgenti: list[dict[str, Any]] = field(default_factory=list) # tutte le fonti delle registrazioni
    trascrizione: str = "gemini"
    materiale: Path | None = None   # cartella webeep-sync, se diversa da <cartella>/materiale
    inizio_corso: str | None = None # "YYYY-MM-DD", per calcolare la settimana nel merge
    webeep_id: int | None = None    # id del corso su WeBeep (sbob webeep collega): abilita il passo `materiale`
    archivio: dict[str, int] = field(default_factory=dict)  # edizioni passate: anno → id WeBeep (stesso docente)
    archivio_docente: str | None = None   # docente scelto con `sbob archivio <corso> docenti` (altrimenti quello del corso)
    docente: str | None = None      # per i titoli dei file uniti (facoltativo)
    notebook_studio: str | None = None   # titolo del taccuino NotebookLM creato da `sbob notebook`
    archivio_di: str | None = None  # valorizzato solo sul Course derivato di un'edizione passata: slug del corso principale
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.lingua_appunti = self.lingua_appunti or self.lingua


@dataclass
class Settings:
    path: Path | None               # file sbob.toml caricato (None = default)
    root: Path
    lingua: str
    audio_bitrate: str
    modelli: dict[str, dict[str, Any]]   # ruolo → {provider, model, ...}
    providers: dict[str, dict[str, Any]] # nome → {tipo, chiavi, base_url, ...}
    corsi: dict[str, Course]
    raw: dict[str, Any]

    def corso(self, slug: str) -> Course:
        try:
            return self.corsi[slug]
        except KeyError:
            disponibili = ", ".join(sorted(self.corsi)) or "(nessuno)"
            raise ConfigError(f"Corso '{slug}' non trovato. Disponibili: {disponibili}") from None


# Default sensati: si possono sovrascrivere tutti in sbob.toml
DEFAULT_PROVIDERS: dict[str, dict[str, Any]] = {
    "gemini": {"tipo": "gemini", "chiavi": "GOOGLE_API_KEY"},
    "deepseek": {"tipo": "openai", "chiavi": "DEEPSEEK_API_KEY", "base_url": "https://api.deepseek.com",
                 "thinking_param": "deepseek"},  # V4 ragiona per default: va spento esplicitamente
    "openai": {"tipo": "openai", "chiavi": "OPENAI_API_KEY"},
    "anthropic": {"tipo": "anthropic", "chiavi": "ANTHROPIC_API_KEY"},
}

DEFAULT_MODELLI: dict[str, dict[str, Any]] = {
    # Ogni modello Gemini ha la sua quota giornaliera (per chiave): i ruoli sono distribuiti su modelli diversi, così
    # nessuno si satura da solo, e il più nuovo STABILE resta agli appunti, il lavoro più difficile.
    # Il 2026-12-23 TUTTI i Flash (3.5-3.8) davano 503 "alta domanda" anche su richieste minime, mentre rispondevano
    # i Lite e gemini-4-helium (Gemini 4, ragionamento, 1M in / 65k out): agli appunti va helium, poi hydrogen, poi Lite.
    # Le preview (gemini-3-flash-preview) sono state tolte: possono essere ritirate.
    # `riserva` = altro modello con quota separata, usato quando finisce quella principale.
    # Trascrizione: solo modelli dedicati ("transcribe"). Il 2026-12-27, su 50 minuti di lezione, 3.5 Flash-Lite saltava
    # passaggi (anche l'enunciato di un teorema) e su 45 minuti in un colpo riassumeva; i dedicati non hanno perso niente.
    # rpm dai token al minuto del piano gratuito: 10 minuti di audio = 15.000 token (100.000/min il primo, 10.000 la riserva).
    # `thinking` vale solo se in sbob.toml si mette un modello generico: i dedicati non ragionano (vedi llm/gemini.py).
    "trascrizione": {"provider": "gemini", "model": "gemini-transcribe-1", "rpm": 6, "max_tokens": 65536,
                     "temperature": 0.0, "thinking": "low",
                     "riserva": {"provider": "gemini", "model": "gemini-3.5-transcribe", "rpm": 1}},
    # Prove del 2026-12-27 su materiale vero (4 pagine a mano, una soluzione d'esame, una dispensa, una lezione):
    #   3.1 Flash-Lite accorcia (2 blocchi di parlato su 3, uno svolgimento saltato nel PDF, 4 domande a crocette fuse in una);
    #   3.5 Flash-Lite è completo e veloce, ma debole su figure e formule difficili; Gemini 4 hydrogen il più fedele su
    #   scrittura a mano, figure, temi e appunti: gratuito, quota separata da helium, lento (1-5 minuti a richiesta).
    #   Ogni tanto una richiesta non risponde più: `timeout` 420 s (la più lunga riuscita: 278) invece dei 600 normali e
    #   3 tentativi, poi la riserva.
    # I Lite rispondono in pochi secondi (1.800 richieste nei registri: metà entro 3-12 s, 95 su 100 entro 30) ma ogni tanto
    # restano appesi fino ai 600 s: con `timeout` 180 un blocco fermo costa 3 minuti invece di 10.
    "refiner": {"provider": "gemini", "model": "gemini-3.5-flash-lite", "rpm": 30,
                "temperature": 0.1, "max_tokens": 8192, "timeout": 180, "tentativi": 3,
                "riserva": {"provider": "gemini", "model": "gemini-3.1-flash-lite", "rpm": 30}},
    "notes": {"provider": "gemini", "model": "gemini-4-helium", "rpm": 10,
              "temperature": 0.3, "top_p": 0.95, "max_tokens": 65536, "thinking": True,
              "riserva": {"provider": "gemini", "model": "gemini-4-hydrogen", "rpm": 10, "timeout": 420, "tentativi": 3,
                          "riserva": {"provider": "gemini", "model": "gemini-3.5-flash-lite", "rpm": 15, "timeout": 180}}},
    "pdf": {"provider": "gemini", "model": "gemini-4-hydrogen", "rpm": 10, "timeout": 420, "tentativi": 3,
            "riserva": {"provider": "gemini", "model": "gemini-3.5-flash-lite", "rpm": 15}},
    # solo testo (niente visione): usato dal passo materiale quando anche la riserva è senza quota
    "pdf_testo": {"provider": "gemini", "model": "gemini-3.5-flash-lite", "rpm": 30, "temperature": 0.1,
                  "max_tokens": 8192, "timeout": 180, "workers": 4},
    "mappa": {"provider": "gemini", "model": "gemini-3.5-flash-lite", "rpm": 30, "temperature": 0.2,
              "max_tokens": 4096, "timeout": 180, "riserva": {"provider": "gemini", "model": "gemini-3.1-flash-lite", "rpm": 30}},
    # schede dei temi d'esame (stesso passo `mappa`). Chi personalizza solo [modelli.mappa] usa quello anche qui
    "esami": {"provider": "gemini", "model": "gemini-4-hydrogen", "rpm": 10, "temperature": 0.2, "max_tokens": 16384,
              "timeout": 420, "tentativi": 3,
              "riserva": {"provider": "gemini", "model": "gemini-3.5-flash-lite", "rpm": 15}},
}


REPO_URL = "git+https://github.com/Karyllo/sbobinatore"


def install_command(*extras: str) -> str:
    """Comando per aggiungere pezzi a sbob. `--reinstall` riparte dall'indirizzo GitHub (il pacchetto non è su PyPI)
    e riporta sempre anche `base`, altrimenti si perderebbero Gemini e il login."""
    names = ",".join(dict.fromkeys(["base", *extras]))
    return f'uv tool install --reinstall "sbobinatore[{names}] @ {REPO_URL}"'


def find_config_file() -> Path | None:
    candidates = []
    if env := os.environ.get("SBOB_CONFIG"):
        candidates.append(Path(env).expanduser())
    candidates += [Path.cwd() / "sbob.toml", CONFIG_HOME / "sbob.toml"]
    return next((p for p in candidates if p.is_file()), None)


def _expand(p: str | Path) -> Path:
    return Path(os.path.expandvars(str(p))).expanduser()


def _merge(base: dict, over: dict) -> dict:
    out = {k: dict(v) for k, v in base.items()}
    for k, v in over.items():
        out[k] = {**out.get(k, {}), **v}
    return out


def _exam_role(modelli: dict) -> dict:
    """Chi ha scelto un altro modello per la mappa lo vuole anche per i temi d'esame, finché non dice altro."""
    return {**modelli, "esami": modelli["mappa"]} if "mappa" in modelli and "esami" not in modelli else modelli


def _lingua(codice: str, dove: str) -> str:
    if codice not in prompts.lingue():
        nomi = ", ".join(f'"{c}" ({v["nome"].lower()})' for c, v in prompts.lingue().items())
        raise ConfigError(f"{dove}: lingua {codice!r} non disponibile. Disponibili: {nomi}")
    return codice


def _parse_course(slug: str, data: dict[str, Any], root: Path, lingua: str, lingua_appunti: str = "") -> Course:
    for key in ("nome", "anno_accademico"):
        if key not in data:
            raise ConfigError(f"[corsi.{slug}]: manca '{key}'")
    cartella = data.get("cartella", f"{data['anno_accademico']}/{slug}")
    cartella_path = _expand(cartella)
    if not cartella_path.is_absolute():
        cartella_path = root / cartella_path

    # Le registrazioni possono stare in posti diversi (WeBeep, archivio recman, sito del docente, link diretti):
    # `sorgenti = [ {...}, {...} ]` per più fonti, oppure `sorgente = {...}` per una sola.
    raw_sources = data.get("sorgenti") or ([data["sorgente"]] if data.get("sorgente") else [])
    sorgenti = [dict(s) for s in raw_sources]
    for s in sorgenti:
        if s.get("tipo") not in SOURCE_TYPES:
            raise ConfigError(f"[corsi.{slug}] sorgente tipo deve essere uno di {sorted(SOURCE_TYPES)} (trovato: {s.get('tipo')!r})")
    sorgente = sorgenti[0] if sorgenti else {}

    trascrizione = data.get("trascrizione", "gemini")
    if trascrizione == "notebooklm":        # tolto il 2026-12-27: le config che lo hanno ancora passano a Gemini da sole
        trascrizione = "gemini"
    if trascrizione not in TRANSCRIBE_BACKENDS:
        raise ConfigError(f"[corsi.{slug}].trascrizione deve essere uno di {sorted(TRANSCRIBE_BACKENDS)}")

    known = {"nome", "anno_accademico", "cartella", "lingua", "lingua_appunti", "sorgente", "sorgenti", "archivio", "archivio_docente", "docente", "notebook_studio", "trascrizione",
             "notebook", "materiale", "inizio_corso", "webeep_id"}
    return Course(
        slug=slug,
        nome=data["nome"],
        anno_accademico=data["anno_accademico"],
        cartella=cartella_path,
        lingua=(parlata := _lingua(data.get("lingua", lingua), f"[corsi.{slug}]")),
        lingua_appunti=_lingua(data.get("lingua_appunti", lingua_appunti) or parlata, f"[corsi.{slug}]"),
        sorgente=sorgente,
        sorgenti=sorgenti,
        trascrizione=trascrizione,
        materiale=_expand(data["materiale"]) if data.get("materiale") else None,
        inizio_corso=data.get("inizio_corso"),
        webeep_id=int(data["webeep_id"]) if data.get("webeep_id") else None,
        archivio={str(k): int(v) for k, v in (data.get("archivio") or {}).items()},
        archivio_docente=data.get("archivio_docente"),
        docente=data.get("docente"),
        notebook_studio=data.get("notebook_studio"),
        extra={k: v for k, v in data.items() if k not in known},
    )


def load_settings(path: Path | None = None) -> Settings:
    path = path or find_config_file()
    raw: dict[str, Any] = {}
    if path:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
        load_dotenv(path.parent / ".env", override=False)
    load_dotenv(Path.cwd() / ".env", override=False)

    root = _expand(raw.get("root", DEFAULT_ROOT))
    lingua = _lingua(raw.get("lingua", prompts.PREDEFINITA), "sbob.toml")
    corsi = {slug: _parse_course(slug, data, root, lingua, raw.get("lingua_appunti", ""))
             for slug, data in raw.get("corsi", {}).items()}

    return Settings(
        path=path,
        root=root,
        lingua=lingua,
        audio_bitrate=raw.get("audio", {}).get("bitrate", "32k"),
        modelli=_merge(DEFAULT_MODELLI, _exam_role(raw.get("modelli", {}))),
        providers=_merge(DEFAULT_PROVIDERS, raw.get("providers", {})),
        corsi=corsi,
        raw=raw,
    )
