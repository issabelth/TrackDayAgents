"""Warstwa komunikacji z modelem językowym.

Agent nie woła SDK bezpośrednio - używa interfejsu ``StructuredLLM``. Dzięki temu:
* w testach podstawiamy ``FakeLLM`` (bez kosztów i bez sieci),
* w kolejnych etapach można dodać innego dostawcę lub węzeł LangGraph.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Callable, Generic, Protocol, TypeVar

from pydantic import BaseModel

if TYPE_CHECKING:
    from trackday.tools.images import PreparedImage

T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    """Błąd wywołania modelu (komunikat po polsku, gotowy do pokazania w UI)."""


@dataclass
class LLMResult(Generic[T]):
    parsed: T
    model: str
    input_tokens: int = 0
    output_tokens: int = 0


class StructuredLLM(Protocol):
    model: str

    def extract(self, system: str, user: str, schema: type[T],
                images: list[PreparedImage] | None = None,
                max_tokens: int | None = None) -> LLMResult[T]: ...
    # max_tokens: limit długości odpowiedzi (krótkie zadania, np. interpretacja pytania)


class AnthropicLLM:
    """Claude przez oficjalne SDK ``anthropic`` + structured outputs (schemat Pydantic)."""

    def __init__(self, model: str, api_key: str | None = None, effort: str = "low"):
        import anthropic

        self._anthropic = anthropic
        self.model = model
        self.effort = effort
        # Bez api_key SDK samo szuka poświadczeń (ANTHROPIC_API_KEY, profil `ant`).
        self.client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()

    def extract(self, system: str, user: str, schema: type[T],
                images: list[PreparedImage] | None = None, max_tokens: int | None = None) -> LLMResult[T]:
        a = self._anthropic
        content: str | list[dict] = user
        if images:  # obrazy (base64) przed tekstem polecenia
            content = [{"type": "image", "source": {"type": "base64", "media_type": im.media_type,
                                                    "data": base64.standard_b64encode(im.data).decode()}}
                       for im in images] + [{"type": "text", "text": user}]
        try:
            response = self.client.messages.parse(
                model=self.model,
                max_tokens=max_tokens or 16000,
                system=system,
                messages=[{"role": "user", "content": content}],
                output_format=schema,
                output_config={"effort": self.effort},
            )
        except a.AuthenticationError as e:
            raise LLMError("Nieprawidłowy klucz API (ANTHROPIC_API_KEY).") from e
        except a.PermissionDeniedError as e:
            raise LLMError(f"Brak uprawnień do modelu {self.model}.") from e
        except a.NotFoundError as e:
            raise LLMError(f"Model {self.model} nie został znaleziony.") from e
        except a.RateLimitError as e:
            raise LLMError("Przekroczono limit zapytań do API - spróbuj za chwilę.") from e
        except a.BadRequestError as e:
            raise LLMError(f"Nieprawidłowe zapytanie do API: {e.message}") from e
        except a.APIStatusError as e:
            raise LLMError(f"Błąd API ({e.status_code}): {e.message}") from e
        except a.APIConnectionError as e:
            raise LLMError("Brak połączenia z API modelu.") from e

        if response.stop_reason == "refusal":
            raise LLMError("Model odmówił przetworzenia tej treści.")
        if response.stop_reason == "max_tokens":
            raise LLMError("Odpowiedź modelu przekroczyła limit długości (za duży fragment strony).")
        parsed = response.parsed_output
        if parsed is None:
            raise LLMError("Model nie zwrócił danych zgodnych ze schematem.")
        return LLMResult(
            parsed=parsed,
            model=response.model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )


def limit_string_lengths(schema: dict | list, max_chars: int) -> dict | list:
    """Dodaje maxLength do pól tekstowych schematu JSON (in place).

    Małe modele lokalne potrafią przy wymuszonym JSON „zapętlić się” i powtarzać to samo zdanie w jednym polu,
    aż do limitu tokenów. Ollama respektuje maxLength, więc pole zostaje ucięte, a JSON pozostaje poprawny.
    """
    if isinstance(schema, dict):
        if schema.get("type") == "string" and not {"maxLength", "enum", "const", "format"} & schema.keys():
            schema["maxLength"] = max_chars
        for v in schema.values():
            limit_string_lengths(v, max_chars)
    elif isinstance(schema, list):
        for v in schema:
            limit_string_lengths(v, max_chars)
    return schema


def _ollama_base(url: str) -> str:
    """OLLAMA_HOST bywa podany bez schematu albo jako 0.0.0.0 - normalizujemy do adresu klienta.

    'localhost' zamieniamy na 127.0.0.1: na Windows klient najpierw próbuje IPv6 (::1), na którym Ollama nie
    nasłuchuje, i każde zapytanie czeka ok. 2 s - przy kilku modelach strona ładowała się kilkanaście sekund.
    """
    url = url.strip().rstrip("/")
    if "://" not in url:
        url = "http://" + url
    scheme, rest = url.split("://", 1)
    host, sep, tail = rest.partition("/")
    name, colon, port = host.rpartition(":") if host.count(":") == 1 else (host, "", "")
    if name in ("0.0.0.0", "localhost"):
        host = "127.0.0.1" + colon + port
    return f"{scheme}://{host}{sep}{tail}"


class OllamaLLM:
    """Lokalny model przez Ollamę (darmowy, bez klucza API, dane nie opuszczają komputera).

    Używa endpointu /api/chat z parametrem ``format`` = JSON Schema - Ollama ogranicza
    generowanie do JSON zgodnego ze schematem, a wynik i tak jest walidowany Pydantic.
    """

    # Mniejsze fragmenty niż dla Claude: okno kontekstu lokalnego modelu jest ograniczone (num_ctx).
    max_chunk_chars = 15_000
    max_field_chars = 1000  # ochrona przed zapętleniem w jednym polu tekstowym

    def __init__(self, model: str, base_url: str = "http://localhost:11434", num_ctx: int = 16384,
                 timeout_s: int = 600):
        self.model = model
        self.base_url = _ollama_base(base_url)
        self.num_ctx = num_ctx
        self.timeout_s = timeout_s

    def extract(self, system: str, user: str, schema: type[T],
                images: list[PreparedImage] | None = None, max_tokens: int | None = None) -> LLMResult[T]:
        import requests
        from pydantic import ValidationError

        user_msg: dict = {"role": "user", "content": user}
        if images:
            user_msg["images"] = [base64.standard_b64encode(im.data).decode() for im in images]
        body = {
            "model": self.model,
            "stream": False,
            "think": False,  # modele z „myśleniem” (np. gemma4) - bez niego szybciej i bez zakłóceń JSON
            "format": limit_string_lengths(schema.model_json_schema(), self.max_field_chars),
            "options": {"temperature": 0, "num_ctx": self.num_ctx,
                        **({"num_predict": max_tokens} if max_tokens else {})},
            "messages": [{"role": "system", "content": system}, user_msg],
        }
        try:
            resp = requests.post(f"{self.base_url}/api/chat", json=body, timeout=self.timeout_s)
        except requests.ConnectionError as e:
            raise LLMError("Brak połączenia z Ollamą - uruchom aplikację Ollama i spróbuj ponownie.") from e
        except requests.Timeout as e:
            raise LLMError(f"Model lokalny nie odpowiedział w {self.timeout_s} s.") from e
        if resp.status_code == 404:
            raise LLMError(f"Model {self.model} nie jest pobrany w Ollamie (ollama pull {self.model}).")
        if resp.status_code >= 400:
            raise LLMError(f"Błąd Ollamy ({resp.status_code}): {resp.text[:200]}")
        data = resp.json()
        if data.get("done_reason") == "length":
            raise LLMError("Odpowiedź modelu lokalnego przekroczyła limit długości (zwiększ num_ctx).")
        try:
            parsed = schema.model_validate_json(data["message"]["content"])
        except (KeyError, ValidationError) as e:
            raise LLMError("Model lokalny nie zwrócił danych zgodnych ze schematem.") from e
        return LLMResult(parsed=parsed, model=f"ollama:{self.model}",
                         input_tokens=data.get("prompt_eval_count", 0),
                         output_tokens=data.get("eval_count", 0))


def _full_name(model: str) -> str:
    return model if ":" in model else model + ":latest"


def ollama_loaded(model: str, base_url: str = "http://localhost:11434", num_ctx: int | None = None) -> bool:
    """Czy model jest już w pamięci Ollamy (i z oknem kontekstu nie mniejszym niż num_ctx).

    Model wczytany z mniejszym num_ctx Ollama wczytałaby ponownie przy pierwszym zapytaniu agenta.
    """
    import requests

    try:
        running = requests.get(f"{_ollama_base(base_url)}/api/ps", timeout=2).json().get("models", [])
    except (requests.RequestException, ValueError):
        return False
    for m in running:
        if _full_name(m.get("name") or m.get("model") or "") == _full_name(model):
            ctx = m.get("context_length")
            return num_ctx is None or not ctx or ctx >= num_ctx
    return False


def ollama_warm_up(model: str, base_url: str = "http://localhost:11434", num_ctx: int = 16384,
                   timeout_s: int = 600) -> None:
    """Wczytuje model do pamięci (puste zapytanie) z tym samym num_ctx, którego używają agenci."""
    import requests

    try:
        resp = requests.post(f"{_ollama_base(base_url)}/api/generate", timeout=timeout_s,
                             json={"model": model, "prompt": "", "options": {"num_ctx": num_ctx}})
    except requests.ConnectionError as e:
        raise LLMError("Brak połączenia z Ollamą - uruchom aplikację Ollama.") from e
    except requests.Timeout as e:
        raise LLMError(f"Model nie wczytał się w {timeout_s} s.") from e
    if resp.status_code == 404:
        raise LLMError(f"Model {model} nie jest pobrany w Ollamie (ollama pull {model}).")
    if resp.status_code >= 400:
        raise LLMError(f"Błąd Ollamy ({resp.status_code}): {resp.text[:200]}")


def list_ollama_models(base_url: str = "http://localhost:11434") -> list[str]:
    """Nazwy pobranych modeli czatu w Ollamie (bez modeli embeddingowych). Pusta lista, gdy Ollama nie działa."""
    import requests

    try:
        tags = requests.get(f"{_ollama_base(base_url)}/api/tags", timeout=3).json()
    except (requests.RequestException, ValueError):
        return []
    names = [m["name"] for m in tags.get("models", [])]
    return [n for n in names if not any(x in n.lower() for x in ("embed", "bge-", "bge:", "nomic"))]


@lru_cache(maxsize=64)
def ollama_supports_vision(model: str, base_url: str = "http://localhost:11434") -> bool:
    """Czy lokalny model czyta obrazy (Ollama zgłasza wtedy możliwość 'vision')."""
    import requests

    try:
        info = requests.post(f"{_ollama_base(base_url)}/api/show", json={"model": model}, timeout=5).json()
    except (requests.RequestException, ValueError):
        return False
    return "vision" in (info.get("capabilities") or [])


def supports_vision(model_id: str, ollama_url: str = "http://localhost:11434") -> bool:
    """Modele Claude czytają obrazy; modele lokalne - tylko te z możliwością 'vision' (np. gemma3, llava)."""
    from trackday.config import OLLAMA_PREFIX

    if model_id.startswith(OLLAMA_PREFIX):
        return ollama_supports_vision(model_id.removeprefix(OLLAMA_PREFIX), ollama_url)
    return True


def create_llm(model_id: str, settings, api_key: str | None = None) -> StructuredLLM:
    """Tworzy klienta modelu na podstawie identyfikatora: 'ollama:<nazwa>' albo model Claude."""
    from trackday.config import OLLAMA_PREFIX

    if model_id.startswith(OLLAMA_PREFIX):
        return OllamaLLM(model_id.removeprefix(OLLAMA_PREFIX), base_url=settings.ollama_url,
                         num_ctx=settings.ollama_num_ctx)
    return AnthropicLLM(model=model_id, api_key=api_key or settings.api_key, effort=settings.effort)


def is_local(model_id: str) -> bool:
    from trackday.config import OLLAMA_PREFIX

    return model_id.startswith(OLLAMA_PREFIX)


class FakeLLM:
    """Atrapa modelu do testów: zwraca odpowiedź z podanej funkcji."""

    def __init__(self, responder: Callable[[str, str], BaseModel], model: str = "fake-llm"):
        self.responder = responder
        self.model = model
        self.calls: list[tuple[str, str]] = []
        self.images: list[list] = []

    def extract(self, system: str, user: str, schema: type[T],
                images: list[PreparedImage] | None = None, max_tokens: int | None = None) -> LLMResult[T]:
        self.calls.append((system, user))
        self.images.append(list(images or []))
        out = self.responder(system, user)
        return LLMResult(parsed=schema.model_validate(out.model_dump()), model=self.model)
