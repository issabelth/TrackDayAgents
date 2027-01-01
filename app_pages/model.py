"""Model: wybór modelu językowego, klucz API i data referencyjna - wspólne dla agentów."""

import streamlit as st

from trackday.config import get_settings
from trackday.llm import is_local
from trackday.ui_common import (AGENT_NAMES, SAME_MODEL, agent_settings, init_agent_settings, model_loading_notice,
                                model_options, model_ready)

settings = get_settings()
models = model_options(settings.ollama_url)
model_ids = list(models)
init_agent_settings(settings)

st.title("Model")
st.caption("Ustawienia obowiązują wszystkich agentów do zamknięcia karty przeglądarki.")
with st.container(border=True):
    st.selectbox("Model językowy", model_ids, format_func=models.get, key="cfg_model", persist_state="session",
                 help="Modele lokalne działają przez Ollamę: bez klucza i bez opłat. "
                      "Modele Claude wymagają klucza API (płatne za tokeny).")
    if not any(is_local(m) for m in model_ids):
        st.caption("Nie wykryto Ollamy - uruchom aplikację Ollama, by używać modeli lokalnych.")
    if not settings.api_key:
        st.text_input("ANTHROPIC_API_KEY (tylko dla modeli Claude)", type="password", key="cfg_api_key",
                      persist_state="session",
                      help="Klucz nie jest zapisywany na dysku. Najlepiej ustaw go w pliku .env.")
    st.date_input("Data referencyjna („dziś”)", key="cfg_ref_date", format="DD.MM.YYYY", persist_state="session",
                  help="Względem niej agenci uzupełniają rok i rozumieją „jutro”, „w sobotę” czy „w czerwcu”.")
with st.expander("Inny model dla wybranego agenta"):
    for agent, name in AGENT_NAMES.items():
        st.selectbox(name, [SAME_MODEL] + model_ids, format_func=lambda m: models.get(m, m),
                     key=f"cfg_model_{agent}", persist_state="session")

for model in dict.fromkeys(agent_settings(a, settings).model for a in AGENT_NAMES):
    if model_ready(model, settings):
        st.success(f"Gotowy do pracy: {models.get(model, model)}", icon=":material/check_circle:")
    else:
        model_loading_notice(model, settings)
