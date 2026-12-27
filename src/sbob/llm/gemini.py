"""Adapter Gemini (google-genai)."""

from __future__ import annotations

import time
import unicodedata
from pathlib import Path
from typing import Any

from sbob.llm.base import SILENCE, ErrorKind, FilePart, ImagePart, LLMResult, Message, Params, TextPart, Usage
from sbob.llm.errors import classify

_SAFETY_CATEGORIES = ("HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
                      "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")
UPLOAD_TIMEOUT = 300.0        # secondi senza risposta su caricamento, stato e cancellazione dei file
INLINE_LIMIT = 10_000_000     # byte: sotto, un PDF viaggia dentro la richiesta (il limite di Google è 20 MB, codifica compresa)
_FINISH = {"STOP": "stop", "MAX_TOKENS": "length"}


def ascii_name(path: Path) -> str:
    """Nome accettato nelle intestazioni HTTP: "français.pdf" → "francais.pdf", "数学.pdf" → "file.pdf"."""
    def clean(text: str) -> str:
        return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().strip()
    return (clean(path.stem) or "file") + clean(path.suffix)


class GeminiProvider:
    def __init__(self, name: str, key: str, conf: dict[str, Any]):
        from google import genai
        from google.genai import types

        self.name = name
        # senza timeout qui, caricare un file (che non passa da `complete`) può restare appeso per sempre
        self.client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=int(UPLOAD_TIMEOUT * 1000)))
        self.safety = conf.get("safety", "BLOCK_ONLY_HIGH")

    # -- file API ---------------------------------------------------------
    def _upload(self, part: FilePart, timeout: float = 300.0):
        from google.genai import types

        # file aperto e non percorso: dal percorso la libreria mette il nome vero in un'intestazione HTTP, che non regge gli accenti
        with open(part.path, "rb") as f:
            up = self.client.files.upload(file=f, config=types.UploadFileConfig(mime_type=part.mime_type,
                                                                                display_name=ascii_name(part.path)))
        deadline, wait, state = time.monotonic() + timeout, 2.0, getattr(up, "state", None)
        while True:                                   # ogni controllo conta nelle richieste al minuto: sempre più radi
            if state == types.FileState.ACTIVE:
                return up
            if state == types.FileState.FAILED:
                self._delete(up)
                raise RuntimeError(f"Elaborazione file fallita lato Google: {part.path.name}")
            if time.monotonic() >= deadline:
                break
            time.sleep(wait)
            wait = min(wait * 1.5, 10.0)
            state = self.client.files.get(name=up.name or "").state
        self._delete(up)
        raise TimeoutError(f"{part.path.name} non è diventato ACTIVE entro {timeout:.0f}s")

    def _delete(self, up) -> None:
        try:
            self.client.files.delete(name=up.name)
        except Exception:  # noqa: BLE001 — Google li cancella comunque dopo due giorni
            pass

    def _contents(self, messages: list[Message], uploaded: list):
        from google.genai import types

        out = []
        room = INLINE_LIMIT
        for m in messages:
            parts = []
            for p in m.parts:
                if isinstance(p, TextPart):
                    parts.append(types.Part.from_text(text=p.text))
                elif isinstance(p, ImagePart):
                    parts.append(types.Part.from_bytes(data=p.data, mime_type=p.mime_type))
                elif isinstance(p, FilePart) and p.mime_type == "application/pdf" and (size := p.path.stat().st_size) <= room:
                    room -= size
                    parts.append(types.Part.from_bytes(data=p.path.read_bytes(), mime_type=p.mime_type))
                elif isinstance(p, FilePart):
                    up = self._upload(p)
                    uploaded.append(up)
                    parts.append(types.Part.from_uri(file_uri=up.uri, mime_type=p.mime_type))
            out.append(types.Content(role="model" if m.role == "assistant" else "user", parts=parts))
        return out

    # -- chiamata -----------------------------------------------------------
    def complete(self, messages: list[Message], model: str, params: Params) -> LLMResult:
        from google.genai import types

        uploaded: list = []
        try:
            cfg: dict[str, Any] = {
                "safety_settings": [types.SafetySetting(category=c, threshold=self.safety)  # type: ignore[arg-type]
                                    for c in _SAFETY_CATEGORIES],
                "http_options": types.HttpOptions(timeout=int(params.timeout * 1000)),
                "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
            }
            if params.temperature is not None:
                cfg["temperature"] = params.temperature
            if params.top_p is not None:
                cfg["top_p"] = params.top_p
            if params.max_tokens:
                cfg["max_output_tokens"] = params.max_tokens
            if params.system:
                cfg["system_instruction"] = params.system
            dedicated = "transcribe" in model      # modelli solo per trascrivere: non ragionano
            if params.thinking and not dedicated:       # True = HIGH; una stringa è il livello (la trascrizione usa "low": il ragionamento non serve e mangia il budget di output)
                level = params.thinking.upper() if isinstance(params.thinking, str) else "HIGH"
                cfg["thinking_config"] = types.ThinkingConfig(include_thoughts=False, thinking_level=level)  # type: ignore[arg-type]

            resp = self.client.models.generate_content(
                model=model, contents=self._contents(messages, uploaded),
                config=types.GenerateContentConfig(**cfg))
            res = self._parse(resp)
            if dedicated and not res.text and res.finish_reason == "stop":
                return LLMResult(text=SILENCE, usage=res.usage, finish_reason="stop")     # vuoto = nessuno parla (es. la pausa)
            return res
        except Exception as e:  # noqa: BLE001 — il contratto è: mai eccezioni
            return LLMResult(error_kind=classify(e), error=f"{type(e).__name__}: {e}")
        finally:
            for up in uploaded:
                self._delete(up)

    @staticmethod
    def _parse(resp) -> LLMResult:
        u = getattr(resp, "usage_metadata", None)
        usage = Usage(
            input_tokens=getattr(u, "prompt_token_count", 0) or 0,
            output_tokens=(getattr(u, "candidates_token_count", None) or getattr(u, "response_token_count", None) or 0),
            cached_tokens=getattr(u, "cached_content_token_count", 0) or 0,
            thinking_tokens=getattr(u, "thoughts_token_count", 0) or 0,
        ) if u else Usage()
        cand = (resp.candidates or [None])[0]
        reason_raw = getattr(getattr(cand, "finish_reason", None), "name", None) or str(getattr(cand, "finish_reason", ""))
        finish = _FINISH.get(reason_raw, "safety" if reason_raw and reason_raw not in ("FINISH_REASON_UNSPECIFIED", "None", "") else None)
        text = resp.text
        if not text:
            blocked = finish == "safety" or getattr(getattr(resp, "prompt_feedback", None), "block_reason", None)
            return LLMResult(usage=usage, finish_reason=finish,
                             error_kind=ErrorKind.BLOCKED if blocked else ErrorKind.OTHER,
                             error=f"risposta vuota (finish_reason={reason_raw or 'n/d'})")
        return LLMResult(text=text, usage=usage, finish_reason=finish)
