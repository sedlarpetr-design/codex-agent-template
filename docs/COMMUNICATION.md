# Společná komunikace

`core.communication` ukládá oznámení do SQLite databáze koordinátoru. Stav práce,
událost a pokus o doručení mají vlastní význam. Koordinátor a role publikují
události prostřednictvím `Coordinator.publish_communication`. Společný Python
modul používá stávající kanály z `notifier.py`. Rozhraní `Sender` přijímá stejnou
událost bez ohledu na kanál. Projekt může vlastním adaptérem nahradit výchozí
kanály nastavením `NOTIFY_SENDER=balicek.modul:funkce`. Funkce dostane
`CommunicationEvent` a vrátí slovník s `sent`, `reason` a případnými `channels`.
Nastavení je součástí důvěryhodné konfigurace projektu.

## Událost

`CommunicationEvent` obsahuje stabilní `id`, typ, čas UTC v sekundách od epochy,
projekt, stav, důvod a zdroj. Podle kontextu nese `run_id`, `queue_id`, `task_id`,
`job_id` a odkazy, které projekt schválil ke zveřejnění. Přípustná je HTTPS URL
bez údajů k přihlášení, parametrů a fragmentu nebo relativní reference na
artefakt. Posílejte bezpečné souhrny a diagnostické kódy. Konfiguraci kanálu,
obsah výjimek a citlivé podklady uchovávejte mimo událost.

Podporované typy jsou `run_started`, `run_finished`, `run_failed`, `job_failed`,
`queue_stopped`, `queue_resumed` a `intervention_required`. Při požadovaném
reportu předejte jeho ID jako `report_job_id`. Úspěšný konec lze zapsat až po
potvrzení uloženého reportu. Chybný report Web Testeru vytvoří `run_failed`.
Definitivní klasifikovaná chyba úlohy se uloží s událostí v jedné transakci.

Zastavení požadované uživatelem nastane, až pozastavená fronta nemá běžící
úlohy ani aktivního spravovaného koordinátora. Přerušeného spravovaného
koordinátora pozná nástupce po získání výhradního zámku. Pokud příčinu nelze
doložit přesněji, zaznamená přerušení koordinátora. Událost o obnovení vznikne
při prvním skutečném převzetí práce po zastavení.

Žádost o zásah obsahuje důvod, požadovanou akci, práci čekající na rozhodnutí a
případné odkazy. Uživatel předá rozhodnutí v projektové relaci koordinátora a
uvede ID oznámení. Příjem příkazů nebo schvalování v Telegramu patří do
navazujícího návrhu obousměrné komunikace.

## Doručení a obnova

Pro kompatibilitu zůstávají `NOTIFY_ENABLED`, `NOTIFY_TELEGRAM_BOT_TOKEN`,
`NOTIFY_TELEGRAM_CHAT_ID`, `NOTIFY_WEBHOOK_URL` a `NOTIFY_TIMEOUT_SEC`.
Volitelné `NOTIFY_PROJECT` nastavuje zobrazovaný název projektu. Nastavení
poskytněte z projektového prostředí procesu, který skutečně doručuje.

Projekt může po startu hostitele a pravidelně spouštět samostatný příkaz se
stejným prostředím a trvale uchovanou databází fronty.

```sh
python -m core.communication --database /cesta/k/frontě.sqlite3 deliver
python -m core.communication --database /cesta/k/frontě.sqlite3 status
```

Koordinátor spravované fronty zkusí čekající oznámení doručit také při ukončení
zpracování. Samostatný příkaz funguje i při pozastavené frontě a po ukončení
pracovních procesů. Po uvolnění výhradního zámku zjistí i přerušení koordinátora.
Po obnově hostitele zpracuje trvale uložené události ve
stavu `pending`. První zápis stejného ID je rozhodující a další zápis stejné
události nevytvoří nový pokus.

Pokus se eviduje před voláním kanálu. Vypnutý kanál nebo chybějící konfigurace
mají stav `disabled`. Zaznamenává se potvrzené odeslání, výslovná chyba a
neznámý výsledek. Po pádu nebo nejednoznačné síťové chybě může příjemce zprávu
už mít. Po vypršení pokusu se výsledek označí `unknown`. Odeslání v tomto stavu
se automaticky neopakuje. U výslovných chyb se nejprve napraví příčina a obsluha
může po ověření vytvořit novou událost s novým ID a odkazem na původní ID.
Výpadek doručení nevytvoří další hlášení o své vlastní chybě.

Tabulky se přidají při otevření existující databáze bez ruční migrace. Při
převzetí nové verze Web Testerem zachovejte databázi, dokud obsahuje čekající
události. U projektového notifieru použijte společnou transportní konfiguraci
nebo adaptér `Sender`. Převzetí do projektů patří k vydanému tagu. Přechod na
sjednocenou serverovou databázi naváže přes vrstvu úložiště.

## Přejímka obnovy

Při provozní přejímce použijte testovacího hostitele, trvale uloženou kopii
SQLite fronty a simulovaný adaptér. Restart hostitele proveďte pouze po
výslovném souhlasu Petra Sedláře s konkrétním restartem. Před restartem
vložte oznámení ve stavu `pending`. Po schváleném restartu ověřte v časovači
nebo ve službě, že doručovač naběhl bez ručního zásahu nad stejnou databází. Doložte čas startu, ID události,
stav `sent` a jeden záznam přijetí u simulovaného adaptéru. Další spuštění
musí ponechat počet odeslání na jedné.

**Výsledek k 8. prosinci 2026.** Prošlo 37 cílených testů. V samostatných
procesech nad dočasnou SQLite ověřeno `pending` → `sent` s jediným odesláním
přes opakované spuštění doručovače. Po vynuceném pádu po přijetí zprávy
simulovaným adaptérem následoval po zkušebním vypršení pokusu přechod
`sending` → `unknown`. Zpráva se znovu neodeslala.

Automatické spuštění po restartu hostitele zůstává k ověření. V prověřené
konfiguraci systemd a uživatelského cronu nebyl nalezen spouštěč
`core.communication`.

Pro příchozí požadavky registrujte [projektové operace a jejich oprávnění](OPERATIONS.md).
