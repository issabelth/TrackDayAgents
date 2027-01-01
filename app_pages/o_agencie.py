"""O agencie: opis roli, przepływu i instrukcji każdego z czterech agentów."""

import streamlit as st

from trackday.agents.prompts import (EVENT_SCOUT_SYSTEM, NAV_ANSWER_SYSTEM, NAV_PARSE_SYSTEM, SEAT_ANSWER_SYSTEM,
                                     SEAT_PARSE_SYSTEM, WEATHER_ASSESS_SYSTEM, WEATHER_PARSE_SYSTEM)
from trackday.models import (ExtractionResult, NavigationAnswer, NavigationQuery, SeatAnswer, SeatQuery, WeatherAssessment,
                             WeatherQuery)

st.title("O agencie")
tab_scout, tab_nav, tab_weather, tab_seats = st.tabs(["Poszukiwacz Terminów", "Nawigator", "Meteorolog",
                                                       "Strażnik Miejsc"])

with tab_scout:
    st.markdown("""
**Nazwa:** Poszukiwacz Terminów (Event Scout) · **Rola:** zbieranie informacji o torowaniach ze stron organizatorów.

**Dane wejściowe:** lista źródeł (strony organizatorów / własne adresy / wklejony tekst) i data referencyjna.
**Wynik:** ustrukturyzowana lista wydarzeń (JSON) zapisana w SQLite.
**Komunikacja z modelem:** Anthropic Messages API, *structured outputs* - odpowiedź walidowana schematem Pydantic.

**Narzędzia:** `fetch_source` → `html_to_text` → `detect_injection` → `llm_extract` → `validate` → `deduplicate` → `sqlite`
""")
    with st.expander("Instrukcja systemowa agenta"):
        st.code(EVENT_SCOUT_SYSTEM, language="markdown")
    with st.expander("Schemat wyniku zwracanego przez model (JSON Schema)"):
        st.json(ExtractionResult.model_json_schema())

with tab_nav:
    st.markdown("""
**Nazwa:** Nawigator (Location Agent) · **Rola:** odległość i dojazd z miejsca użytkownika na tory oraz wybór
torowań w zasięgu dojazdu.

**Dane wejściowe:** pytanie w języku naturalnym albo formularz: miejsce startu, tor, limit km lub godzin jazdy,
zakres dat i godzina przyjazdu na tor. Bez miejsca startu agent podaje same terminy torowań z bazy (bez dojazdu).
**Wynik:** `NavigationReport` - tory z odległością drogową, czasem jazdy i godziną wyjazdu, terminy w zasięgu
(`EventRoute` - kontrakt dla Doradcy) i odpowiedź modelu (`NavigationAnswer`).

**Przepływ:** `llm_interpret` (zakres roli, skąd, tor, limit, daty, godzina) → `geocode` (Nominatim, pamięć
podręczna w SQLite) → `osrm_table` (km i czas jazdy do wszystkich torów jednym zapytaniem; szacunek, gdy OSRM nie
odpowiada) → filtr limitu i godzina wyjazdu → `events_db` (terminy Poszukiwacza na torach w zasięgu) →
`llm_answer` → `validate` (km i godziny w odpowiedzi tylko z danych).

**Nie robi:** wyszukiwania nowych terminów (Poszukiwacz Terminów), pogody (Meteorolog), miejsc i cen
(Strażnik Miejsc), rankingu i rekomendacji zakupu (Doradca) - na takie pytania odpowiada, że to poza jego rolą.
""")
    with st.expander("Instrukcja: interpretacja pytania"):
        st.code(NAV_PARSE_SYSTEM, language="markdown")
    with st.expander("Instrukcja: odpowiedź"):
        st.code(NAV_ANSWER_SYSTEM, language="markdown")
    with st.expander("Schematy wyniku modelu (JSON Schema)"):
        st.json({"NavigationQuery": NavigationQuery.model_json_schema(),
                 "NavigationAnswer": NavigationAnswer.model_json_schema()}, expanded=False)

with tab_weather:
    st.markdown("""
**Nazwa:** Meteorolog (Weather Agent) · **Rola:** ocena pogody i warunków do jazdy na torze w konkretnym terminie,
z rozbiciem na godziny (kiedy pada, kiedy tor wyschnie, do której warto zostać).

**Dane wejściowe:** pytanie w języku naturalnym albo formularz: termin z bazy lub tor i data, godziny jazdy.
**Wynik:** `WeatherReport` - dane godzinowe, okna opadów, wzorzec dnia i ocena modelu (`WeatherAssessment`).

**Przepływ:** `llm_interpret` (zakres roli, tor, daty) → `resolve_track` → Open-Meteo: prognoza (≤16 dni) /
archiwum / statystyka z 10 lat → analiza godzinowa w kodzie (model schnięcia toru) → `llm_assess` →
`validate` (zgodność godzin z danymi, limity pewności).

**Nie robi:** wyszukiwania terminów (Poszukiwacz Terminów), odległości (Nawigator), miejsc i cen (Strażnik Miejsc),
rekomendacji zakupu (Doradca) - na takie pytania odpowiada, że to poza jego rolą.
""")
    with st.expander("Instrukcja: interpretacja pytania"):
        st.code(WEATHER_PARSE_SYSTEM, language="markdown")
    with st.expander("Instrukcja: ocena warunków"):
        st.code(WEATHER_ASSESS_SYSTEM, language="markdown")
    with st.expander("Schematy wyniku modelu (JSON Schema)"):
        st.json({"WeatherQuery": WeatherQuery.model_json_schema(),
                 "WeatherAssessment": WeatherAssessment.model_json_schema()}, expanded=False)

with tab_seats:
    st.markdown("""
**Nazwa:** Strażnik Miejsc (Availability Monitor) · **Rola:** pilnowanie liczby wolnych miejsc na torowaniach
i w ich grupach oraz powiadamianie, gdy się kończą.

**Dane wejściowe:** pytanie w języku naturalnym albo formularz: termin, tor, organizator, grupa, daty, próg
powiadomienia; lista obserwowanych terminów.
**Wynik:** `SeatReport` - dostępność każdego wyboru (`SeatStatus`: termin × sesja × grupa, miejsca, cena, tempo
ubywania - kontrakt dla Doradcy), nowe powiadomienia i odpowiedź.

**Przepływ:** `llm_interpret` (zakres roli, tor, grupa, daty) → `events_db` (terminy Poszukiwacza) → `check_page`
(liczba miejsc ze strony terminu, bez modelu) → `analyze` (historia i tempo ubywania) → `alerts` (obserwowane) →
`llm_answer` (komentarz) → `validate` (zostają tylko zdania zgodne z danymi).

**Nie robi:** wyszukiwania nowych terminów (Poszukiwacz Terminów), dojazdu (Nawigator), pogody (Meteorolog),
rekomendacji zakupu (Doradca) - na takie pytania odpowiada, że to poza jego rolą.
""")
    with st.expander("Instrukcja: interpretacja pytania"):
        st.code(SEAT_PARSE_SYSTEM, language="markdown")
    with st.expander("Instrukcja: komentarz do danych"):
        st.code(SEAT_ANSWER_SYSTEM, language="markdown")
    with st.expander("Schematy wyniku modelu (JSON Schema)"):
        st.json({"SeatQuery": SeatQuery.model_json_schema(), "SeatAnswer": SeatAnswer.model_json_schema()},
                expanded=False)
