# Terra Verus AMD64 v0.8.4

## Aktualizacja istniejącej instalacji (bez sudo)

```bash
git clone https://github.com/terrakot2001/terra-verus-amd64.git
cd terra-verus-amd64
bash install.sh --check
bash install.sh
```

Jeżeli katalog już istnieje, wejdź do niego i wykonaj git pull --ff-only. Aktualizacja zachowuje dotychczasowy portfel, pool i autostart. Nie zmienia minera ARM, noda, OpenPort, OMV ani usługi wentylatora HX1000i. W razie problemu: bash install.sh --rollback.

## Nowa instalacja

Użyj istniejącego ccminer lub sprawdź i uruchom bash setup-miner.sh (pobranie przypiętej wersji AVX2 i weryfikacja SHA256, bez uruchamiania minera). Następnie bash install.sh:

- 0 lub 30 sekund bez odpowiedzi: jawnie wskazany portfel autora projektu i verus.farm:9999; wypłaty trafią do autora.
- 1: własny adres VRSC, pool i nazwa workera.

Zmiana portfela na istniejącej instalacji: bash install.sh --configure. Opcja --config pozwala wskazać własny JSON. Bez terminala wymagane jest --config albo jawna opcja --use-default. Pierwsza instalacja nie uruchamia wydobycia. Po sprawdzeniu konfiguracji samodzielnie włącz usługę:

```bash
systemctl --user enable --now terra-verus-amd64.service
```

## Temperatury

```bash
python3 controller.py --status
journalctl --user -u terra-verus-amd64.service -f
```

CPU Tctl, VRM zasilacza, temperatura obudowy PSU, moc wyjściowa DC, RPM wentylatora, rdzenie 0/2/4/6/8. Log co 20 sekund i przy zmianie liczby rdzeni. CPU: 78/82/85°C (redukcja/limit 2/stop), VRM: 62/65°C (limit 2/stop). Wznowienie po schłodzeniu CPU do 72°C i VRM do 60°C. Brak wymaganego czujnika zatrzymuje wydobycie. Opcjonalne odczyty oznaczane jako n/a. Powrot limitu termicznego wymaga 120 s ciaglych chlodnych odczytow; kolejne nieudane proby CPU wydluzaja czas do maks. 600 s. Po blokadzie wymagane 30 s stabilnego chlodzenia. Brak pomiaru obcego CPU przez 12 s zatrzymuje minera. Log zawiera srednia lokalnych raportow predkosci zaakceptowanych udzialow (okno do 120 s, bez pierwszych 10 s po starcie) oraz licznik restartow w sesji kontrolera.

Brak odczytu PSU: jedna szybka ponowna próba tylko przy CPU poniżej 78°C i prawidłowej pracy opcjonalnego zabezpieczenia pompy. Dalszy brak odczytu zatrzymuje minera. Po 30 s prawidłowych chłodnych odczytów powrót normalną rampą z zachowaniem wcześniejszych limitów termicznych; rzeczywiste przegrzanie nadal wymaga wolnego odzyskiwania. Parser hashrate usuwa kody ANSI. Dla IT8688E SIV 60050607 dodano odczyt RPM pięciu złączy, VRM płyty i PCH. Opcjonalne `pump_guard` domyślnie wyłączone (null lub brak); dopiero po fizycznym potwierdzeniu kanału i minimalnych normalnych obrotów można wpisać w prywatnym config.json np. `"pump_guard": {"channel": 1, "min_rpm": 1000}` (przykład, nie uniwersalny próg). Brak odczytu lub niskie RPM potwierdzonej pompy zatrzymuje wydobycie. RPM nie potwierdza przepływu cieczy. Nie zmieniamy PWM ani BIOS-u.

Wymagany Linux x86-64, Python 3.10+, systemd użytkownika, taskset, sensors, czujniki AMD k10temp i corsairpsu. Szczegóły w README.md. Test na rzeczywistym sprzęcie nadal wymagany.
