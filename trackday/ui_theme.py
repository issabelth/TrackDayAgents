"""Pastelowe tła elementów, których nie da się pokolorować samym motywem (.streamlit/config.toml).

Każdy rodzaj elementu ma swój kolor: filtry - niebieski, formularze - zielony, odpowiedź agenta - żółty,
kafelki z liczbami - na zmianę, weekendy w kalendarzu - różowy, a wpisy w kalendarzu - kolor toru.
"""

from __future__ import annotations

import streamlit as st

from trackday.views import TRACK_COLORS

METRIC_COLORS = ["violet", "green", "orange", "blue", "red"]


def _panel(selector: str, color: str) -> str:
    return (f"{selector} {{background: {st.get_option(f'theme.{color}BackgroundColor')}; "
            f"border-color: {st.get_option(f'theme.{color}Color')};}}")


def theme_css() -> str:
    main = '[data-testid="stMain"]'
    rules = [
        _panel(".st-key-filters", "blue"),
        _panel('[data-testid="stForm"]', "green"),
        _panel('[class*="st-key-answer_"]', "yellow"),
        '[data-testid="stMetric"] {border: 1px solid; border-radius: 0.5rem; padding: 0.6rem 0.9rem;}',
        f'{main} [data-testid="stExpander"] details {{background: #ffffff;}}',
        _panel(f'{main} [data-testid="stExpander"] summary', "violet"),
        # podpisy i odznaki w podpisach: domyślnie mocno wyblakłe, na pastelach słabo czytelne
        '[data-testid="stCaptionContainer"] {opacity: 1;}',
        f'[data-testid="stCaptionContainer"] p {{color: {st.get_option("theme.grayTextColor")};}}',
        # kalendarz: dni robocze białe, weekendy różowe, dni sąsiednich miesięcy szare, dziś - żółte;
        # weekendy i szare jaśniejsze niż paleta, żeby wpisy (czerwone, szare) odcinały się od tła
        '[class*="st-key-cell_work_"] {background: #ffffff;}',
        '[class*="st-key-cell_weekend_"] {background: #fef2f4; border-color: #f0cdd3;}',
        '[class*="st-key-cell_other_"] {background: #f2f1f6; border-color: #dddbe6;}',
        _panel('[class*="st-key-cell_today_"]', "yellow"),
    ]
    n = len(METRIC_COLORS)
    for i, color in enumerate(METRIC_COLORS, start=1):  # kafelki w kolumnach albo w poziomym kontenerze
        nth = f":nth-child({n}n+{i})"
        rules.append(_panel(f'[data-testid="stColumn"]{nth} [data-testid="stMetric"], '
                            f'[data-testid="stElementContainer"]{nth} > [data-testid="stMetric"]', color))
    for color in TRACK_COLORS:  # wpis w kalendarzu: tło i pasek po lewej w kolorze toru
        rules.append(_panel(f'[class*="st-key-cal_"][class*="_track-{color}"] button', color))
    rules.append('[class*="st-key-cal_"][class*="_track-"] button '
                 '{border-style: solid; border-width: 1px 1px 1px 4px; padding: 0.15rem 0.4rem;}')
    return "<style>\n" + "\n".join(rules) + "\n</style>"
