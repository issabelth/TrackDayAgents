"""Raport z ostatniego uruchomienia Poszukiwacza Terminów."""

import pandas as pd
import streamlit as st

from trackday.config import get_settings
from trackday.models import ScoutReport
from trackday.ui_common import get_repo

repo = get_repo(str(get_settings().db_path))
report: ScoutReport | None = st.session_state.get("report") or repo.last_run()

st.title("Raport agenta")
st.caption("Ostatnie wyszukiwanie Poszukiwacza Terminów. Kroki Nawigatora i Meteorologa są pod ich odpowiedziami.")
if report is None:
    st.info("Agent nie był jeszcze uruchamiany.")
else:
    st.write(f"Przebieg **{report.run_id}** · model `{report.model}` · data referencyjna {report.reference_date} · "
             f"tokeny: {report.input_tokens} wej. / {report.output_tokens} wyj. · "
             f"usunięte duplikaty: {report.duplicates_removed}")
    if report.sources:
        st.dataframe(pd.DataFrame([{
            "Źródło": s.source_name, "OK": "✅" if s.ok else "❌", "Błąd": s.error or "",
            "Podstrony": s.detail_pages, "Fragmenty": s.chunks, "Wyodrębnione": s.raw_events, "Poprawne": s.valid_events,
            "Odrzucone": s.rejected_events, "Podejrzana treść": "⚠️" if s.suspicious_content else "",
        } for s in report.sources]), hide_index=True, width="stretch")
    for w in report.warnings:
        st.warning(w)
    with st.expander("Ślad działania agenta (kroki i narzędzia)"):
        for step in report.steps:
            st.write(("✅ " if step.ok else "⚠️ ") + f"`{step.timestamp:%H:%M:%S}` **{step.tool}** - {step.detail}")
