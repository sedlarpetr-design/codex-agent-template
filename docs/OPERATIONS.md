# Společný katalog operací a oprávnění

`core.operations` je společný vstup pro projektové funkce. Hostitel zavolá
`OperationService` s ověřenou identitou a rolí. Služba před obsluhou porovná
projekt, prostředí, operaci a všechny cílové identifikátory s přidělenými právy.
Stejná kontrola platí pro hlavního agenta, koordinátora, specialisty,
syntetizátora, ověřovatele i komunikační adaptéry.

## Matice pro piloty

| Projekt | ID operace | Povinné vstupy | Výchozí pravidlo pilotu |
| --- | --- | --- | --- |
| Web Tester | `web.run.status` | `run_id` | Ověřovatel čte výslovně povolený běh v prostředí pilotu. |
| Web Tester | `web.run.start` | `profile_id` | Koordinátor požádá o spuštění povoleného profilu v prostředí pilotu. Oprávněný uživatel potvrdí přesný profil. |
| AVEMAR Analýza | `document.check.status` | `inspection_id` | Hlavní agent čte výslovně povolenou kontrolu v prostředí pilotu. |
| AVEMAR Analýza | `document.check.start` | `document_id`, `check_type` | Koordinátor požádá o povolený typ kontroly nad konkrétním dokladem. Uživatel potvrdí doklad a typ kontroly. |

Matice popisuje syntetickou přejímku v šabloně. Skutečné účty, prostředí a
cílové záznamy se registrují v projektu. Každá role může získat konkrétní
právo podle svého úkolu. Ověřovatel při kontrole zdroje potřebuje čtení a
syntetizátor přístup ke schváleným výstupům. Samotné jméno role žádné právo
nepřiděluje.

## Jak převzít šablonu do projektu

1. Připni vydaný tag i commit do `template.lock.yaml` a převezmi testovací
   modul podle [registru implementací](IMPLEMENTATIONS.md). Zapiš aktivní
   prostředí, skutečné role a odkaz na výsledky místní přejímky.
2. V důvěryhodné konfiguraci projektu zaregistruj `Operation` s projektem,
   stabilním ID, verzí, seznamem povinných polí, obsluhou a druhem `read`
   nebo `enqueue`. Vstupy této verze jsou přesně vyjmenované identifikátory.
   Web Tester použije pojmenovaný profil namísto volné URL. U kontroly
   dokladu používej identifikátor schváleného testovacího dokladu a povolený
   druh kontroly. Změnu významu parametrů nebo obsluhy doprovoď novou revizí
   operace.
3. Vytvoř `Grant` pro konkrétní identitu, roli, `Scope`, operaci a kombinaci
   cílových hodnot. Přidej zvlášť právo `invoke` a případně `approve`.
   `Caller` sestav na hostiteli z ověřeného přihlášení či pracovního kontextu.
   U delegace připoj ID dílčí úlohy v `task_id` a její zúžené `delegation`.
   Pro agenta zastupujícího konkrétního uživatele vyplň `represented_user`.
   Musí projít práva agenta i uživatele. Hostitel načte aktuální práva a
   kontext delegace před voláním i potvrzením. Katalog agentům zpřístupni
   přes úzký nástroj. Přímý přístup k databázi, konfiguraci a konektorům
   omez oprávněními hostitele.
4. Obsluha `read` vrací jen výsledek pro přidělený cíl. Obsluha `enqueue`
   připraví objekt `Job` a ponechá provedení existujícímu pracovníkovi fronty.
   Pro Web Tester může pracovník převzít schválený profil a zavolat jeho
   standardní `enqueue_profile`. AVEMAR Analýza obdobně využije svou
   současnou obsluhu kontroly dokladu. Přípravu `Job` drž bez zápisů či
   volání externího systému. Služba doplní schválený projekt, prostředí a ID
   žádosti do `operation_context` a uloží položku a potvrzení v jedné
   transakci. Případné vnější účinky řeší až pracovník pod vlastními právy.
5. U čtení volej `read`. Zápis do fronty začíná `request`, který uloží přesné
   parametry a vrátí ID žádosti. Oprávněnému uživateli zobraz výsledek
   metody `review`. Po jeho výslovném potvrzení zavolej `confirm` s ověřeným
   schvalovatelem a aktuálním kontextem žadatele. Opakované potvrzení stejné
   žádosti vrátí původní ID úlohy, pokud volající stále splňují podmínky.

### Krátký příklad čtení

```python
from core.coordinator import Coordinator
from core.operations import Caller, Grant, Operation, OperationService, Scope

scope = Scope('web-tester', 'pilot')
verifier = Caller('verifier-pilot', 'overovatel')  # Dodal důvěryhodný hostitel.
params = {'run_id': 'web-17'}

with Coordinator(database) as queue:  # Již nakonfigurovaná fronta projektu.
    service = OperationService(
        queue,
        [Operation(scope.project, 'web.run.status', '1', ('run_id',), read_run_status, 'read')],
        [Grant(verifier.actor, verifier.role, scope, 'web.run.status', tuple(params.items()))],
    )
    result = service.read(verifier, scope, 'web.run.status', params)
```

Projekt dodá `read_run_status(scope, params)` a z důvěryhodného úložiště
načte stav konkrétního běhu. Práva v příkladu slouží pro jediný syntetický
běh. V projektu vycházejí z ověřeného přístupu uživatele nebo přidělení úlohy.

## Přejímka a audit

Tabulky se přidají při prvním použití `OperationService` do SQLite fronty.
Audit obsahuje identifikátory projektu, prostředí, operace, role, žadatele či
schvalovatele a výsledek rozhodnutí. Do vstupů a identifikátorů ukládej jen
schválené reference, bez obsahu dokladu, zprávy nebo přístupových údajů.

```sh
python -X utf8 -m unittest testing.tests.test_operations -v
```

V každém pilotu ověř povolené čtení a potvrzené založení práce, zamítnutí
cizího projektu a prostředí, neplatný rozsah delegace, odvolané právo,
vypršení potvrzení a souběžné potvrzení. Ověř také, že pracovník vzniklou
úlohu skutečně převzal s účinným projektovým profilem. Telegram nebo jiný
komunikační kanál připoj přes stejnou službu v navazujícím kroku.
