# Registr implementací šablony

Soubor `template.lock.yaml` v kořeni implementace určuje, jaký tag a úplný commit šablony používá konkrétní větev. Při zavedení locku zkontroluj existující evidenci, například `testing/TEMPLATE_VERSION`. Pokud ji čtou testy, udržuj její hodnotu v souladu s lockem při stejném povýšení.

Centrální [registr](../implementations.yaml) je přehled pro vlastníky šablony. Každý projekt má stabilní ID, vlastní repozitář a výchozí větev. Eviduj zvlášť připnutí ve výchozí větvi, jednotlivé piloty a skutečné nasazení. U reference uváděj typ `default_branch`, `pilot` nebo `deployment`, větev, úplný projektový commit, tag a úplný commit šablony, odkaz na PR a důkaz přejímky, pokud jsou doložené. U částečného pilotu uveď rozsah v `template.scope`. Údaj z místního klonu označ `local_checkout`, hlášený údaj `reported` a doložený výsledek skutečné přejímky `verified`.

## Co zapisovat v projektu

Při připojení nové projektové operace použij [návod k registraci operací a oprávnění](OPERATIONS.md#jak-převzít-šablonu-do-projektu). Obsahuje i postup přejímky pro Web Tester a AVEMAR Analýzu.

Vycházej ze [vzoru locku](../templates/template.lock.example.yaml). V `agents` eviduj skutečné ID, původ profilu (`template` nebo `project`), zda je volitelný, a stav zapojení. Použij stejné ID, které používá konfigurace nebo fronta. V `integrations` eviduj napojení, například Teams, Slack, Telegram, web, e-mail, QI nebo Microsoft 365. U integrace se hodí uvést adaptér a směr komunikace.

`environments` rozlišuje vývoj, test, pilot a produkci. Uveď typ AI adaptéru v poli `adapter` (`codex`, `antigravity` nebo `claude`), platformu, runtime, stav přejímky a přepisy aktivních agentů či integrací. Centrální registr může u prostředí uvést odkaz na referenci daného nasazení. Nasazenou verzi potvrď proti skutečně běžícímu commitu. Typ adaptéru se eviduje u prostředí, protože jedna implementace může používat více adaptérů. Pokud typ není doložený ani hlášený, použij `null`. Platforma určuje operační systém a runtime způsob spuštění. Pro agenty a integrace používej stavy `planned`, `disabled`, `configured`, `simulated`, `reported` a `verified`. Chybějící položka znamená, že ji registr neeviduje. Odkaz na důkaz patří k ověřenému stavu.

Příklad výřezu projektu:

```yaml
agents:
  tester_webu:
    origin: template
    optional: true
    status: configured
  kontrolor_dokladu:
    origin: project
    optional: false
    status: configured
integrations:
  teams: {status: planned}
  slack: {status: disabled}
  telegram: {status: disabled}
environments:
  windows-test:
    type: test
    adapter: codex
    platform: windows
    runtime: codex-cli
    verification: synthetic
    agents: {tester_webu: verified}
    integrations: {teams: disabled}
```

Ukládej jen identifikátory a stavy. Tokeny, hesla, URL webhooků a interní adresy patří do konfigurace prostředí mimo registr.
Pro neveřejné implementace veď konkrétní záznamy v soukromém registru a pro veřejný repozitář používej jen zveřejnitelné údaje.

## Aktualizace

1. V PR implementace změň lock a případný kompatibilní ukazatel verze spolu s převzetím šablony. Připoj interní testy, stav přejímky a postup návratu.
2. Po sloučení aktualizuj centrální registr samostatným PR v repozitáři šablony a odkaž na PR implementace. Pro dostupný pilot můžeš doplnit pilotní položku dříve.
3. Po doloženém nasazení aktualizuj příslušné prostředí a jeho referenci. Případná neshoda se ověřuje proti locku v konkrétní větvi a proti běžícímu commitu, pokud jde o produkci.


### Převzetí scénářů pro měny a kurzy

V projektu připni vydanou šablonu a doplň skutečné měny, schválené zdroje a
připnuté důkazy. Postup a formát vstupů popisuje [návod k cenovým scénářům](WEB_PRICING.md).

### Převzetí registračních scénářů

Rozsah přejímky určuje [návod k registraci](WEB_REGISTRATION.md). Pro projekt
zvol čtecí průchod a zvlášť případné odeslání na izolovaném testovacím hostu.

### Převzetí vstupní kontroly webových běhů

1. Vycházej z oficiálního GitHub Release. Ověř tag a commit, připni je v locku projektu a zaznamenej původní hodnoty.
2. Ověř stávající profily. Vstupní kontrolu zapni v `preflight` podle [návodu k nastavení](WEB_AUDIT.md#společná-vstupní-kontrola-běhu). Nastav typ webu, startovní URL, povolený rozsah a očekávané jazyky. U scénářů vyžadujících projektové důkazy zachovej jejich selektory a reference.
3. U nového testovacího běhu ověř mapu, plán důkazů a jazykové páry. V průběhu zkontroluj u jazykových úloh stav položek a obnovu ze stejné fronty. Pokud je povolený report a Telegram, ověř, že zpráva o konci přijde po uložení reportu.
4. Před nasazením zálohuj provozní SQLite a odpovídající artefakty se stejnou identitou běhu. Probíhající běh nech dokončit na původní verzi nebo ho řízeně zastav před přepnutím pracovníků. Při návratu obnov původní tag, lock, konfiguraci a podle potřeby společnou zálohu fronty a artefaktů.

Pro ruční potvrzení jazyků a měn veď samostatný verzovaný YAML soubor pro
každý projekt a prostředí. Tentýž soubor nastav ve [stránce Web Testeru](WEB_AUDIT.md#konfigurační-stránka-pro-jazyky-a-měny)
a předej spouštěči profilu přes `variant_config_path`.
U dosud nenastaveného prostředí použij při převzetí šablony první
nový běh s `preflight` jako průzkum. Po schválení variant spusť nový
běh se stejným projektovým profilem a potvrzeným nastavením.
