# TrackDay Agents – obrona / prezentacja

## Nawigator (nowy agent, Lab 4)

- **Dojazd na tor:** liczy kilometry i czas jazdy drogą oraz podaje, o której wyjechać.
- **Terminy w zasięgu:** pokazuje na mapie i w tabeli torowania np. do 300 km albo do 2 godzin jazdy.
- **Podział pracy:** model rozumie pytanie i pisze odpowiedź, a liczby liczy kod z danych OpenStreetMap i OSRM.
- **Kontrola odpowiedzi:** kod usuwa zdania z liczbami, których nie ma w danych.
- **Trzymanie się roli:** nie odpowiada na pytania o pogodę czy zakup, bo to zadania innych agentów.
- **Potoczne nazwy:** „Wawa” i „z Wawy” w pytaniu o dojazd oznaczają Warszawę (reguła w kodzie).

## Strażnik Miejsc (nowy agent, Lab 5)

- **Wolne miejsca:** mówi, ile miejsc zostało w terminie i w każdej grupie, oraz podaje cenę.
- **Aktualne dane:** wchodzi na strony organizatorów w chwili pytania. Gdy strona nie działa, pokazuje dane z bazy i o tym informuje.
- **Tempo ubywania:** porównuje kolejne odczyty, rysuje wykres i szacuje, kiedy termin się wyprzeda. To prosty szacunek.
- **Podział pracy:** model rozumie pytanie i pisze komentarz, a miejsca odczytuje i liczy kod.
- **Kontrola odpowiedzi:** kod usuwa zdania modelu z liczbą, datą lub ceną spoza danych.
- **Nie zgaduje:** gdy strona nie podaje liczby miejsc, pisze to wprost i cytuje opis, np. „50% or more booked”.
- **Trzymanie się roli:** pytanie o pogodę czy dojazd odrzuca i wskazuje właściwego agenta. Nie doradza zakupu.
- **Niejasne pytanie:** prosi o doprecyzowanie toru, organizatora albo daty.
- **Nazwy organizatorów:** „crmoto” i „CR Moto” to to samo; przy nieznanym organizatorze podaje listę znanych.
- **Różnica względem Poszukiwacza:** Poszukiwacz znajduje terminy, a Strażnik pilnuje miejsc w już znalezionych.
- **Testy:** 22/22 zadań dla czterech agentów z prawdziwym modelem.

## Obserwowanie terminów (Strażnik Miejsc, Lab 5)

- **Jeden termin:** przycisk „Obserwuj” w szczegółach terminu; można wybrać cały termin albo konkretne grupy, np. żółtą.
- **Wiele naraz:** w Terminach filtruję np. Tor Poznań i jednym kliknięciem obserwuję wszystkie albo zaznaczone terminy.
- **Grupowe usuwanie:** na stronie Obserwowane zaznaczam wiele terminów i usuwam je jednym kliknięciem.
- **Własny próg:** np. „powiadom, gdy miejsc jest mniej niż 3”.
- **Kiedy jest powiadomienie:** mało miejsc, wyprzedane, zwolniło się miejsce albo zmienił się opis na stronie (gdy organizator nie podaje liczby, np. CR Moto).
- **Bez powtórek:** powiadomienie pojawia się tylko przy zmianie od ostatniego sprawdzenia.
- **Sprawdza kod, nie model:** liczby pochodzą ze stron organizatorów. Sprawdzanie uruchamia użytkownik; praca w tle i e-maile to kolejny etap.
- **W kalendarzu** obserwowany termin ma ikonę oka.

## Cała aplikacja

- **Menu po lewej:** Agenci, Terminy, Do weryfikacji, Mapa, Źródła, Tory, Agent, Obserwowane / Powiadomienia; „Agenci” i „Agent” są rozwijane.
- **Filtry terminów** są nad kalendarzem i działają też na mapie.
- **Jeden wybór modelu** (Agent → Model) dla wszystkich agentów; można go zmienić dla każdego osobno.
- **Pastelowa kolorystyka:** każdy rodzaj elementu ma swój kolor (menu lawendowe, filtry błękitne, formularze miętowe, odpowiedzi agentów żółte), a termin w kalendarzu ma kolor toru. Paleta jest w jednym pliku (`.streamlit/config.toml`).
- **Pytanie albo formularz:** Nawigator, Meteorolog i Strażnik Miejsc mają przełącznik i pokazują tylko wybrany sposób.
- **Wczytywanie modelu w tle:** strona działa od razu, a przyciski włączają się, gdy model jest gotowy.

## Mapa i Tory

- **Wszystkie tory na mapie:** zielona kropka oznacza nadchodzące terminy z wolnymi miejscami, szara – pozostałe tory.
- **Szara kropka** nie zawsze znaczy „brak miejsc”: organizator może nie podawać dostępności.
- **Po najechaniu na kropkę** widać daty terminów z wolnymi miejscami.
- **Lista torów** jest widoczna w całości, alfabetycznie; kliknięcie nagłówka sortuje po dowolnej kolumnie.
- **Dodawanie toru:** formularz nad listą; współrzędne są odczytywane z linku do Map Google, a kraj to domyślnie PL.
- **Usuwanie torów:** zaznaczam jeden lub kilka i usuwam; ostatnie usunięcie można cofnąć. Terminy zostają w bazie.

## Poszukiwacz Terminów

- **Aktualizacja wybranych źródeł:** mogę odświeżyć terminy tylko jednego lub kilku organizatorów, zamiast czekać na wszystkich. Pozostałe terminy zostają bez zmian, a puste pole oznacza wszystkie aktywne źródła.
- **Sprawdzanie ze stroną:** daty, ceny i wolne miejsca od modelu są porównywane z treścią strony.
- **Drugie czytanie:** agent wykrywa pominięte terminy i czyta je ponownie.
- **Nieaktualne terminy są domyślnie ukryte.** Jeśli termin zniknął ze strony organizatora, nie widać go w kalendarzu, ale zostaje w bazie i można go pokazać filtrem.
- **Można zgłosić błędny termin.** Przycisk w szczegółach oznacza termin jako „do weryfikacji”; zgłoszenie można cofnąć, a kolejne wyszukiwania go nie kasują.
