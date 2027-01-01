"""Wczytywanie modelu lokalnego (Ollama) przed pierwszym pytaniem - bez sieci (atrapa requests)."""

from types import SimpleNamespace

import pytest
import requests
from streamlit.runtime.scriptrunner_utils.script_requests import ScriptRequests, ScriptRequestType

from trackday import ui_common
from trackday.llm import LLMError, ollama_loaded, ollama_warm_up


class Resp:
    def __init__(self, data=None, status=200, text=""):
        self._data, self.status_code, self.text = data, status, text

    def json(self):
        return self._data


def fake_ps(monkeypatch, models):
    calls = []

    def get(url, timeout):
        calls.append(url)
        return Resp({"models": models})
    monkeypatch.setattr(requests, "get", get)
    return calls


def test_loaded_model_with_enough_context(monkeypatch):
    calls = fake_ps(monkeypatch, [{"name": "qwen2.5:7b", "context_length": 16384}])
    assert ollama_loaded("qwen2.5:7b", "http://localhost:11434", 16384)
    assert calls == ["http://127.0.0.1:11434/api/ps"]  # localhost -> 127.0.0.1 (bez czekania na IPv6)


def test_model_loaded_with_smaller_context_is_not_ready(monkeypatch):
    # Ollama wczytałaby go ponownie przy pierwszym zapytaniu agenta (num_ctx 16384)
    fake_ps(monkeypatch, [{"name": "qwen2.5:7b", "context_length": 4096}])
    assert not ollama_loaded("qwen2.5:7b", num_ctx=16384)


def test_other_or_no_model_loaded(monkeypatch):
    fake_ps(monkeypatch, [{"name": "gemma4:latest"}])
    assert not ollama_loaded("qwen2.5:7b")
    assert ollama_loaded("gemma4")  # nazwa bez tagu = :latest


def test_ollama_down_means_not_loaded(monkeypatch):
    def get(url, timeout):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(requests, "get", get)
    assert not ollama_loaded("qwen2.5:7b")


def test_warm_up_sends_empty_prompt_with_agents_context(monkeypatch):
    sent = {}

    def post(url, json, timeout):
        sent.update(url=url, body=json)
        return Resp({"done": True})
    monkeypatch.setattr(requests, "post", post)
    ollama_warm_up("qwen2.5:7b", "http://localhost:11434", num_ctx=16384)
    assert sent["url"].endswith("/api/generate")
    assert sent["body"] == {"model": "qwen2.5:7b", "prompt": "", "options": {"num_ctx": 16384}}


@pytest.mark.parametrize("exc_or_status, message", [
    (requests.ConnectionError("x"), "uruchom aplikację Ollama"),
    (requests.Timeout("x"), "nie wczytał się"),
    (404, "ollama pull"),
    (500, r"Błąd Ollamy \(500\)"),
])
def test_warm_up_errors(monkeypatch, exc_or_status, message):
    def post(url, json, timeout):
        if isinstance(exc_or_status, Exception):
            raise exc_or_status
        return Resp(status=exc_or_status, text="boom")
    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(LLMError, match=message):
        ollama_warm_up("qwen2.5:7b")


@pytest.mark.parametrize("fragment_ids, expected", [
    (["f1"], ScriptRequestType.RERUN),  # odświeżenie fragmentu: prośba o przeładowanie całej strony
    ([], ScriptRequestType.CONTINUE),   # przebieg całej strony: nic, żeby nie przerwać skryptu
])
def test_app_rerun_is_requested_without_exception(monkeypatch, fragment_ids, expected):
    # st.rerun() rzuca RerunException, na którym zatrzymywał się debugger Visual Studio
    requests_ = ScriptRequests()
    ctx = SimpleNamespace(script_requests=requests_, fragment_ids_this_run=fragment_ids, query_string="",
                          page_script_hash="p", cached_message_hashes=set(), context_info=None)
    monkeypatch.setattr(ui_common, "get_script_run_ctx", lambda: ctx)
    ui_common._request_app_rerun()
    assert requests_._state == expected
    assert requests_._rerun_data.fragment_id_queue == []
