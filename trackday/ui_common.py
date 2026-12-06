"""Wspólne elementy interfejsu Streamlit dla stron agentów (baza, lista modeli, wybór modelu)."""

from __future__ import annotations

import streamlit as st

from trackday.config import CLAUDE_MODELS, OLLAMA_PREFIX, Settings
from trackday.llm import list_ollama_models
from trackday.sources import load_sources
from trackday.storage.db import EventRepository
from trackday.tools.normalize import default_track_defs


@st.cache_resource
def get_repo(path: str) -> EventRepository:
    repo = EventRepository(path)
    repo.init_sources(load_sources())  # tylko przy pierwszym uruchomieniu
    repo.init_tracks(default_track_defs())
    return repo


@st.cache_data(ttl=60, show_spinner=False)
def model_options(ollama_url: str) -> dict[str, str]:
    """Modele lokalne (Ollama, darmowe) + modele Claude (płatne API)."""
    local = {f"{OLLAMA_PREFIX}{m}": f"{m} (lokalnie, za darmo)" for m in list_ollama_models(ollama_url)}
    return local | CLAUDE_MODELS


def default_model_index(model_ids: list[str], settings: Settings) -> int:
    return model_ids.index(settings.model) if settings.model in model_ids else 0
