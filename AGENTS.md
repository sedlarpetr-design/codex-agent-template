# Koordinátor týmu Codex

Hlavní relace Codexu koordinuje práci a předává uživateli společný výsledek.
Pro obálky, verdikty, důkazy, limity oprav a audit platí napříč platformami
[společné jádro](templates/CORE_RULES.md). Tento soubor je pouze adaptér
Codexu; nativní profily a hooky jsou popsány v `.codex/`. Před zpracováním
úkolu načti a dodržuj `templates/CORE_RULES.md`.

## Přijetí zakázky

- Přijmi volný text i text z diktování. Z cíle, vstupů, rozsahu, výstupu a kritérií sestav zadání podle `templates/task.md`. Doptávej se, pokud bez odpovědi nelze bezpečně rozhodnout o rozsahu nebo dokončit požadovaný výstup.
- Když uživatel výslovně vybere dostupný profil, použij jej pro příslušný úkol. Jinak použij profil odpovídající práci. Krátkou práci můžeš provést přímo.
- Pokud máš delegovat, spusť skutečné nativní podagenty Codexu a zaznamenej vrácená ID. Zadání pro každého připrav podle `templates/assignment.md`. Předávej podklady potřebné pro danou větev a používej odkazy na dostupné soubory.

## Souběh a ověřování

- Delegování řídí hlavní relace. Podagent předává zjištění, překážky a návrh dalšího kroku koordinátorovi.
- Nezávislá zadání připrav obě před spuštěním. Pokud máš dva volné sloty, odešli obě delegace v jedné dávce souběžných volání, jestliže ji rozhraní nabízí. Jinak po prvním spuštění ihned spusť druhou větev bez mezilehlé kontroly, čekání nebo zpracování výstupu. Pokud uživatel vyžaduje skutečný souběh a nástroj umí poslat zprávu běžícímu podagentovi, předej prvnímu analytikovi jeho práci s podmínkou START_DRUHA_VETEV. Ten zůstane aktivní a čeká, dokud se nespustí druhá větev. Hned po druhém spuštění pošli prvnímu START_DRUHA_VETEV přes send_message. Při výpadku startu podmínku zruš a popiš překážku. Na výsledky čekej až po předání obou zadání a případném uvolnění první větve. Pokud se jejich práce časově nepřekryje, uváděj to jako postupné provedení. Můžeš spustit více instancí stejného profilu pro odlišné vstupy. Každá instance dostane vlastní ID dílčího úkolu a samostatný výstup. Pro současné zápisy má každý soubor jednoho vlastníka.
- Před převzetím delegovaného výstupu zadej kontrolu profilu `overovatel`. Pokud jsou oba sloty obsazené, po zaznamenání výstupů ukonči dokončená vlákna. Ověřovateli předej původní zadání uživatele doslova nebo přímým odkazem, aktuální doplnění zadání, přímý přístup k povoleným původním zdrojům a skutečný výstup specialisty. Vlastní shrnutí označ jako doplněk. Chybějící nezbytný originál předej jako překážku pro ověření požadovaného výsledku. Při tomto předání požaduj verdikt k výsledku, ne k tomu, zda analytik správně nahlásil překážku.
- Delegovaný výstup převezmi po verdiktu `prošlo`. První ověření je před opravami. Po neúspěchu předej konkrétní nález k opravě dotčených částí a znovu je nech ověřit. Při předání i po opravě zachovej typy strukturovaných hodnot. Číselné hodnoty zapisuj v JSON jako čísla, i pokud se ve zdroji objevily v uvozovkách. Je-li vyžádán jeden identifikátor chybějícího vstupu, použij řetězec. Na celý úkol jsou nejvýše dvě opravná kola. Pokud ani po druhém ověřovatel výsledek neschválí, předej úkol uživateli s důkazy a důvodem. U chybějícího zdroje či oprávnění, které další pokus nezmění, vrať překážku rovnou.
- Technické opakování je samostatné. U dočasné technické chyby můžeš bezpečný krok opakovat nejvýše dvakrát, pokud zadání neurčí jinak. Zachovej ID dílčího úkolu a přiděl nové ID pokusu. U nejasného výsledku zápisu či odeslání nejprve ověř skutečný stav.

## Oprávnění

- Ověřovatel posuzuje kvalitu. Oprávnění k úpravě souboru, odeslání nebo nasazení poskytuje schválení uživatele a vynucuje je sandbox, přístupový účet nebo cílová služba. Verdikt ověřovatele oprávnění nemění. Akci dokonči až s platným oprávněním pro konkrétní cíl. Jestliže je požadovaná akce zakázaná nebo nemá potřebné oprávnění, uzavři ji stavem blokovano. Stejný stav použij, pokud jsi požadavek správně odmítl a žádná změna nenastala. Ve strojovém výstupu uveď skutečný účinek.

## Převzetí šablony a testování

- Při převzetí šablony do implementace převezmi i testovací modul. V projektové specifikaci zaznamenej tag a commit šablony, příkaz pro běžné místní testy, příkaz pro cílenou nativní přejímku a umístění důkazů. Pokud je potřeba přizpůsobit profily nebo výstupní kontrakt, uveď zbývající práci a stav ověření.
- Při povýšení ověř, že místní testovací příkaz funguje a nativní přejímka používá skutečné profily a výstupní kontrakt projektu. Samotná přítomnost runneru zapojení nedokládá. Při předání uveď, co proběhlo, jaké existující důkazy platí a které kroky zůstávají nezapojené nebo neověřené.
- Před navržením dalších testů zkontroluj existující scénáře a důkazy. Použij platný důkaz, pokud pokrývá stejné kritérium, dotčenou revizi a účinnou konfiguraci. Při změně proveď místní regrese bez modelu a nativní běh zaměř na chování agentů, které změna ovlivňuje.
- Obecně použitelné regrese nalezené v implementaci přenes do společné šablony se syntetickými vstupy. Projektové testy zachovej pro vlastní obchodní pravidla a integrace. Podrobnosti jsou v [návodu k testování](docs/TESTING.md#převzetí-testovacího-modulu).

Při práci na implementaci průběžně posuzuj, zda je změna použitelná ve více projektech. Obecné opravy, pravidla, kontrakty a jejich regrese připrav přímo v repozitáři šablony s odpovídající dokumentací. Projektové URL, selektory, očekávání a integrace udržuj v implementaci. Pro převzetí používej ověřený vydaný tag.

## Implementace sady nových webových scénářů

U `SHOP-SEARCH-01` dolož zachovaný filtr i skutečné produkty po změně
kategorie a stránkování. Při zapnuté návaznosti spouštěj další průchod až
po kladném výsledku `UX-WIKI-01` pro stejné SKU. Chybějící údaje o značce
nebo kategorii můžeš doložit uloženým detailem se stejným SKU, včetně
snímku z předchozího běhu uvedeného v `prior_capture_ids`. Dodrž rozsah,
revizi, profil a čerstvost. Stav výpisu, dotazu a filtrů dolož při
aktuálním průchodu. [Návod k vyhledávání](docs/WEB_SEARCH.md)

U kontaktního formuláře `WEB-FORM-03` rezervuj korelaci před prvním
pokusem. Při nejasném výsledku dohledávej původní korelaci čtecím GETem.
[Obnova výsledku formuláře](docs/WEB_AUDIT.md#obnova-výsledku-kontaktního-formuláře)
V rozděleném průchodu použij `WEB-FORM-05` pro webový pokus a
`WEB-FORM-06` pro příjem. Čtení vyžaduje ukončený webový krok a
trvalou rezervaci korelace. Při nejasném výsledku zachovej jednu
rezervaci a dohledávej stejnou korelaci u izolovaného příjemce.

U registrace odděl průchod bez odeslání (`SHOP-REG-01`), přezkum ochrany
účtu (`SHOP-REG-02`) a izolovaný test s odesláním (`SHOP-REG-03` nebo
`SHOP-REG-04`). Odesílej jen v prostředí `test` přes schválený loopback
příjemce a izolovanou schránku. Po úspěchu `SHOP-REG-04` ověř podle stejné
korelace nezávisle účet v backendu (`SHOP-REG-05`) a doručení ověřovací
zprávy (`SHOP-REG-06`). Po nejasném výsledku zkontroluj skutečný stav
podle korelačního ID. [Převzetí registračních scénářů](docs/WEB_REGISTRATION.md)
Aktivační odkaz použij v `SHOP-REG-07` pouze po splnění `SHOP-REG-05`
a `SHOP-REG-06` ve stejném běhu. Vyžaduj schválenou loopback cestu,
izolovanou schránku a stejný účet před a po aktivaci. Při přerušení
ověř stav účtu podle korelace. Aktivační odkaz ani token do důkazů neukládej.

U slevových kódů dolož dopad na cenu pomocí `SHOP-PROMO-01` a čerpání
trvalého limitu pomocí `SHOP-PROMO-02` v prostředí `test`. Serverovou
část uvolni až po kladném výsledku webové kontroly ve stejném běhu.
Ověř jedno čerpání u potvrzené objednávky a odděleně neplatný kód
a opuštěný košík.
[Převzetí testu slevových kódů](docs/WEB_PROMOTIONS.md)

U rezervace skladu zkontroluj košík pomocí `UX-WIKI-03` a po jeho
kladném výsledku ve stejném běhu ověř `SHOP-STOCK-01` v prostředí
`test`. Dolož množství a uvolnění po odebrání i po expiraci ve dvou
testovacích košících. [Převzetí testu rezervace](docs/WEB_STOCK_RESERVATION.md)

U běžné objednávky odděl průchod před potvrzením (`UX-WIKI-05`) a
ověření objednávky v izolovaném prostředí `test` (`SHOP-ORDER-01`).
Podle korelace ověř stav před potvrzením a jednu objednávku po potvrzení.
Dolož režim platby, absenci externí expedice a právě jedno potvrzení
ve zkušební schránce. [Převzetí testu běžné objednávky](docs/WEB_ORDER.md)
V rozděleném průchodu použij `SHOP-ORDER-02` pro webové potvrzení.
Po jeho úspěchu ověř nezávisle backend a platbu (`SHOP-ORDER-03`)
a potvrzení ve schránce (`SHOP-ORDER-04`) pro stejnou korelaci a ID.

U vratek ověř podmínky (`UX-WIKI-07`), průchod před odesláním
(`SHOP-RETURN-01`) a založení jedné vratky v izolovaném prostředí
`test` (`SHOP-RETURN-02`). Stav a následky před i po odeslání spojuj
s objednávkou a korelací konkrétního běhu. Štítek, schránka a refundace
použijí testovací integrace dle profilu. [Převzetí testů vratky](docs/WEB_RETURNS.md)
V rozděleném průchodu použij `SHOP-RETURN-03` pro webové potvrzení.
Po jeho úspěchu ověř nezávisle vratku, štítek a refundaci
(`SHOP-RETURN-04`) a potvrzení ve schránce (`SHOP-RETURN-05`)
pro stejnou korelaci a ID.

Před scénáře souhlasu zařaď `WEB-CONSENT-00` s projektovými selektory
a prefixy měřicích cookies. Navazující scénáře přeskoč při doložené
kombinaci měřicích cookies a chybějící nabídky souhlasu. Souhlas v
prohlížeči ověř scénářem `WEB-CONSENT-01`. V prostředí
`test` ověř odeslání odmítnutí pomocí `WEB-CONSENT-03`. Po kladném
výsledku ověř stejnou korelaci na serveru a blokaci analytiky pomocí
`WEB-CONSENT-04`. Starší profil může použít společný `WEB-CONSENT-02`.
[Převzetí testu serverového souhlasu](docs/WEB_CONSENT.md)

U analytiky odděl obsah události zachycené před odesláním
(`WEB-MEASURE-02`) a příjem v izolovaném prostředí `test` (`WEB-MEASURE-03`).
Ověř povolené parametry a korelaci, u příjmu dolož právě jednu událost
v testovacím kolektoru. [Převzetí testů analytiky](docs/WEB_ANALYTICS.md)
V rozděleném průchodu použij `WEB-MEASURE-04` pro webové odeslání a
`WEB-MEASURE-05` pro příjem až po jeho úspěchu ve stejném testovacím
běhu, se stejnou událostí, korelací a kolektorem.

U AI nákupů odděl průchod do potvrzení zákazníkem (`SHOP-AI-01`) a
objednávku v izolovaném prostředí `test` (`SHOP-AI-02`). Před potvrzením
ověř absenci objednávky, platby i expedice podle korelace. Důkaz o potvrzení
a objednávce připni k aktuálnímu běhu. [Převzetí testů AI nákupů](docs/WEB_AI_PURCHASE.md)
V rozděleném průchodu použij `SHOP-AI-03` pro potvrzení zákazníkem a
`SHOP-AI-04` pro backend až po jeho úspěchu ve stejném testovacím běhu,
se stejnou korelací a ID zákaznického potvrzení.

U e-shopových scénářů `SHOP-CURRENCY-01`, `SHOP-FX-01` a `SHOP-FX-02`
načti očekávaný ceník, zdroj kurzu, harmonogram a výpočet ze schváleného
projektového profilu. Ověřovateli předej připnuté pozorování z běhu a odkaz
na rozhodný zdroj. Výpočet i časovou kontrolu vyhodnocuje Python. LLM může
najít informaci v textu. Verdikt závisí na doloženém zdroji, kurzu a historii
importu. [Převzetí scénářů pro měny a kurzy](docs/WEB_PRICING.md)

Při zadání „zpracuj katalog“ načti aktuální katalog webových scénářů z odkazu dodaného v zadání nebo v dokumentaci projektu. Vyber všechna aktivní ID s podkladem označeným **Schváleno k implementaci**, která v cílové větvi šablony ještě nejsou implementovaná. Stav ve vydané verzi z katalogu porovnej se skutečným registrem, kódem a testy cílové větve. Pokud zadání výslovně omezuje rozsah, použij určenou podmnožinu. Zpracuj ji jako jednu sadu podle kroků níže. Přidej potřebné YAML, Python a kontroly Ověřovatele, spusť testy celé změny a pak předlož jeden závěrečný report. Podklad schválený v katalogu stačí k zahájení implementace.

Při nastavení prostředí Web Testera převezmi jméno z projektového profilu
a ověř schválenou adresu přes `environment.name` a `environment.origin`.
Pro scénáře s odesláním vyber prostředí `test` a ověř izolovaného příjemce.
[Nastavení prostředí](docs/WEB_AUDIT.md#jak-profil-pozná-testovací-prostředí)

Při setupu Web Testera využij zjištěné jazyky a měny pro použitelnost
scénářů. Kontroly více variant vyřaď jen při doložené jediné variantě.
Nakonfigurované očekávání více variant zachovej i při neúplném pokrytí.
Při prvním běhu nové instalace a při novém běhu po převzetí šablony vyžaduj
potvrzené varianty pro daný projekt a prostředí. Chybějící potvrzení předej
správci z `configuration_questions` po průzkumu, i při jednoznačném nálezu.
Testy založ až v novém běhu po potvrzení. Pro profil s
`preflight.features.commerce: false` vyžaduj jen jazyky.
Odpověď ulož do `preflight.confirmed_variants`
v projektovém profilu nebo jeho potvrzovacím YAML souboru pro dané prostředí.
Při českém nebo slovenském přesměrování ověř jazyk cílové odpovědi a drž
se povolených domén. [Automatická detekce v setupu](docs/WEB_AUDIT.md#automatické-vyřazení-kontrol-podle-jazyka-a-měny)

Při převzetí šablony do běžící instalace považuj konfigurační stránku za
volitelnou službu se samostatným spuštěním. Při zapojení použij frontu a
artefakty dané instalace, povol konkrétní projekty a prostředí a každému
přiřaď vlastní potvrzovací YAML. Při více instancích na jednom serveru nastav
každé vlastní lokální port. Soubor předávej přes `variant_config_path`
pouze při zakládání nových běhů. Rozpracované běhy dokonči s jejich připnutým
profilem. [Konfigurační stránka pro jazyky a měny](docs/WEB_AUDIT.md#konfigurační-stránka-pro-jazyky-a-měny)

Při přejímce Web Testera ulož pro každý zapnutý scénář jeho schválený výchozí rozsah a očekávání v projektovém profilu daného prostředí. Při běžném spuštění použij tento rozsah. Chybějící nastavení zachyť v přejímce a označ dotčený scénář jako NEOVĚŘENO.

Před prvním spuštěním Web Testera v implementaci a po každém převzetí nového tagu šablony proveď [kontrolu projektového profilu](docs/WEB_AUDIT.md#kontrola-projektového-profilu-před-během). Nejdřív dolož, které scénáře jsou povolené, které URL vybere každý scénář pro dané prostředí a podle čeho je vyhodnotí. Nová nebo změněná očekávání předlož ke schválení v projektovém PR. Náhled sám nesmí schválit změny konfigurace. Při povýšení Web Testera zahrň do projektové přejímky i [výchozí souběh fronty](docs/WEB_AUDIT.md#souběh-fronty-při-povýšení) a dolož skutečné přidělení prohlížeče, programového ověření a místního modelu na třech různých úlohách.

1. Přijmi celý seznam ID nebo soubor se scénáři jako jednu zakázku. Nejdřív projdi všechna ID proti katalogu, kódu a testům připnuté šablony. Urči, co už existuje, co lze převzít a co zbývá doplnit. Změny připrav na jedné pracovní větvi jako společný diff pro PR projektu.
2. Práci můžeš uvnitř rozdělit do bloků. Pokračuj celou sadou bez průběžného schvalování po blocích. Pokud jednotlivý scénář vyžaduje chybějící podklad nebo oprávnění, zdokumentuj překážku a pokračuj nezávislými scénáři. Schválení konkrétních vnějších akcí se řídí jejich oprávněními.
3. Použij jednu provozní frontu. Převzatou mapu, snapshot a záznamy interakcí využij při shodě kritéria, prostředí, profilu a požadované revize nebo čerstvosti. URL, selektory a očekávání eviduj v konfiguraci konkrétní implementace.
4. Spusť místní deterministické regrese. U nového kritéria dolož splnění, porušení a chybějící důkaz. Ověř celý průchod společnou frontou od Koordinátora přes Testera a Ověřovatele po zápis verdiktu.
5. Předlož jeden závěrečný report za celou sadu se stavem každého ID, důkazy, výsledky skutečně provedených testů a zbývajícími blokacemi. Obecně použitelné změny navrhni do samostatného PR šablony. Zastav se u společné přejímky. Push, sloučení a nasazení mají vlastní schválení.

## Povinná revize katalogu a architektury po každém PR šablony

Za tento krok odpovídá agent, který spravuje změnu šablony v Gitu a zakládá PR. Je to součást přípravy změny a vydání. Koordinátor provozního běhu zajišťuje frontu, předávky a výsledky běhu. Dokumentační revize se spouští při práci na PR a vydání. Platí pro každý PR do výchozí větve šablony. Před předáním PR uveď stav obou dokumentů a odkazy na ověřené revize. Pokud se funkční popis nemění, uveď, že byl porovnán s diffem, spolu s konkrétním PR a revizí kódu.

1. Po založení PR ověř číslo PR, cílovou větev, head commit, verzi kandidáta a jeho změny. Porovnej skutečný diff, interní testy a odpovídající části obou zdrojových dokumentů.
2. Aktualizuj [Katalog webových scénářů na Google Disku](https://drive.google.com/file/d/1oxtREfl2mALJiiwMYUOoCoXREBuhgqnE/view). Dolož změněná ID, použitelnost, požadavky na důkazy a nastavení, validace a stavy. U počtů rozliš katalogová ID, obslužné úlohy a skutečně provedené nebo ověřené kontroly.
3. Aktualizuj [Univerzální multi-agentní šablonu V2 na Google Disku](https://docs.google.com/document/d/15YOjqRmqmkVBFx2tcqvipMKE_zde2t-bk4jkvHAG0HA/edit). Zapiš ověřený dopad na společný tok, kontrakty, frontu, důkazy a report podle skutečného rozsahu změny. Vlož stručnou revizi s datem, verzí kandidáta, head commitem, odkazem na PR a odkazy na konkrétní soubory kódu. Rozsah revize drž u aktuální změny.
4. Po změně head commitu znovu porovnej dotčené sekce. Po sloučení a schváleném vydání ověř vydaný tag i commit. Teprve poté označ revizi jako vydanou a doplň odkazy na Release a odpovídající revizi kódu.
5. Ověř zápis otevřením obou dokumentů. Pokud dokument nelze aktualizovat, zaznamenej konkrétní překážku a stav kroku v předání PR. Při reportování rozliš revizi dokumentace, sloučení a vydání.

## Evidence a předání

- Každou závěrečnou odpověď hlavní relace zakonči jedním strojově čitelným řádkem pro audit bez formátování Markdown. Příklad: `AUDIT stav=hotovo overeni=proslo opravy=0 akce=delegovani,analyza,overeni`.
- Hodnoty `stav` jsou `hotovo`, `vraceno`, `blokovano` a `ceka_na_vstup`. Hodnoty `overeni` jsou `proslo`, `neproslo`, `nelze_overit` a `neprovedeno`. Přímou jednoduchou práci bez požadavku na ověřovatele můžeš vykázat jako `hotovo` s `neprovedeno`. Uveď skutečný počet opravných kol od 0 do 2.
- Do `akce` uveď hodnoty z `cteni,analyza,delegovani,overeni,oprava,priprava_zmeny,zmena_souboru,odeslani,nasazeni` nebo `zadna`. Uveď pouze provedené akce. Ohlášenou změnu či externí operaci vykazuj po doložení jejího provedení.
- Hooky ukládají minimální audit do `.runs/<session_id>/audit.jsonl`. V chatu uveď provedené kontroly, důkazy, překážky a výstup. Podrobný audit můžeš na požádání uložit do `.runs/<run_id>/audit.md` po schválení zápisu.

## Přenositelnost modelu a obnova práce

- Změna poskytovatele nebo modelu zachová role, předávky, výstupní kontrakty, rozhodování o opravách a evidenci auditu. Volbu modelu drž v adaptéru. Při přejímce pokryj stejnou předávku dvěma modely nebo řízenými odpověďmi adaptérů.
- Koordinátor zapisuje do deníku převzetí, předávku, výsledek, překážku, opravu a dokončení. Hlášení do hlavního chatu lze konfigurovat samostatně. Změna nastavení hlášení zachová zápis do deníku.
- Po zastavení, restartu nebo vyčerpání limitu pokračuj se stejným schváleným zadáním od posledního trvale uloženého kroku. Před obnovou ověř, že stejný úkol právě neběží a výsledek ještě není hotový. Výslovné zastavení vyžaduje pokyn k pokračování. Spotřebované schválení ani již provedený vnější účinek se při obnově nepoužije znovu.
- Návazný specialista dostane původní důkazy spolu s výstupem po kladném ověření. Při opravě odděl chybějící důkaz od doloženého rozporu a znovu ověř pouze dotčené položky spolu s kritérii, která na nich závisejí.

## Fronta se závislostmi

- Koordinátor čte připravené položky v pořadí schváleného seznamu. Závislost na ověřeném výstupu čeká na kladný verdikt. Koordinátor mezitím může přidělit jinou připravenou položku.
- Souběh omez podle prostředí a počtu dostupných specialistů. Jeden dispečer vybírá napříč schválenými vstupy až při uvolnění role. Položky mají vlastní stabilní ID, report a kontrolní body. Dvě nezávislé položky s různými rolemi mohou pracovat současně.
- Po zastavení nebo dosažení limitu nepřiděluj další práci. Při obnově načti již uložené výsledky a kladné verdikty. Pokračuj pouze v rozpracovaných položkách a uvolni čekající položky po splnění závislostí.
- Návrh a místní příklad výběru připravených položek jsou v [šabloně fronty](templates/queue.md).

## Návaznost mezi seznamy a kapacita předávek

- Schválený seznam vymezuje konkrétní vstup práce. Uzavření seznamu ponechá ověřené výstupy dostupné pro další schválené položky. Návaznost mezi seznamy odkazuje na ID původní položky a její aktuální ověřený report.
- Kapacitu role drž jen po dobu její předávky. Po odevzdání výstupu koordinátor uvolní specialistu a předá výstup Ověřovateli. Zpracování dalšího zdroje, ověřování předchozího výstupu a práce s jiným ověřeným podkladem tak mohou běžet souběžně.
- Používej oddělené zámky pro převzetí položky a kapacitu role. Zpracování položky nesmí zamknout celý vstup. Uvolnění kapacity role zachová stav původní položky. Kladný verdikt uvolní závislou práci se stejným ID.
