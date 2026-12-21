# Steam Scraper - instrukcja użytkownika

Instrukcja prowadzi przez uruchomienie i obsługę programu krok po kroku. Opis architektury,
modelu danych i ewaluacji znajduje się w [README.md](README.md). Interfejs aplikacji jest po
angielsku, dlatego nazwy przycisków podajemy w oryginale.

## Czego potrzebujesz

- **Bez Dockera:** [Python 3.10+](https://www.python.org/downloads/) (w instalatorze zaznacz
  "Add python.exe to PATH") oraz [Node.js LTS](https://nodejs.org/).
- **Z Dockerem:** tylko [Docker Desktop](https://www.docker.com/products/docker-desktop/).
- **Klucz API Gemini**, darmowy na [aistudio.google.com](https://aistudio.google.com/apikey).
- **Dane:** `games.csv` lub `games.json` z
  [Kaggle: Steam Games Dataset](https://www.kaggle.com/datasets/fronkongames/steam-games-dataset).

## Uruchomienie

1. Skopiuj `.env.example` do pliku `.env` w tym samym katalogu i wpisz klucz w
   `GEMINI_API_KEY`. Bez Dockera zadziała też `backend\.env`.
2. Uruchom program:
   - **Windows:** dwuklik na [start.bat](start.bat). Jeśli Docker nie jest zainstalowany,
     skrypt sam uruchomi [start-local.bat](start-local.bat).
   - **Mac / Linux:** `./start.sh` albo `docker compose up --build`.
3. Poczekaj, aż przeglądarka otworzy **http://localhost:8000**. Pierwszy start trwa kilka
   minut, kolejne kilka sekund.
4. **Zatrzymanie:** bez Dockera zamknij okno konsoli lub naciśnij Ctrl+C, z Dockerem użyj
   `docker compose down`.

Klucz można też wkleić w aplikacji: przycisk **Settings** w prawym górnym rogu.

## Strony aplikacji

### 1. Upload - wczytanie danych

1. Przeciągnij plik CSV, JSON lub XLSX albo kliknij pole i wybierz go z dysku.
2. Kliknij **Generate & run ETL**. Gemini napisze kod dla tego pliku, a program go uruchomi.
   Przy błędzie model poprawia kod, łącznie do 3 prób.
3. Aplikacja przejdzie do strony z postępem importu.

Pliki innych typów są rozpoznawane, ale nie da się ich przetworzyć. Tabela **How the LLM has
done, by format** porównuje dotychczasowe uruchomienia według formatu.

W danej chwili działa tylko jeden import. W tym czasie nie można też wyczyścić bazy.

### 2. ETL run - przebieg importu

- **Rows written:** liczba zapisanych wierszy. `removed_incomplete` to gry usunięte z powodu
  brakujących danych, np. bez gatunku.
- **Field mapping:** które kolumny pliku trafiły do których kolumn bazy i dlaczego.
- **Generated code:** kod napisany przez model.
- **Attempt log:** wszystkie próby wraz z błędami.

### 3. Dashboard - przegląd danych

- **Warehouse at a glance:** liczba gier, średnia cena, udział gier darmowych, odsetek
  pozytywnych recenzji, średni czas gry i najczęstszy gatunek.
- **Decision support:** gry drogie i dobrze oceniane, którym może pomóc promocja, oraz drogie
  i słabo oceniane, których cena może wymagać korekty.
- **Price & discount by release-year cohort:** średnie ceny i rabaty według roku premiery.
- **Tabela gier:** filtrowanie po początku nazwy i sortowanie po kliknięciu nagłówka.
  Kliknięcie wiersza pokazuje historię ceny.
- **Clear database:** usuwa zaimportowane gry. Stałe tabele dat i platform pozostają.

### 4. Warehouse - baza i SQL

- **Table relationships:** schemat bazy z aktualną liczbą wierszy.
- **SQL console:** zapytania tylko do odczytu (do 500 wierszy i 20 sekund). Są gotowe
  przykłady, historia ostatnich 10 zapytań i eksport do CSV.

### 5. Assistant - chatbot

Pisz po polsku lub angielsku, np.:

- "Poleć mi grę" - asystent najpierw zapyta o ulubione gry, gatunki, budżet i platformę.
- "Lubię Wiedźmina 3 i fantasy, do 100 dolarów, gram na Windowsie" - od razu poleci gry.
- "Opowiedz więcej o pierwszej" - pamięta wcześniejszą rozmowę.
- "Które gatunki mają najlepsze recenzje?" - policzy statystyki.
- "Pokaż 5 najtańszych gier RPG" - wyszuka i posortuje dane.

Rekomendacje mają zwykle dwie listy: **na podstawie danych** oraz **propozycje Gemini
sprawdzone w bazie**. Jeśli podasz kilka platform, wystarczy, że gra działa na jednej z nich.
Gdy ma działać na wszystkich, napisz to wprost.

- **Actions on the database** pod odpowiedzią pokazuje użyte narzędzia, tabele wyników i
  powody odrzucenia gier.
- **Save as PNG** zapisuje całą rozmowę jako obraz. Wcześniej rozwiń akcje, które mają się na
  nim znaleźć.
- **New chat** zaczyna nową rozmowę.

Asystent tylko odczytuje dane, więc nie może ich zmienić. Rekomendacja trwa zwykle 10-20 sekund.

## Przykładowy przebieg testu

1. Na stronie **Dashboard** kliknij **Clear database**, jeśli w bazie są dane z innego dnia.
2. Wczytaj `games.csv`. Na stronie **Warehouse** tabele `dim_game` i `fact_game` powinny mieć
   po 117 432 wiersze.
3. Wczytaj ten sam plik ponownie tego samego dnia. Liczby nie powinny się zmienić.
4. Wczytaj `games.json`. Liczba gier wzrośnie do 130 530, bo ten plik zawiera więcej gier.
5. Uruchom przykładowe zapytanie na stronie **Warehouse**.
6. Zapytaj asystenta o rekomendację i rozwiń **actions on the database**.
7. Kliknij **Clear database**. Liczba gier spadnie do zera.

## Rozwiązywanie problemów

| Problem | Rozwiązanie |
|---|---|
| "No API key configured" | Wpisz klucz w `.env` i uruchom program ponownie albo wklej go w **Settings**. |
| Model jest przeciążony (503) | Program sam ponawia próby i używa modelu zapasowego. Jeśli to nie pomoże, spróbuj za kilka minut. |
| Przekroczony limit (quota / budget) | To limit konta Google albo dzienny limit aplikacji z pliku `.env`. Wykorzystanie limitu ETL widać na górnym pasku. |
| Odpowiedź asystenta trwa około minuty | Osiągnięto minutowy limit darmowego konta Gemini. Program czeka i ponawia zapytanie. |
| "An ETL job is still running" | Poczekaj na koniec importu. |
| `fact_game` ma dwa razy więcej wierszy niż `dim_game` | Dane zaimportowano w dwóch różnych dniach. To zamierzone, bo baza przechowuje historię cen. |
| Port 8000 jest zajęty | Program prawdopodobnie już działa. Otwórz http://localhost:8000 lub zamknij poprzednie okno. |
| Brakuje miejsca na dysku | W `backend/landing/` zostają kopie wczytanych plików. Po zamknięciu programu można je usunąć. |

## Testy automatyczne

Dwuklik na [run-tests.bat](run-tests.bat), po jednorazowym uruchomieniu `start-local.bat`.
Testy nie wymagają klucza API ani internetu.
