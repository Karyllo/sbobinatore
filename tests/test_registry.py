"""Il registry gestisce retry, rotazione chiavi e costi senza dipendere da un SDK reale."""

import pytest

from sbob.core.report import NeedsHuman
from sbob.llm import registry as reg_mod
from sbob.llm.base import ErrorKind, LLMResult, Message, Usage
from sbob.llm.cost import CostTracker


class FakeProvider:
    script: list = []   # sequenza di risultati condivisa tra le istanze
    calls: list = []

    def __init__(self, name, key, conf):
        self.name, self.key = name, key

    def complete(self, messages, model, params):
        FakeProvider.calls.append(self.key)
        return FakeProvider.script.pop(0)


@pytest.fixture
def registry(settings, monkeypatch):
    monkeypatch.setattr(reg_mod, "_make_provider", lambda tipo, name, key, conf: FakeProvider(name, key, conf))
    monkeypatch.setattr(reg_mod.time, "sleep", lambda s: None)
    monkeypatch.setenv("FAKE_KEY_ACCOUNT1", "k1")
    monkeypatch.setenv("FAKE_KEY_ACCOUNT2", "k2")
    FakeProvider.calls = []
    return reg_mod.Registry(settings, CostTracker())


def ok(text="ciao\n" * 10, inp=100, out=50):
    return LLMResult(text=text, usage=Usage(input_tokens=inp, output_tokens=out))


def test_retry_then_success_and_cost(registry):
    FakeProvider.script = [LLMResult(error_kind=ErrorKind.RATE_LIMIT, error="429"), ok()]
    role = registry.role("notes", {"prezzi": {"input": 1.0, "output": 2.0}})
    r = role.complete([Message.user("x")])
    assert r.ok and r.provider == "fake" and r.model == "fake-1"
    assert FakeProvider.calls == ["k1", "k2"]            # round-robin sulle chiavi
    s = registry.tracker.summary()
    assert s["per_modello"]["notes:fake/fake-1"]["calls"] == 2
    assert s["usd_totale"] == pytest.approx((100 * 1 + 50 * 2) / 1e6, rel=1e-3)


def test_quota_kills_key_then_needs_human(registry):
    FakeProvider.script = [LLMResult(error_kind=ErrorKind.QUOTA)] * 2
    with pytest.raises(NeedsHuman):
        registry.role("notes").complete([Message.user("x")])


def test_validate_rejects_wall_of_text(registry):
    FakeProvider.script = [ok(text="a" * 600), ok()]
    wall = lambda t: "muro di testo" if len(t) > 500 and t.count("\n") < 5 else None  # noqa: E731
    r = registry.role("notes").complete([Message.user("x")], validate=wall)
    assert r.ok and r.text.startswith("ciao")


def test_non_retryable_returns_immediately(registry):
    FakeProvider.script = [LLMResult(error_kind=ErrorKind.BAD_REQUEST, error="modello inesistente")]
    r = registry.role("notes").complete([Message.user("x")])
    assert not r.ok and len(FakeProvider.calls) == 1


def test_missing_keys_is_human(settings, monkeypatch):
    monkeypatch.delenv("FAKE_KEY_ACCOUNT1", raising=False)
    with pytest.raises(NeedsHuman):
        reg_mod.Registry(settings).role("notes")


def test_parse_override():
    assert reg_mod.parse_model_override("deepseek") == {"provider": "deepseek"}
    assert reg_mod.parse_model_override("anthropic:claude-sonnet-5-5") == {
        "provider": "anthropic", "model": "claude-sonnet-5-5"}


def test_truncated_is_rejected_unless_allowed(registry):
    trunc = LLMResult(text="mezza risposta\n" * 10, finish_reason="length")
    FakeProvider.script = [trunc, trunc, trunc]
    r = registry.role("notes").complete([Message.user("x")])
    assert not r.ok and "troncata" in r.error
    FakeProvider.script = [trunc]
    assert registry.role("notes").complete([Message.user("x")], allow_truncated=True).ok


def test_fallback_when_all_keys_out_of_quota(settings, monkeypatch):
    """Principale (fake, 2 chiavi) in quota giornaliera → la riserva (stesso provider finto, altro modello) risponde."""
    monkeypatch.setattr(reg_mod, "_make_provider", lambda tipo, name, key, conf: FakeProvider(name, key, conf))
    monkeypatch.setattr(reg_mod.time, "sleep", lambda s: None)
    monkeypatch.setenv("FAKE_KEY_ACCOUNT1", "k1")
    monkeypatch.setenv("FAKE_KEY_ACCOUNT2", "k2")
    FakeProvider.calls = []
    reg = reg_mod.Registry(settings, CostTracker())
    role = reg.role("notes", {"riserva": {"provider": "fake", "model": "riserva-1", "thinking": False}})
    FakeProvider.script = [LLMResult(error_kind=ErrorKind.QUOTA)] * 2 + [ok(), ok()]
    r = role.complete([Message.user("x")])
    assert r.ok and r.model == "riserva-1" and role.used_fallback == "fake/riserva-1"
    r2 = role.complete([Message.user("y")])               # chiamate successive vanno dritte alla riserva
    assert r2.model == "riserva-1" and len(FakeProvider.calls) == 4



def test_exhausted_server_errors_switch_to_fallback_for_that_item_only(registry):
    server = LLMResult(error_kind=ErrorKind.SERVER, error="503")
    # blocco 1: il principale dà 503 a tutti i tentativi → risponde la riserva; blocco 2: il principale è di nuovo usato
    FakeProvider.script = [server, server, server, ok("da riserva\n" * 10), ok("da principale\n" * 10)]
    role = registry.role("notes", {"riserva": {"provider": "fake", "model": "fake-riserva", "rpm": 1000}})
    first = role.complete([Message.user("blocco 1")], item="b1")
    assert "da riserva" in first.text and first.model == "fake-riserva" and role.used_fallback
    second = role.complete([Message.user("blocco 2")], item="b2")
    assert "da principale" in second.text and second.model == "fake-1"


BAD_KEY = LLMResult(error_kind=ErrorKind.AUTH, error="400 API key not valid")
QUOTA = LLMResult(error_kind=ErrorKind.QUOTA, error="PerDay")


def _keys(monkeypatch, n):
    for i in range(1, n + 1):
        monkeypatch.setenv(f"FAKE_KEY_ACCOUNT{i}", f"k{i}")


def test_google_answers_400_to_an_invalid_key():
    from sbob.llm.errors import classify

    class E(Exception):
        def __init__(self, code, msg):
            super().__init__(msg)
            self.code = code
    assert classify(E(400, "API key not valid. Please pass a valid API key. API_KEY_INVALID")) == ErrorKind.AUTH
    assert classify(E(400, "Request contains an invalid argument")) == ErrorKind.BAD_REQUEST


def test_one_invalid_key_is_skipped_and_reported_without_its_value(registry):
    FakeProvider.script = [BAD_KEY, ok(), ok()]
    role = registry.role("notes", {"riserva": {"provider": "fake", "model": "riserva-1"}})
    assert role.complete([Message.user("x")]).model == "fake-1"                       # non la riserva: c'è un'altra chiave buona
    assert role.complete([Message.user("y")]).model == "fake-1" and FakeProvider.calls == ["k1", "k2", "k2"]
    assert len(registry.tracker.warnings) == 1 and "chiave n. 1" in registry.tracker.warnings[0]
    assert "k1" not in registry.tracker.warnings[0]


def test_all_keys_invalid_needs_human(registry):
    FakeProvider.script = [BAD_KEY, BAD_KEY]
    with pytest.raises(NeedsHuman) as e:
        registry.role("notes").complete([Message.user("x")])
    assert "Nessuna chiave valida" in str(e.value) and "FAKE_KEY" in e.value.action


def test_more_exhausted_keys_than_attempts(registry, monkeypatch):
    _keys(monkeypatch, 8)                                                             # tentativi = 3
    FakeProvider.script = [QUOTA] * 7 + [ok()]
    assert registry.role("notes").complete([Message.user("x")]).ok


def test_reserve_can_have_its_own_reserve(registry):
    FakeProvider.script = [QUOTA] * 4 + [ok()]                                        # 2 chiavi del primo, 2 del secondo
    role = registry.role("notes", {"riserva": {"provider": "fake", "model": "r1",
                                               "riserva": {"provider": "fake", "model": "r2"}}})
    assert role.complete([Message.user("x")]).model == "r2" and not role.available


def test_chain_ends(registry):
    FakeProvider.script = [QUOTA] * 4
    with pytest.raises(NeedsHuman):
        registry.role("notes", {"riserva": {"provider": "fake", "model": "r1"}}).complete([Message.user("x")])


def test_retries_and_fallback_are_logged(registry):
    """Un'attesa lunga non deve sembrare un blocco: motivo, durata e prossimo tentativo finiscono nel log."""
    said = []
    registry.tracker.log = said.append
    FakeProvider.script = [LLMResult(error_kind=ErrorKind.SERVER, error="ReadTimeout: The read operation timed out"),
                           LLMResult(error_kind=ErrorKind.RATE_LIMIT, error="429"),
                           LLMResult(error_kind=ErrorKind.OTHER, error="ReadError: [/Errno 54] reset"), ok()]
    assert registry.role("notes", {"tentativi": 5}).complete([Message.user("x")], item="lez01#2").ok
    assert len(said) == 3 and all("lez01#2" in s and "riprovo tra" in s for s in said)
    assert "nessuna risposta in tempo" in said[0] and "tentativo 2 di 5" in said[0]
    assert "troppe richieste" in said[1] and "[" not in said[2]

    said.clear()
    FakeProvider.script = [LLMResult(error_kind=ErrorKind.QUOTA, error="per day")] * 2 + [ok(), ok()]
    role = registry.role("notes", {"riserva": {"model": "fake-2"}})
    assert role.complete([Message.user("x")]).ok and role.complete([Message.user("x")]).ok
    assert [s for s in said if "quota finita" in s] == ["fake/fake-1: quota finita sulla chiave n. 1",
                                                        "fake/fake-1: quota finita sulla chiave n. 2"]
    assert len([s for s in said if "uso la riserva fake/fake-2" in s]) == 1


def test_slow_answer_is_logged_and_timed(registry, monkeypatch, tmp_path):
    import json
    said, clock = [], iter([0.0, 602.0])
    registry.tracker.log, registry.tracker.log_path = said.append, tmp_path / "costs.jsonl"
    role = registry.role("notes")
    monkeypatch.setattr(role._limiters, "get", lambda *a: type("L", (), {"acquire": lambda self: None})())
    monkeypatch.setattr(reg_mod.time, "monotonic", lambda: next(clock))
    FakeProvider.script = [ok()]
    assert role.complete([Message.user("x")]).ok
    assert "dopo 602 s" in said[0]
    assert json.loads((tmp_path / "costs.jsonl").read_text())["s"] == 602.0


def test_lite_models_do_not_hang_for_ten_minutes():
    from sbob.config import DEFAULT_MODELLI as M
    lite = [M["refiner"], M["mappa"], M["pdf_testo"], M["notes"]["riserva"]["riserva"]]
    assert all("lite" in m["model"] and m["timeout"] <= 180 for m in lite)
