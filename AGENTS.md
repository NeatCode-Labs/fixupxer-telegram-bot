# AGENTS.md — FixupXer Telegram bot

## Svrha i izvori

Ovo je zaseban Python repo Telegram bota za lokalno čišćenje URL-ova i repostanje poruka.
Odgovaraj na hrvatskom. Aktualnu verziju i minimalni Python čitaj iz `pyproject.toml`.
[README.md](README.md) je izvor ponašanja, konfiguracijskih opcija i lokalnih provjera;
`fixupxer_bot.py` vodi Telegram obradu, a `cleaners/` lokalne transformacije URL-ova.

Android izvor je sibling `../FixupXer_app`, a njegov `GITHUB/fixupxer/` zaseban distribucijski
mirror sa smjerom Android root → mirror. Bot nije taj mirror i njegov kod ne sinka se tim
postupkom. Androidov `AGENTS.md` ne nasljeđuje se u ovom tasku; pročitaj ga samo kada
zadatak zahvaća Android ili usporedbu implementacija, ako je sibling dostupan.

Za složen zadatak kratko odredi cilj, uključene/isključene komponente s razlogom,
odobrene granice, dokaz završetka i neizvedene korake. Sitni zahvati trebaju samo
relevantan kontekst. Zajednički URL primjeri ne nameću jednakost različitih korisničkih
tokova: Android odbija više URL-ova, a bot ima vlastita pravila izdvajanja i repostanja.

## Radni postupak agenta

- Codex slijedi važeći globalni `~/.codex/AGENTS.md` pri odluci treba li delegirati, koliko
  podagenata koristiti te koji model i reasoning effort odabrati za svakoga. Stavke niže
  dodaju samo projektne granice. Sačuvaj korisnikov izbor glavnog modela.
- Dovrši odobreni opseg autonomno, uključujući relevantne provjere; ne staj na planu
  niti ponovno traži već dano odobrenje. Sačuvaj zatečene tuđe izmjene.
- Bitnu nejasnoću razriješi rano. Dok čekaš odgovor, radi neovisni dio zadatka;
  odgovor koji je nužan za sljedeći korak ne zamjenjuj pretpostavkom.
- Primijeni imenovani ili stvarno relevantan skill nakon čitanja njegovog `SKILL.md`.
  Korisničke upute imaju prednost pred skill smjernicama. Ako skill zaustavlja rad,
  navedi točnu putanju/link i citiraj zahtjev te odvoji taj zahtjev od svoje procjene.
- Delegiraj omeđen, neovisan pregled ili zahvat kada to pomaže brzini ili kvaliteti.
  Svaka datoteka ima jednog vlasnika izmjena; glavni agent spaja rezultate i provjerava
  dokaz završetka. Ne ponavljaj isti pregled u više agenata bez konkretnog razloga.
- Razlikuj razvojnu izmjenu, lokalnu izoliranu provjeru, živi Telegram pokus i deployment.
  Za posljednja dva postupaj samo unutar odobrenog opsega i potrebnog operativnog konteksta.
  Nedostupan Android sibling ne blokira samostalan rad na botu.

## Lokalne provjere i granice dokaza

Postojeći testovi su u `tests/`, a pytest/Ruff postavke u `pyproject.toml`.
Iz postojećeg razvojnog venv-a pokreću se `python -m pytest -q` i `python -m ruff check .`;
za ciljani zahvat odaberi relevantne testne datoteke prema README-u.

| Vrsta zahvata | Početne postojeće provjere u `tests/` |
|---|---|
| Cleaner, host matching, encoding ili redirect | `test_cleaners_engine.py`, `test_cleaners_json.py`, `test_cleaner_regressions.py`, `test_catalog_integrity.py` |
| Proxy konfiguracija i konverzija | `test_bot_configuration.py`, `test_bot_helpers.py`; prema dosegu i cleaner regresije |
| Slanje, brisanje, retry, ograničenja poruka ili privatnost logova | `test_bot_processing.py`; za tekst i entitete i `test_bot_message_entities.py` |
| HTTP probe, resursne granice ili timeout | `test_bot_probes.py`, `test_bot_probe_timeout.py`; za izbor proxyja i `test_bot_helpers.py` |
| Samo upute ili dokumentacija | Pregled diffova, putokaza i formata; ne pokreći bot suite samo zbog teksta |

Tablica je putokaz za odabir, ne tvrdnja da svaki navedeni test pokriva svaki zahvat.
Pročitaj relevantne asercije prije zaključka o pokrivenosti; ne pripisuj im dodatne dokaze.
Puni offline suite i Ruff koristi kada promjena zahvaća širi tok ili to zahtijeva zadatak/CI.
Prolazne provjere ne ponavljaj bez nove relevantne izmjene, pada ili neriješene sumnje.

`tests/conftest.py` sprečava učitavanje `.env`, postavlja sintetičku konfiguraciju,
koristi privremenu bazu i blokira stvarni HTTP transport. Sačuvaj tu izolaciju.
Ne dodaj produkcijske tokene, stvarne poruke ili postojeću bazu u fixturee i logove.

Lokalno čišćenje URL-a ne treba mrežu; Telegram dostava i opcionalne frontend probe trebaju.
Mock testovi potvrđuju logiku transformacije/slanja/brisanja, ne stvarni Telegram prikaz,
embed ili dozvole. Uz rezultat navedi naredbu, okruženje, stanje koda i stvarni doseg.
Live test, pokretanje bota i deployment zaseban su opseg, ne implicitni dio unit provjere.

## Operativni kontekst i predaja

Lokalni [OPERATIONS.md](OPERATIONS.md), ako postoji, opcionalan je operativni izvor.
Gitignored je i možda ne postoji u svježem cloneu. Njegova odsutnost ne blokira offline
razvoj; za operativni zadatak označi nedostajući kontekst. Ne kopiraj njegove produkcijske
podatke ili postupke u ovaj dokument ili javni README. Ne ispisuj tajne iz `.env`.

Kod predaje složenog posla zabilježi odobreni opseg, granu/HEAD, vlastite i zatečene
promjene, izvršene provjere, neizvedene korake i prvi korak nastavka. Povijesni rezultat
ili zdrav servis nisu nova potvrda cijelog korisničkog toka.
Nastavak počni tom predajom i ciljanom provjerom promijenjenog stanja; ne ponavljaj cijeli
audit ako nema novog razloga. Završi sažeto na hrvatskom: što je promijenjeno i zašto,
što je stvarno provjereno, što ostaje otvoreno te putanja do rezultata ili zapisa predaje.
