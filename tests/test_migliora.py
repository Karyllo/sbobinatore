import json

import pytest

from sbob.core import frontmatter
from sbob.core.layout import Layout
from sbob.core.report import NeedsHuman, QuotaExhausted
from sbob.core.verify import blocks_from_log
from sbob.llm.base import ErrorKind, LLMResult
from sbob.steps.base import StepContext
from sbob.steps.notes import migliora as mod
from sbob.steps.notes.chunker import chunk_text
from sbob.steps.notes.pipeline import SEPARATOR

A, B = "2025-09-17_prova_lez01", "2025-09-18_prova_lez02"
MAIN = "fake-1"                                             # il principale in conftest


def _word(n: int) -> str:                                   # parole di sole lettere, diverse una dall'altra
    return "w" + "".join(chr(97 + int(d)) for d in f"{n:05d}")


class Role:
    label, model, workers, provider_name = f"fake/{MAIN}", MAIN, 1, "fake"

    def __init__(self, fn):
        self.fn, self.calls, self.available = fn, [], True

    def complete(self, messages, item=None, validate=None, **kw):
        self.calls.append(item)
        return self.fn(item)


def _ok(item):
    return LLMResult(text="## Nuovo\n\n" + "riga\n" * 8 + "\nARGOMENTI: a; b", model=MAIN)


@pytest.fixture
def course(settings, monkeypatch):
    c = settings.corso("prova")
    lay = Layout.of(c)
    lay.ensure("trascrizioni", "appunti")
    rows = []
    for stem, authors in ((A, [MAIN, "lite", MAIN]), (B, [MAIN, MAIN, "lite"])):
        raw = " ".join(_word(i) for i in range(2400))
        (lay.trascrizioni / f"{stem}.md").write_text(frontmatter.join({"backend": "x"}, raw))
        body = SEPARATOR.join(f"## Vecchio {i}\n\n{t}" for i, t in enumerate(chunk_text(raw), 1)) + "\n"
        meta = frontmatter.lesson_meta(c, stem, modello="da cache ×3")
        (lay.appunti / f"{stem}_appunti.md").write_text(frontmatter.join(meta, body))
        rows += [{"role": "notes", "item": f"{stem}#{i}", "model": m, "error": None} for i, m in enumerate(authors, 1)]
    lay.state.mkdir(parents=True, exist_ok=True)
    lay.costs.write_text("".join(json.dumps(r) + "\n" for r in rows))
    roles = {"refiner": Role(lambda i: LLMResult(text="corto")), "notes": Role(_ok), "override": None}

    class Reg:
        def __init__(self, settings, tracker): pass

        def role(self, name, override=None):
            if name == "notes":
                roles["override"] = override
            return roles[name]
    monkeypatch.setattr(mod, "Registry", Reg)
    return settings, c, lay, roles


def _run(course, **kw):
    settings, c, *_ = course
    return mod.run(StepContext(settings, c, quiet=True, **kw))


def _sections(lay, stem):
    return frontmatter.read(lay.appunti / f"{stem}_appunti.md")[1].rstrip("\n").split(SEPARATOR)


def test_redoes_only_the_weak_blocks_without_reserve(course):
    _, _, lay, roles = course
    before = {s: _sections(lay, s) for s in (A, B)}
    old_text = (lay.appunti / f"{A}_appunti.md").read_text()
    rep = _run(course)
    assert sorted(rep.done) == [A, B] and not rep.failed and rep.exit_code == 0
    assert sorted(roles["notes"].calls) == [f"{A}#2", f"{B}#3"] == sorted(roles["refiner"].calls)
    assert roles["override"] == {"riserva": None}
    after = _sections(lay, A)
    assert after[0] == before[A][0] and after[2] == before[A][2] and after[1].startswith("## Nuovo")
    assert "ARGOMENTI" not in after[1] and len(after) == 3
    assert _sections(lay, B)[:2] == before[B][:2]
    assert frontmatter.read(lay.appunti / f"{A}_appunti.md")[0]["modello"] == MAIN
    assert [p.read_text() for p in (lay.state / "prima").glob(f"{A}*")] == [old_text]
    assert blocks_from_log(lay)[A] == {1: MAIN, 2: MAIN, 3: MAIN}
    again = _run(course)                                    # niente più da fare
    assert again.done == [] and again.skipped == [A, B] and len(roles["notes"].calls) == 2


def test_dry_run_lists_and_touches_nothing(course):
    lay = course[2]
    old = {p: p.read_text() for p in lay.appunti.iterdir()}
    log = lay.costs.read_text()
    rep = _run(course, dry_run=True)
    assert rep.done == [A, B] and "2 blocchi da rifare" in rep.notes[0] and any("blocco 2 di 3" in n for n in rep.notes)
    assert {p: p.read_text() for p in lay.appunti.iterdir()} == old and lay.costs.read_text() == log
    assert _run(course, dry_run=True, only={B}).done == [B]


def test_failed_block_stays_as_it_was(course):
    _, _, lay, roles = course
    old = (lay.appunti / f"{A}_appunti.md").read_text()
    roles["notes"].fn = lambda i: LLMResult(error_kind=ErrorKind.SERVER, error="503") if i.startswith(A) else _ok(i)
    rep = _run(course)
    assert rep.done == [B] and [x.item for x in rep.failed] == [A] and "503" in rep.failed[0].error
    assert (lay.appunti / f"{A}_appunti.md").read_text() == old
    assert blocks_from_log(lay)[A][2] == "lite" and blocks_from_log(lay)[B][3] == MAIN


def test_rejected_answers_in_the_log_do_not_count(course):
    _, _, lay, roles = course

    def rejected(item):                                     # il log segna la richiesta come riuscita, il controllo la rifiuta
        with open(lay.costs, "a") as f:
            f.write(json.dumps({"role": "notes", "item": item, "model": MAIN, "error": None}) + "\n")
        return LLMResult(error_kind=ErrorKind.OTHER, error="output rifiutato")
    roles["notes"].fn = rejected
    _run(course)
    assert blocks_from_log(lay)[A][2] == "lite"


def test_quota_keeps_finished_blocks_and_stops(course):
    _, _, lay, roles = course

    def fn(item):
        if item.startswith(B):
            roles["notes"].available = False
            raise QuotaExhausted("quota", action="aspetta")
        return _ok(item)
    roles["notes"].fn = fn
    with pytest.raises(NeedsHuman):
        _run(course)
    assert _sections(lay, A)[1].startswith("## Nuovo") and "Vecchio 3" in _sections(lay, B)[2]
    roles["notes"].fn, roles["notes"].available = _ok, True
    assert _run(course).done == [B]                         # si riparte da ciò che manca


def test_no_refiner_call_when_primary_is_out_of_quota(course):
    roles = course[3]
    roles["notes"].available = False
    with pytest.raises(QuotaExhausted):
        _run(course)
    assert roles["refiner"].calls == [] and roles["notes"].calls == []


@pytest.mark.parametrize("damage", ["count", "shift", "cache", "transcript"])
def test_lessons_that_do_not_line_up_are_left_alone(course, damage):
    _, _, lay, roles = course
    path = lay.appunti / f"{A}_appunti.md"
    meta, body = frontmatter.read(path)
    s = body.rstrip().split(SEPARATOR)
    if damage == "count":
        path.write_text(frontmatter.join(meta, SEPARATOR.join(s[:2])))
    elif damage == "shift":
        path.write_text(frontmatter.join(meta, SEPARATOR.join([s[1], s[0], s[2]])))
    elif damage == "cache":
        (lay.state / "cache" / A).mkdir(parents=True)
    else:
        (lay.trascrizioni / f"{A}.md").unlink()
    old = path.read_text()
    rep = _run(course)
    assert [f.item for f in rep.failed] == [A] and rep.done == [B] and path.read_text() == old
    assert "--force" in rep.failed[0].error


def test_lesson_entirely_by_another_model_only_on_request(course):
    _, _, lay, roles = course
    rows = [{"role": "notes", "item": f"{A}#{i}", "model": "scelta-mia", "error": None} for i in (1, 2, 3)]
    with open(lay.costs, "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    rep = _run(course, dry_run=True)
    assert rep.done == [B] and any("scritta tutta da scelta-mia" in n for n in rep.notes)
    assert _run(course, dry_run=True, only={A}).done == [A]
