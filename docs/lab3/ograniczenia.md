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

### Pytanie o miniony dzień odrzucone jako „poza zakresem” (znany błąd – niepoprawiony)

- **Pytanie:** „Jaka była pogoda na Torze Poznań 19 czerwca 2026?” (data referencyjna 06.12.2026)
- **Odpowiedź agenta:** „Pytanie dotyczy historycznej pogody, a nie bieżących warunków do jazdy na torze. Jestem
  Meteorologiem - oceniam tylko pogodę i warunki do jazdy na torze.”
- **Oczekiwane:** analiza godzinowa z danych historycznych (archiwum ERA5) – agent ma tę funkcję i działa, gdy tor
  i datę wybierze się w formularzu (wynik: suchy, upalny poranek, deszcz od 16:00).
- **Możliwa przyczyna:** model utożsamia rolę „ocena warunków do jazdy” z przyszłymi terminami; prompt wymienia
  dane historyczne tylko w drugim kroku (ocena), a nie w kroku interpretacji pytania.

### Błędnie odczytany miesiąc w dacie (znany błąd – niepoprawiony)

- **Pytanie:** „Czy 19.06.2026 na Torze Poznań dało się jeździć na sucho?”
- **Wynik:** model zwrócił datę 2026-12-19 zamiast 2026-06-19. Agent pobrał więc prognozę na 19 grudnia (mróz,
  sucho), a model w podsumowaniu nadal pisał o „19.06.2026” – odpowiedź wygląda wiarygodnie, ale dotyczy innego dnia.
- **Możliwa przyczyna:** model przepisuje datę z podanego w prompcie kalendarza najbliższych dni (grudzień)
  i „dopasowuje” do niego dzień miesiąca. Kod nie sprawdza, czy data z modelu zgadza się z datą zapisaną cyframi
  w pytaniu. Ostrzeżeniem dla użytkownika jest tylko nagłówek wyniku (data i „prognoza godzinowa”).

### Słabości modelu zauważone w testach (`docs/lab3/wyniki_testow_lab3_*.md`)

- W podsumowaniach model opisuje pogodę niezgodnie z danymi, np. „prawie bezchmurnie” przy zachmurzeniu 90% (S4).
- Przedziały czasu się nakładają (S3), a ocena dnia bywa surowsza niż wynik obliczeń (S2: „ryzykowne” zamiast
  „dobre z zastrzeżeniami”).
- Przy statystyce model myli wskaźniki, np. pisze 20%, gdy dane mówią 27% dni z deszczem.
- W dniu przelotnych opadów (S3) model podał „spakuj się do 10:00” i „najlepiej 17:00-18:00” – formalnie zgodne
  z danymi, ale mylące przy ocenie „nie opłaca się”.
- Odmowa bywa niezgrabna: na zadanie Poszukiwacza (M3) model zwrócił samo „Wyszukiwanie terminów torowań” jako
  powód, bez nazwy właściwego agenta.
- Gdy pytanie nie zawiera terminu (M6), model nadal wpisuje datę „jutro” – poprawny wynik zapewnia dopiero
  zabezpieczenie w kodzie (data jest odrzucana, agent prosi o doprecyzowanie).
- Wskazówki są ogólne i powtarzalne.
- Archiwum ERA5 praktycznie nie rejestruje burz (odsetek dni z burzą wychodzi 0%).
