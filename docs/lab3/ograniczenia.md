# Lab 3 – problemy i ograniczenia

Materiał do sekcji „Problemy i ograniczenia” sprawozdania z Lab 3. Model: `ollama:qwen2.5:7b` (lokalny).

## Meteorolog (Agent 3)

### Błędne odrzucenie pytania o miesiąc (znany błąd – niepoprawiony)

- **Pytanie:** „czy w maju na poznaniu jest szansa na dobrą pogodę?”
- **Odpowiedź agenta:** „Pytanie dotyczy przyszłych dat, ale nie podano konkretnego toru i daty. To poza rolą
  Meteorologa. Jestem Meteorologiem - oceniam tylko pogodę i warunki do jazdy na torze.”
- **Oczekiwane:** pytanie dotyczy Toru Poznań w maju, więc mieści się w roli Meteorologa. Agent powinien rozpoznać
  tor i miesiąc i podać statystykę z lat ubiegłych (maj jest poza zasięgiem prognozy 16-dniowej).
- **Możliwe przyczyny:** model interpretujący pytanie oznaczył je jako „poza zakresem” zamiast „w zakresie
  z brakującymi danymi”. Do tego doszły potoczna nazwa toru („na poznaniu” zamiast „Tor Poznań”) i termin podany
  jako sam miesiąc, bez dnia. Agent sprawdza też najwyżej 4 dni (dłuższy zakres skraca z ostrzeżeniem),
  więc nawet po poprawnym rozpoznaniu dałby statystykę dla pierwszych dni maja, a nie dla całego miesiąca. Odpowiedź jest dodatkowo wewnętrznie sprzeczna:
  model sam pisze, że brakuje toru i daty (powinien o nie dopytać), a jednocześnie uznaje pytanie za spoza roli.
- **Status:** błąd opisany, świadomie niepoprawiany w Lab 3.

### Słabości modelu zauważone w testach (`docs/lab3/wyniki_testow_lab3_*.md`)

- W podsumowaniach model opisuje pogodę niezgodnie z danymi, np. „prawie bezchmurnie” przy zachmurzeniu 90% (S4).
- Przedziały czasu się nakładają (S3), a ocena dnia bywa surowsza niż wynik obliczeń (S2: „ryzykowne” zamiast
  „dobre z zastrzeżeniami”).
- Przy statystyce model myli wskaźniki, np. pisze 20%, gdy dane mówią 27% dni z deszczem.
- Wskazówki są ogólne i powtarzalne.
- Archiwum ERA5 praktycznie nie rejestruje burz (odsetek dni z burzą wychodzi 0%).
