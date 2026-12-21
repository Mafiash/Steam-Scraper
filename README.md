# Steam Scraper

Mini-hurtownia danych o grach ze Steam, w której kod ETL pisze model językowy (Google
Gemini). Aplikacja przyjmuje ten sam zbiór danych w trzech formatach (CSV, JSON, XLSX),
wykrywa format, zleca modelowi napisanie kodu mapującego dane na wspólny schemat gwiazdy,
uruchamia ten kod i zapisuje wynik w bazie SQLite. Na załadowanych danych działają
dashboard, konsola SQL oraz chatbot, który odpowiada na pytania i poleca gry.

**Pytanie badawcze:** jak dobrze LLM radzi sobie z automatycznym generowaniem kodu ETL dla
tych samych danych zapisanych w różnych formatach?

## Spis treści

1. [Zespół](#zespół)
2. [Najważniejsze funkcje](#najważniejsze-funkcje)
3. [Uruchomienie](#uruchomienie)
4. [Jak korzystać z programu](#jak-korzystać-z-programu)
5. [Architektura](#architektura)
6. [Model danych](#model-danych)
7. [Jak działa generowanie ETL](#jak-działa-generowanie-etl)
8. [Asystent (chatbot)](#asystent-chatbot)
9. [Dane wejściowe](#dane-wejściowe)
10. [Ewaluacja](#ewaluacja)
11. [Testy automatyczne](#testy-automatyczne)
12. [Konfiguracja](#konfiguracja)
13. [API](#api)
14. [Ograniczenia i dalszy rozwój](#ograniczenia-i-dalszy-rozwój)

## Zespół

| Osoba | Zakres prac |
|---|---|
| Olivier Trela | Skrypty automatyzujące proces ETL |
| Mateusz Smuda | Chatbot rekomendujący gry |
| Krzysztof Czerwonka | Interfejs użytkownika i dostęp do danych |
| Bartosz Matyjaszewski | Zebranie danych testowych, walidacja wyników, testy programu z użyciem Ollamy na innych promptach |

## Najważniejsze funkcje

- **Automatyczny ETL:** wykrywanie formatu pliku, generowanie kodu przez Gemini,
  uruchomienie w osobnym procesie i do 3 prób z samodzielnym poprawianiem błędów.
- **Hurtownia w schemacie gwiazdy** z historią importów: jeden wiersz faktów na grę na
  dzień. Ponowny import tego samego dnia aktualizuje dane, zamiast je powielać.
- **Dashboard:** wskaźniki, wykresy, tabela gier i reguły wspomagania decyzji cenowych.
- **Konsola SQL** tylko do odczytu, z przykładami i eksportem do CSV.
- **Asystent:** chatbot po polsku i angielsku, który poleca gry, liczy statystyki i sam
  wykonuje zapytania do bazy. Rozmowę można zapisać jako PNG.
- **Porównanie formatów:** statystyki, jak model poradził sobie z CSV, JSON i XLSX.

## Uruchomienie

### 1. Klucz API

Potrzebny jest klucz Gemini, dostępny za darmo na
[aistudio.google.com](https://aistudio.google.com/apikey). Skopiuj `.env.example` do pliku
`.env` w głównym katalogu projektu i wpisz klucz w `GEMINI_API_KEY`. Klucz można też wkleić
już w działającej aplikacji, pod przyciskiem **Settings**.

### 2. Start

| System | Sposób |
|---|---|
| Windows | Dwuklik na [start.bat](start.bat). Używa Dockera, a jeśli go nie ma, uruchamia [start-local.bat](start-local.bat). |
| Windows bez Dockera | Dwuklik na [start-local.bat](start-local.bat). Wymaga [Pythona 3.10+](https://www.python.org/downloads/) (z opcją "Add python.exe to PATH") i [Node.js LTS](https://nodejs.org/). |
| Mac / Linux | `./start.sh` (wymaga [Docker Desktop](https://www.docker.com/products/docker-desktop/)) |
| Dowolny z Dockerem | `docker compose up --build` |

Pierwsze uruchomienie trwa kilka minut (instalacja pakietów, budowanie interfejsu), kolejne
kilka sekund. Aplikacja działa pod adresem **http://localhost:8000**; skrypty same otwierają
przeglądarkę.

`start-local.bat` tworzy środowisko `.venv`, instaluje `requirements.txt`, buduje interfejs
i uruchamia serwer. Zamknięcie okna konsoli zatrzymuje aplikację. W wersji z Dockerem
zatrzymuje ją `docker compose down`.

### Tryb deweloperski (dwa procesy)

```powershell
# terminal 1 - backend
cd backend
python -m venv .venv
.venv\Scripts\activate
pip install -r ../requirements.txt
uvicorn app.main:app --reload --port 8000

# terminal 2 - frontend (http://localhost:5173)
cd frontend
npm install
npm run dev
```

Serwer Vite przekazuje zapytania `/api` do backendu na porcie 8000.

## Jak korzystać z programu

Szczegółowa instrukcja, wraz z rozwiązywaniem problemów, jest w [USAGE.md](USAGE.md).
W skrócie:

1. **Pobierz dane** z
   [Kaggle: Steam Games Dataset](https://www.kaggle.com/datasets/fronkongames/steam-games-dataset)
   (`games.csv` i `games.json`).
2. **Upload:** przeciągnij plik i kliknij **Generate & run ETL**.
3. **ETL run:** obserwuj postęp. Po zakończeniu widać liczbę zapisanych wierszy, mapowanie
   kolumn, wygenerowany kod i dziennik prób.
4. **Dashboard:** przeglądaj wskaźniki, wykresy i tabelę gier. Kliknięcie wiersza pokazuje
   historię ceny.
5. **Warehouse:** zobacz schemat bazy z liczbą wierszy i uruchamiaj zapytania SQL.
6. **Assistant:** pytaj o dane lub poproś o polecenie gry, np. "Lubię Wiedźmina 3 i fantasy,
   budżet 100 dolarów, gram na Windowsie".
7. **Clear database** (na stronie Dashboard) usuwa zaimportowane dane.

Import **tego samego pliku innego dnia** dodaje nowy wiersz faktów dla każdej gry, bo
hurtownia przechowuje historię cen. Aby zacząć od nowa, najpierw użyj **Clear database**.

## Architektura

```mermaid
flowchart LR
    plik["Plik CSV / JSON / XLSX"] --> wykrywanie["Wykrycie formatu<br/>i próbka wierszy"]
    wykrywanie --> gemini["Gemini<br/>generuje run_etl()"]
    gemini --> proces["Osobny proces<br/>limit 240 s"]
    proces -- "błąd: do 3 prób" --> gemini
    proces --> czyszczenie["Normalizacja dat,<br/>usunięcie niekompletnych gier"]
    czyszczenie --> baza[("SQLite<br/>schemat gwiazdy")]
    baza --> ui["Dashboard / Warehouse"]
    baza --> asystent["Asystent"]
```

| Warstwa | Technologie |
|---|---|
| Backend | Python, FastAPI, pandas, SQLite |
| Frontend | React, TypeScript, Vite, Recharts |
| Model językowy | Google Gemini API (`gemini-3.5-flash-lite`) |
| Uruchamianie | Docker lub skrypty `.bat` |

```
backend/app/
  main.py               API i obsługa zadań ETL
  format_detector.py    wykrywanie formatu pliku
  data_loader.py        wczytywanie CSV / JSON / XLSX, naprawa nagłówka CSV
  llm_etl_generator.py  prompt i komunikacja z Gemini
  etl_runner.py         uruchamianie wygenerowanego kodu, ponawianie prób
  db.py                 schemat bazy, migracje, czyszczenie danych
  analytics_queries.py  zapytania dla dashboardu
  sql_console.py        konsola SQL tylko do odczytu
  pipeline_stats.py     porównanie formatów
  quota_guard.py        dzienne limity wywołań modelu
  api_key_store.py      klucz API ustawiany w aplikacji
  chatbot/              asystent: agent.py (rozmowa), tools.py (narzędzia)
backend/tests/          testy automatyczne
frontend/src/           interfejs użytkownika
```

## Model danych

Schemat gwiazdy w SQLite, zdefiniowany w [backend/app/db.py](backend/app/db.py).

```mermaid
erDiagram
    dim_game ||--o{ fact_game : game_sk
    dim_date ||--o{ fact_game : date_sk
    dim_platform ||--o{ fact_game : platform_sk
    dim_game ||--o{ bridge_game_genre : game_sk
    dim_genre ||--o{ bridge_game_genre : genre_sk

    dim_game {
        INTEGER game_sk PK
        VARCHAR app_id UK
        VARCHAR game_name
        INT required_age
        DATE release_date
        VARCHAR estimated_owners
        INT owners_min
        INT owners_max
    }
    dim_date {
        INT date_sk PK
        DATE full_date
        INT year
        INT month
        INT quarter
    }
    dim_platform {
        INTEGER platform_sk PK
        BOOLEAN supports_windows
        BOOLEAN supports_mac
        BOOLEAN supports_linux
        VARCHAR platform_combo
    }
    dim_genre {
        INTEGER genre_sk PK
        VARCHAR genre_name UK
    }
    bridge_game_genre {
        INT game_sk PK, FK
        INT genre_sk PK, FK
    }
    fact_game {
        INTEGER fact_sk PK
        INT game_sk FK
        INT date_sk FK
        INT platform_sk FK
        DECIMAL price_usd
        INT discount_pct
        INT peak_ccu
        INT positive_reviews
        INT negative_reviews
        INT average_playtime_mins
    }
```

| Tabela | Jeden wiersz to | Po `games.csv` | Po `games.json` |
|---|---|---|---|
| `dim_game` | gra | 117 432 | 130 530 |
| `dim_genre` | gatunek | 33 | 33 |
| `bridge_game_genre` | para gra + gatunek | 338 583 | 376 325 |
| `fact_game` | gra w danym dniu importu | 117 432 | 130 530 |
| `dim_platform` | kombinacja Windows / Mac / Linux | 8 | 8 |
| `dim_date` | dzień (2015-2030) | 5 844 | 5 844 |

`dim_date` i `dim_platform` to stałe tabele słownikowe. Wypełnia je aplikacja przy starcie,
a wygenerowany kod może je tylko odczytywać. **Clear database** ich nie usuwa.

Powielaniu danych zapobiega unikalny klucz `(game_sk, date_sk, platform_sk)` w `fact_game`,
którego kolumny nie mogą być puste.

## Jak działa generowanie ETL

1. **Wczytanie pliku.** Aplikacja rozpoznaje format i ładuje dane do pandas. Plik `games.csv`
   ma błąd w nagłówku (sklejone nazwy `Discount` i `DLC count`), który przesuwałby kolumny,
   dlatego jest naprawiany przy wczytywaniu.
2. **Prompt.** Do Gemini trafia format pliku, schemat bazy (DDL), zasady mapowania i mała
   próbka danych (3-30 wierszy, zwykle do ok. 6000 znaków), a nie cały plik.
3. **Wygenerowany kod.** Model zwraca funkcję `run_etl(df, conn)`.
4. **Uruchomienie.** Kod działa w osobnym procesie z limitem 240 s i może importować tylko
   wybrane biblioteki. Ogranicza to przypadkowe nadużycia, ale nie jest pełnym
   zabezpieczeniem przed celowo złośliwym kodem.
5. **Poprawki.** Przy błędzie zmiany są wycofywane, a treść błędu wraca do modelu (do 3 prób).
   Po przekroczeniu czasu model dostaje inną wskazówkę: ma zmienić podejście na operacje
   zbiorcze, a nie szukać błędu w kodzie.
6. **Kontrola.** Import, który zmienił tabele słownikowe, jest odrzucany.
7. **Czyszczenie.** Daty premier są zamieniane na format RRRR-MM-DD, a gry bez wymaganych
   danych (w tym zbiorze: bez gatunku) są usuwane. Gdyby reguła miała usunąć wszystkie
   wiersze, czyszczenie jest pomijane.

Gdy model jest przeciążony, aplikacja ponawia zapytanie po 5, 15 i 30 sekundach, a potem
przełącza się na model zapasowy. Dzienne limity wywołań chronią przed zużyciem puli API.

## Asystent (chatbot)

Asystent korzysta z techniki *function calling*: Gemini rozumie pytanie i wybiera narzędzie,
kod aplikacji wykonuje je na bazie, a model opisuje wynik.

| Narzędzie | Zastosowanie |
|---|---|
| `recommend_games` | polecanie gier |
| `search_games`, `get_game_details` | wyszukiwanie i szczegóły gry |
| `aggregate_stats` | statystyki według gatunku, roku, platformy, ceny lub wieku |
| `get_database_overview`, `list_genres` | przegląd danych |
| `run_sql` | własne zapytanie SQL modelu, gdy inne narzędzia nie wystarczą |

**Jak powstaje rekomendacja:**

1. Jeśli asystent wie za mało, pyta o ulubione gry, gatunki, budżet i platformę.
2. Kod filtruje bazę (cena, platforma, gatunki, min. 20 recenzji).
3. Kod ocenia gry: 50% podobieństwo gatunków, 35% jakość recenzji, 15% popularność. Bez
   podanej ulubionej gry: 65% recenzje i 35% popularność. Jakość recenzji to dolna granica
   przedziału Wilsona, więc 95% z 10 000 opinii wygrywa ze 100% z 3 opinii.
4. Gemini ocenia 30 najlepszych gier i zostawia te, które naprawdę pasują stylem, klimatem
   i rozgrywką. Same gatunki nie wystarczają: Wiedźmin 3 i Persona 5 mają w danych tylko "RPG".
5. Gemini proponuje też gry z własnej wiedzy, a kod sprawdza każdą w bazie: czy istnieje,
   mieści się w budżecie, działa na platformie i ma co najmniej 70% pozytywnych recenzji.
6. Odpowiedź zawiera dwie listy: na podstawie danych oraz propozycje Gemini sprawdzone w bazie.

Ceny, recenzje i linki zawsze pochodzą z bazy. Pod każdą odpowiedzią można rozwinąć listę
wykonanych akcji z tabelami wyników, powodami odrzucenia gier i zapytaniem SQL, jeśli
napisał je model. Asystent łączy się z bazą **tylko do odczytu**, więc nie może nic zmienić
ani usunąć.

## Dane wejściowe

Zbiór [Steam Games Dataset](https://www.kaggle.com/datasets/fronkongames/steam-games-dataset)
z serwisu Kaggle:

| Plik | Rozmiar | Liczba gier | Bez gatunku (usuwane) |
|---|---|---|---|
| `games.csv` | ok. 400 MB | 125 855 | 8 423 |
| `games.json` | ok. 930 MB | 138 964 | 8 434 |

Wszystkie gry z CSV są też w JSON, który zawiera dodatkowo 13 109 gier. Plik XLSX trzeba
przygotować samodzielnie, np. eksportując dane przez `pandas.DataFrame.to_excel()`.

Pliki danych, baza, wygenerowany kod (`backend/generated_etl/`) i klucze API nie trafiają do
repozytorium.

## Ewaluacja

### 1. Porównanie formatów

**Metoda.** Wylosowaliśmy 5000 gier obecnych w obu plikach i zapisaliśmy je jako CSV
(z oryginalnym błędem nagłówka), JSON i XLSX. Każdy format przeszedł 3 niezależne importy do
pustej bazy, za każdym razem z nowo wygenerowanym kodem (`gemini-3.5-flash-lite`). Wynik
porównaliśmy z plikiem źródłowym JSON: 14 pól każdej gry, w tym nazwę, cenę, recenzje, datę
premiery, platformy i gatunki. 335 gier nie miało gatunku, więc oczekiwany wynik to 4665 gier.

| | CSV | JSON | XLSX |
|---|---|---|---|
| Udane importy | 3 / 3 | 3 / 3 | 3 / 3 |
| Średnia liczba prób | 1,0 | 1,33 | 1,0 |
| Załadowane gry (oczekiwane 4665) | 4665 | 4665 | 4665 |
| Gry z różnicą względem JSON | 2 | 0 | 2 |
| Czas wykonania kodu | 5,2-6,1 s | 4,5-6,5 s | 4,8-5,9 s |
| Czas całego importu | 12,6-14,6 s | 14,1-31,2 s | 18,0-28,4 s |

- Dwie różnice w CSV i XLSX to nazwy gier, w których sam plik `games.csv` nie ma cudzysłowów
  obecnych w JSON. Nie są to błędy wygenerowanego kodu.
- Jedyna nieudana próba dotyczyła JSON: kod sprawdzał, czy wartość jest pusta, na polu
  będącym listą (`The truth value of an array ... is ambiguous`). Model poprawił go w
  drugiej próbie.

### 2. Pełny zbiór danych

| | CSV | JSON |
|---|---|---|
| Importy zakończone generowaniem kodu | 3 | 5 |
| Udane | 3 | 5 |
| Wymagające drugiej próby | 0 | 1 (niedozwolony import `sqlite3`) |
| Gry w bazie | 117 432 | 130 530 |

Dodatkowo 4 importy przerwało API Gemini, zanim powstał kod (3 razy przeciążenie modelu,
raz limit zapytań). Po ostatnim imporcie JSON porównaliśmy wszystkie 130 530 gier z plikiem
źródłowym w 12 polach (m.in. nazwa, cena, rabat, recenzje, czas gry, platformy) i nie
znaleźliśmy żadnej różnicy.

### 3. Dobór modelu

| Model | Wynik |
|---|---|
| Llama 3.1 (lokalnie, Ollama) | Testowana z innymi promptami. Nie dawała działającego rozwiązania, dlatego z niej zrezygnowaliśmy. |
| Gemini 3.6 Flash (API) | Często niedostępny z powodu przeciążenia (błąd 503), co przerywało importy. |
| **Gemini 3.5 Flash-Lite (API)** | **Wybrany.** Wszystkie 9 importów z porównania formatów zakończyło się sukcesem. |

Gemini przez API sprawdziło się lepiej niż model lokalny. Testy z Llamą miały charakter
jakościowy: nie zapisywaliśmy ich liczbowych wyników, więc nie są bezpośrednio porównywalne
z tabelami powyżej.

### 4. Asystent

Rekomendacje sprawdzaliśmy ręcznie na prawdziwych rozmowach i poprawialiśmy znalezione
problemy:

| Problem | Rozwiązanie | Wynik po zmianie |
|---|---|---|
| Dla Wiedźmina 3 polecana była Persona 5, bo obie gry mają tylko gatunek "RPG" | Gemini ocenia 30 najlepszych gier z rankingu | Persona w 0 z 5 odpowiedzi, Skyrim pierwszy na liście z bazy w 5 z 5 |
| "Gram na Windowsie i Macu" wymagało gry działającej na obu systemach | Wystarczy jedna z podanych platform | Na liście wróciły gry dostępne tylko na Windowsie |
| Model czasem nie przekazywał ulubionej gry do narzędzia | Pole wymagane w definicji narzędzia | Przekazana w 9 z 9 prób |
| Bez preferencji użytkownika decydowała sama popularność | Domyślnie łączona ocena recenzji i popularności | Poprawnie w 10 z 10 prób |

Próby zmiany danych przez asystenta, w tym zapytanie `WITH ... DELETE`, zostały zablokowane.

### 5. Problemy znalezione podczas walidacji

- **Podwajanie danych.** Puste klucze i dodatkowe wiersze w `dim_platform`, dopisane przez
  wygenerowany kod, omijały unikalny klucz. Naprawione w schemacie bazy; istniejące bazy są
  poprawiane przy starcie.
- **Błędny nagłówek CSV.** Kolumny przesuwały się o jedną, więc cena zawierała rabat.
- **Różne formaty dat.** Jeden z importów zapisał daty jako tekst, przez co wykres cen
  według roku byłby pusty.
- **Przekroczenia czasu** przy dużych plikach: pomogły operacje zbiorcze w prompcie i limit
  zwiększony do 240 s.

### 6. Wnioski

- Gemini 3.5 Flash-Lite generuje poprawny kod ETL dla wszystkich trzech formatów. Najwięcej
  kłopotu sprawia JSON, bo zawiera zagnieżdżone listy, ale model sam poprawia błędy.
- Wygenerowany kod może działać bez błędów i mimo to zapisać złe dane. Potrzebne są reguły w
  bazie i kontrola po stronie aplikacji, a nie sam prompt.
- Najlepiej sprawdza się podział ról: fakty i liczby z bazy, rozumienie i ocena z modelu.

**Ograniczenia ewaluacji:** mała liczba powtórzeń (3 na format), jeden główny model, jeden
zbiór danych oraz ręczna ocena jakości rekomendacji.

## Testy automatyczne

129 testów w `backend/tests/`. Nie wymagają klucza API ani internetu, bo odpowiedzi Gemini są
symulowane.

- Windows: dwuklik na [run-tests.bat](run-tests.bat), po jednorazowym uruchomieniu
  `start-local.bat`.
- Ręcznie: `cd backend`, a następnie `pytest` w środowisku z zainstalowanym `requirements.txt`.

Obejmują m.in. wykrywanie formatów, wczytywanie plików, schemat i migracje bazy, ochronę przed
powielaniem danych, uruchamianie wygenerowanego kodu, konsolę SQL, analizy, ponawianie zapytań
do modelu oraz narzędzia asystenta.

## Konfiguracja

Zmienne w pliku `.env` (szablon: [.env.example](.env.example)):

| Zmienna | Domyślnie | Opis |
|---|---|---|
| `GEMINI_API_KEY` | brak | klucz API |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | model generujący kod ETL |
| `GEMINI_FALLBACK_MODEL` | `gemini-3.1-flash-lite` | model zapasowy ETL |
| `GEMINI_DAILY_CALL_BUDGET` | 200 | dzienny limit wywołań ETL |
| `GEMINI_CHAT_MODEL` | `gemini-3.5-flash-lite` | model asystenta |
| `GEMINI_CHAT_FALLBACK_MODEL` | `gemini-3.1-flash-lite` | model zapasowy asystenta |
| `GEMINI_CHAT_DAILY_CALL_BUDGET` | 300 | dzienny limit wywołań asystenta |

Klucz ustawiony w aplikacji (**Settings**) ma pierwszeństwo przed plikiem `.env`.

## API

Wszystkie ścieżki mają prefiks `/api`. Interaktywna dokumentacja:
http://localhost:8000/docs.

| Metoda i ścieżka | Opis |
|---|---|
| `POST /upload` | przyjmuje plik i wykrywa format |
| `POST /etl/run/{file_id}` | uruchamia ETL (409, jeśli inny import trwa) |
| `GET /etl/status/{job_id}` | status, dziennik prób i wygenerowany kod |
| `GET /etl/format-comparison` | statystyki uruchomień według formatu |
| `GET /games` | lista gier z filtrowaniem i sortowaniem |
| `GET /games/{app_id}/history` | historia ceny gry |
| `GET /analytics/summary` | wskaźniki dashboardu |
| `GET /analytics/price-by-year` | ceny i rabaty według roku premiery |
| `GET /analytics/dss` | gry do przeceny lub korekty ceny |
| `GET /schema` | opis schematu i liczba wierszy |
| `POST /sql/query` | zapytanie SQL tylko do odczytu (do 500 wierszy, 20 s) |
| `DELETE /warehouse` | usuwa zaimportowane dane |
| `POST /chat`, `GET /chat/status` | asystent |
| `GET /gemini-usage` | wykorzystanie dziennych limitów |
| `GET / POST / DELETE /settings/api-key` | klucz API; nigdy nie jest zwracany w całości |

## Ograniczenia i dalszy rozwój

- Zbiór danych jest jednorazowym zrzutem, więc prawdziwa historia cen wymagałaby cyklicznego
  pobierania danych, np. ze Steam Web API.
- Dane zawierają tylko ogólne gatunki, bez tagów i opisów gier, a obsługa Linuksa oznacza
  wyłącznie oficjalną wersję (bez Protona).
- Ceny pochodzą z pliku i mogą różnić się od aktualnych na Steam.
- Tabela `dim_date` obejmuje lata 2015-2030.
- Kolejny krok badawczy: porównanie Gemini z innymi modelami na tych samych promptach i
  danych, z zapisem wyników liczbowych.

Projekt udostępniany na licencji [GNU GPL v3](LICENSE).
