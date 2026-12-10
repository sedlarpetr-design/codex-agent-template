# Společné webové kontroly v šabloně

[Nastavení a přejímka měn a kurzů e-shopu](WEB_PRICING.md)

[Registrace bez odeslání a izolovaná testovací registrace](WEB_REGISTRATION.md)

[Vyhledávání, filtry a stránkování v e-shopu](WEB_SEARCH.md)

[Checkout před potvrzením a běžná objednávka v prostředí test](WEB_ORDER.md)

[Slevové kódy a čerpání limitu v prostředí test](WEB_PROMOTIONS.md)

[Rezervace skladu a uvolnění rezervovaných kusů](WEB_STOCK_RESERVATION.md)

[Žádost o vrácení před odesláním a založení vratky v prostředí test](WEB_RETURNS.md)

[Připravenost na AI nákupy a izolovaná testovací objednávka](WEB_AI_PURCHASE.md)

[Analytické události před odesláním a doručení v prostředí test](WEB_ANALYTICS.md)

[Předběžná kontrola cookies, odmítnutí a serverové ověření](WEB_CONSENT.md)

Nainstaluj volitelné závislosti příkazem `python -m pip install -e ".[web-audit]"`.
Pro místní prohlížečové testy přidej `python -m playwright install chromium firefox`.
Pro test smíšeného obsahu musí být na PATH také OpenSSL.
Jednotkové testy se spouštějí příkazem
`python -X utf8 -m unittest discover -s testing/tests -v`.

## Pořadí ve společné frontě

1. Plošný běh může získat inventář a HTML přes `discover_map` ze zadaných
   adres a sitemap. Potom zavolá `enqueue_map` s inventářem, stavem,
   zdrojem a pokrytím podle projektu. Po dokončení se ID mapové úlohy předá
   `enqueue_capture`. Původní sada URL, změny a `map_ref` zůstanou v artefaktu.
   Pro přímý seznam URL lze použít `enqueue_capture` bez mapy.
2. Požadavky všech scénářů stejného běhu pošli společně do `enqueue_capture`.
   Sloučí se podle URL a profilu. Souběžné stejné požadavky sdílí jednu úlohu.
   Pro pozdější rozšíření předej předchozí ID v `prior_capture_ids`. Doklad z
   mapování a opětovně použité soubory musí odpovídat rozsahu a čerstvosti.
   Projektový profil `SHOP-SEARCH-01` může pro produktové detaily uvést
   ID předchozích sběrů z `capture.job_id` v reportu. Podmínky uvádí
   [návod k vyhledávání](WEB_SEARCH.md#opětovné-použití-uložených-detailů).
3. Vyber konkrétní katalogová ID podle projektového profilu. Společný registr
   [webových scénářů](../core/web_audit/scenarios.yaml) obsahuje testovací
   scénáře s ověřovacími kritérii a obslužné kroky pro mapování a sběr.
4. Pro položky s ověřovacími kritérii používá hostitel `enqueue_catalogue` a
   předá mapu vybraných ID a jejich nastavení. `catalogue_results` vrátí
   výsledky pod stejnými ID a u nevybraných položek stav `NESPUŠTĚNO`.
   Projekt dodá očekávání, podmíněná kritéria a skutečná pozorování.
   Report uvádí katalogové ID a důkaz ke každému ověřenému kritériu.
   `enqueue_interaction` dovoluje více ověřením sdílet jeden kompatibilní
   záznam podle prostředí, běhu, profilu, akce a očekávání. Test odeslání
   vyžaduje izolovaného příjemce, potvrzené oprávnění a korelační ID.

### Závislosti mezi rozdělenými scénáři

Při přejímce zkontroluj plán ve frontě. Tabulka shrnuje vazby ve frontě Web Testeru.

| Oblast | Scénáře | Podmínka pokračování |
| --- | --- | --- |
| Rezervace skladu | `UX-WIKI-03` → `SHOP-STOCK-01` | Serverová kontrola vyžaduje `SPLNĚNO` u webového košíku ve stejném běhu. |
| Slevové kódy | `SHOP-PROMO-01` → `SHOP-PROMO-02` | Serverová kontrola vyžaduje `SPLNĚNO` u webového scénáře ve stejném běhu. |
| Souhlas | `WEB-CONSENT-03` → `WEB-CONSENT-04` | Serverová kontrola vyžaduje `SPLNĚNO` u odeslání pro stejný subjekt, korelaci a běh. Pokud je vybraný `WEB-CONSENT-00`, navazující kontroly čekají na jeho dokončení a přeskočí se při doložených měřicích cookies bez nabídky souhlasu. |
| Produktové vyhledávání | `UX-WIKI-01` → `SHOP-SEARCH-01` | Při `requires_product_search: true` čeká prohlížečový průchod na kladný výsledek pro stejné SKU. |
| Jazyky | `UX-LANG-02A` → `UX-LANG-02B` až `02F` | Navazující testy čekají na matici dvojic a vyhodnotí dostupné podklady. `UX-LANG-02E` s `language.requires_data: true` navíc čeká na `UX-LANG-02D`. |
| Registrace | `SHOP-REG-04` → `SHOP-REG-05` a `SHOP-REG-06` | Dvě nezávislé čtecí kontroly čekají na `SPLNĚNO` z webového odeslání ve stejném testovacím běhu a se stejnou korelací. Průchod bez odeslání `SHOP-REG-01` a společná varianta `SHOP-REG-03` se spouštějí samostatně. [Konfigurace registrace](WEB_REGISTRATION.md). |
| Aktivace účtu | `SHOP-REG-05` a `SHOP-REG-06` → `SHOP-REG-07` | Otevření odkazu vyžaduje `SPLNĚNO` u obou kontrol ve stejném testovacím běhu a se stejnou korelací. Test ověří přechod stejného účtu z `pending_verification` do `active`. [Konfigurace aktivace](WEB_REGISTRATION.md#aktivace-přes-ověřovací-e-mail). |
| Běžná objednávka | `SHOP-ORDER-02` → `SHOP-ORDER-03` a `SHOP-ORDER-04` | Backend a schránka čekají na `SPLNĚNO` z webového odeslání ve stejném testovacím běhu, se stejnou korelací a ID objednávky. `UX-WIKI-05` a společná varianta `SHOP-ORDER-01` se spouštějí samostatně. [Konfigurace objednávky](WEB_ORDER.md). |
| AI nákup | `SHOP-AI-03` → `SHOP-AI-04` | Backend čeká na `SPLNĚNO` u zákaznického potvrzení ve stejném testovacím běhu, se stejnou korelací a ID potvrzení. Průchod bez odeslání `SHOP-AI-01` a společná varianta `SHOP-AI-02` se spouštějí samostatně. [Konfigurace AI nákupů](WEB_AI_PURCHASE.md). |
| Vratky | `SHOP-RETURN-03` → `SHOP-RETURN-04` a `SHOP-RETURN-05` | Backend a schránka čekají na `SPLNĚNO` z webového odeslání ve stejném testovacím běhu, se stejnou korelací a ID vratky. Průchod bez odeslání `SHOP-RETURN-01` a společná varianta `SHOP-RETURN-02` se spouštějí samostatně. [Konfigurace vratek](WEB_RETURNS.md). |
| Analytika | `WEB-MEASURE-04` → `WEB-MEASURE-05` | Kolektor se ověří po `SPLNĚNO` u webového odeslání ve stejném testovacím běhu, se stejnou korelací, konfigurací události a příjemcem. Zachycení bez odeslání `WEB-MEASURE-02` a společná varianta `WEB-MEASURE-03` se spouštějí samostatně. [Konfigurace analytiky](WEB_ANALYTICS.md). |
| Kontaktní formulář | `WEB-FORM-05` → `WEB-FORM-06` | Čtení u příjemce čeká na ukončení webové úlohy ve stejném běhu a na trvalou rezervaci korelace. Funguje i po přerušeném pokusu nebo ztraceném potvrzení. [Konfigurace rozděleného formuláře](#samostatné-odeslání-a-kontrola-příjemce). |

Pro pasivní sběr a zpracování doložených pozorování slouží připravený
obslužný modul `core.web_audit.worker:handle`. Nastav absolutní adresář
`CODEX_WEB_AUDIT_ARTIFACTS` a spusť vstup `core.queue_lifecycle` s tímto modulem.
Pro jiný prohlížeč nebo viewport zadej pojmenovaný profil v `scope.browser_profiles`.

Hostitel volá `handle_job` v rámci běžného obslužného modulu koordinátora.
Pro sběr dodá `collect(scope, url, profile, kinds)`, pro odvozené pozorování
`observe(payload, manifest)` a podle potřeby důvěryhodný `interact`.
`resolve_artifact` ověřuje otisk požadovaného souboru ze snapshotu.
Závazný manifest žije v dokončené úloze SQLite, takže expirovaný token nemůže
uvolnit navazující kontroly. Artefakty jsou uloženy pod otiskem obsahu.

S adaptérem `http_collect` lze pořídit HTTP metadata, zdrojové HTML a přílohy.
`browser_collect` obstará zdrojové HTML i DOM ze stejné navigace, případně
snímek. Volání prohlížeče host omezuje schválenými URL, cestami, časem a
počtem požadavků. Nestandardní port vyžaduje výslovné povolení. Přesměrování v prohlížeči se zaznamenají jako mezera ve
sběru. Pro vyhodnocení řetězce přesměrování použij HTTP adaptér. Projekt
odpovídá za oddělení prostředí, prohlížečových profilů a odstranění tajemství
ze zdrojových podkladů.

Webový audit přebírá projektové `llm_routing.defaults` a případná přepsání
v `llm_routing.roles.verifier_content`. Nastavení `verification.llm_check: false`
nebo poskytovatel `none` obsahové ověření vypne. Poskytovatel `local` používá
Ollamu na loopback adrese podle `endpoint`. Výchozí adresa je `127.0.0.1:11435`.
Ověřovatel používá model a limit role pro kritéria označená `content_review`
s operátorem `content`, očekáváním a uloženým textovým důkazem.
Deterministická kritéria se vyhodnocují kódem.

## Odmítnutí souhlasu

Pro `WEB-CONSENT-01` lze použít interakci `reject_consent` nad společným
snapshotem. Deskriptor obsahuje zachycenou URL, profil, prostředí a ID běhu.
V `expected` uveď `reject_selector`, `rejected_state_selector` a případně
`measurement_cookie_prefixes`. C1 ověřuje viditelný stav odmítnutí po
obnovení stránky. C2 ověřuje jen zadané měřicí cookies na cílovém hostiteli.
Bez seznamu prefixů zůstane C2 neověřené. Širší měření potřebuje další důkaz.

## Klávesnicový a víceprohlížečový průchod

V interakci `keyboard_journey` pro `UX-WIKI-09` zadej do
`expected.checkpoints` klávesu, selektor očekávaného prvku a případně
`focused: true`. Položky s `goal: destination` a `goal: exit` dokládají
dosažení cíle a možnost odejít. Viditelný indikátor fokusu vyžaduje
samostatný důkaz.

Pro `WEB-UX-01` použij `cross_browser_journey` se stejnými body průchodu
a seznamem `expected.browser_profiles`. Nastav v rozsahu alespoň dva
různé prohlížečové enginy. Důkaz obsahuje konfiguraci, verzi prohlížeče,
záznam dosažených stavů a snímek.

## Plošná měření

Deterministické kritérium může použít vazbu `each_mapped_page` s měřením
a očekávanou hodnotou `equals`. Sběr automaticky načte URL z připnuté mapy.
`content_selector` vymezí obsahové stránky. Report uvádí počet prohlédnutých
stránek, neověřené URL a nálezy s důkazem. Pro hierarchii H1–H6 použij
`html.heading_sequence_valid`. Titulky a popisy lze zkontrolovat pomocí
selektorů a jejich počtu.

## Plošné přepínání jazyků

Pro `UX-LANG-01` použij variantu `mapped`, připnutou mapu a v rozsahu
seznam `content_languages`. Výchozí interakce klikne na viditelný odkaz
ke každé očekávané jazykové variantě. Volitelný `switcher_selector`
omezí hledání na přepínač a `identity_selector` vymezí viditelný obsah
na cíli. Report uvede zdrojovou URL, očekávaný cíl, skutečnou URL, jazyk
a důkaz pro každý směr. Chybějící očekávaná cílová URL zůstane neověřená
v praktickém průchodu.

## Významové porovnání jazyků

Scénář `UX-LANG-02` načte HTML všech URL z připnuté mapy. Potřebuje
obsahové stránky s deklarovaným jazykem a vazbami na odpovídající verze.
Rozsah může určit `content_languages` a `content_selector`. C1 ověřuje
dostupnost odpovídajících polí. C2 porovná význam uložených textů přes
stejné projektové `llm_routing` jako ostatní obsahová kritéria. Použij
operátor `content` a popis skutečného očekávání. Nezachycené jazykové
varianty a příliš dlouhé texty se evidují jako nedostatečný důkaz.

## Automatické vyřazení kontrol podle jazyka a měny

Běh s blokem `preflight` při mapování prohledá veřejně dostupné HTML v
rozsahu projektu. Jazyky čte z atributu `lang`, odkazů `hreflang` a
rozpoznaných přepínačů a HTTP hlavičky `Content-Language`. Pokud mapování
zatím neprokázalo více variant a rozpozná češtinu, slovenštinu nebo povolený
host s koncovkou `.cz` či `.sk`, porovná dva požadavky na vstupní stránku
s `Accept-Language: cs-CZ` a `Accept-Language: sk-SK`. Sleduje jazyk
odpovědi, cílovou adresu a přesměrování v povoleném rozsahu. Odlišná trasa
bez doloženého druhého jazyka zůstává nejednoznačná. Výsledek je v
`site_variants.languages.locale_probes`.

Měny zjišťuje z údajů `priceCurrency` v JSON-LD
a HTML, metadat produktových cen, `data-currency` a možností měnových
přepínačů. Samotný symbol ceny k určení měny nestačí.

Při doloženém jednom jazyku vyřadí `UX-LANG-01`, `UX-LANG-02`,
`UX-LANG-02A` až `UX-LANG-02F` a `AI-SEARCH-04`. Při doložené jedné měně
vyřadí `SHOP-CURRENCY-01`, `SHOP-FX-01` a `SHOP-FX-02`. Kontroly
formátování, čistoty textu či ceny na nákupní cestě mají význam i pro
jednu variantu. Důvod vyřazení a zjištěná hodnota se zapíšou do reportu
jako `not_applicable` s důvodem `single_language` nebo `single_currency`.
Pro vyřazené scénáře se neplánuje vlastní sběr ani modelové vyhodnocení.

Když chybí důkaz, mapa nedoběhne nebo přepínač nelze z HTML vyhodnotit,
scénáře zůstávají v plánu. Jazyk či měnu dostupnou až po přihlášení nebo
po akci v prohlížeči nemusí setup ze statického HTML zjistit. Očekávané
varianty lze předat v rozsahu běhu. Pokud projekt očekává více variant,
setup scénáře zachová i tehdy, když na webu objeví jen jednu. Při vynechání
`content_languages` sestaví matici z automaticky nalezených jazyků.

```yaml
# volitelná očekávání v scope
content_languages: [cs, en]
content_currencies: [CZK, EUR]
```

Důkazy a stav detekce jsou v `site_variants` v artefaktu setupu.

### Ruční potvrzení jazyků a měn

Při prvním běhu nové instalace a při prvním nově založeném běhu po
převzetí šablony ověř potvrzené varianty pro konkrétní projekt a prostředí.
Pokud chybí, běh s `preflight` dokončí průzkum a zobrazí povinnou výzvu
i při jednoznačném nálezu. Plán má stav `configuration_required` a
testovací úlohy se založí až v novém běhu po potvrzení. Seznam čekajících
scénářů a výzvy jsou v plánu a v případném reportu. Nastavení může být
předem schválené v projektovém profilu nebo potvrzovacím YAML souboru.
U dříve založených běhů platí původně připnutý profil.

```yaml
preflight:
  website_type: shop
  confirmed_variants:
    languages: [cs, sk]
    currencies: [CZK]
```

Potvrď úplný seznam pro toto prostředí. Každý seznam lze potvrdit samostatně.
Na webu, který nemá používat měnové scénáře, výslovně nastav
`preflight.features.commerce: false`. Pak se požaduje jen potvrzení jazyků.
Potvrzení jediné varianty umožní vyřazení kontrol více variant i při
nedostatečném automatickém pokrytí. Pokud potvrzení odporuje zjištěným
nebo dříve nakonfigurovaným variantám, setup zobrazí výzvu znovu.
Po dokončeném vstupním nastavení rozpor zachová příslušné scénáře v plánu.

#### Konfigurační stránka pro jazyky a měny

Základní konfigurace zůstává v projektovém profilu předávaném při
spuštění. Pro každý projekt a prostředí urči ve stejném repozitáři samostatný
projektový soubor, například `config/web-tester/test.variants.yaml`.
Stránka do něj uloží `preflight.confirmed_variants` a historii změn.
Každý záznam nese uživatele, čas v UTC, zdrojový běh, otisk jeho důkazu,
původní seznam a potvrzený seznam. SQLite slouží ke čtení běhů a jejich
odkazů na artefakty. Změnu konfigurace zkontroluj v projektovém PR.

Lokálně spusť stránku se stávající databází fronty a kořenem artefaktů.
Heslo operátora předej přes `CODEX_WEB_VARIANTS_PASSWORD`. Pro více
prostředí zopakuj argument `--scope` vždy s jiným souborem. Archivované
běhy zpřístupní volitelný argument `--archive` s cestou ke stávající databázi archivu.

```sh
python -m core.web_audit.variant_admin --database data/hot.db --artifacts artifacts/web-tester --operator petr --scope shop test config/web-tester/test.variants.yaml
```

Stránka je na `http://127.0.0.1:8765/` a vyžaduje přihlášení operátora.
Zobrazuje dokončené průzkumy a související výzvy jen pro povolené projekty
a prostředí. Jazyky a měny potvrzuj samostatně. Stránka použije běžnou
validaci a upozorní na nesoulad se zdrojovým průzkumem nebo se souběžnou
úpravou souboru.

Projektový spouštěč předá při příštím běhu cestu ke stejnému schválenému
souboru a použije profil s blokem `preflight`. Potvrzený seznam se vloží do `preflight.confirmed_variants`
jen pro příslušnou dimenzi. Běh připne výslednou konfiguraci ke svým
artefaktům.

```python
enqueue_profile(
    queue, scope, profile,
    variant_config_path=project_root / "config/web-tester/test.variants.yaml",
)
```

Začlenění stránky do širšího projektového portálu zůstává samostatný úkol.

## Kontrola projektového profilu před během

Před prvním použitím a při každém povýšení šablony ověř odděleně projektové
profily pro testovací a ostré prostředí. Porovnej povolená katalogová ID,
varianty, povinné vstupy a očekávání s novou verzí šablony. Adresy a
očekávání ze zkušebních dat patří do samostatného smoke profilu.

### Jak profil pozná testovací prostředí

V projektovém profilu ulož název prostředí a jeho origin, tedy protokol,
hostitele a případně port. Testovací a produkční profil spravuj samostatně.
Při volání `enqueue_profile` hostitel předá zvlášť `scope` a `profile`.

```yaml
# scope předaný hostitelem
site_id: shop
run_id: test-2026-12-09
environment: test
primary_url: http://127.0.0.1:8080/
allowed_hosts: [127.0.0.1]
allowed_ports: [8080]
```

```yaml
# profil testovacího prostředí
environment:
  name: test
  origin: http://127.0.0.1:8080
```

Před založením úloh Web Tester porovná jméno s `scope.environment`
a origin s `scope.primary_url`. U `WEB-FORM-03`, `WEB-FORM-05`,
`SHOP-REG-03` a `SHOP-REG-04`
porovná také adresu formuláře a příjemce POSTu. U `WEB-FORM-03`, `WEB-FORM-05` a
`SHOP-REG-03` porovná i adresu potvrzovacího endpointu. Čtecí endpointy
`SHOP-REG-05` a `SHOP-REG-06` musí ležet v povoleném loopback rozsahu běhu.
Stávající pravidla pro izolovaného příjemce platí dál. U `SHOP-AI-02`
Web Tester ověřuje důkaz ze stejného prostředí `test`. Izolaci platby
a expedice nastavuje projektový klient.

Starší profily bez bloku `environment` nadále používají `scope.environment`.
Nové projekty mohou tímto blokem zapnout kontrolu konkrétní adresy.
Hodnotu `test` přiděluje hostitel z důvěryhodné konfigurace projektu.

Při převzetí každého zapnutého scénáře ulož do projektového profilu
výchozí rozsah pro každé používané prostředí. Zapiš schválený seznam URL
nebo pravidlo výběru z mapy a očekávání potřebná pro verdikt. Při chybějícím
rozsahu předlož návrh v přejímce povýšení a ponech dotčený scénář
NEOVĚŘENO do doplnění konfigurace. Běžné spuštění použije uložený rozsah.
Jednorázový požadavek ho může zúžit bez změny uloženého profilu.

Pro každé zapnuté ID předlož náhled výběru URL. U přímého seznamu uveď
skutečné URL. U výběru z mapy uveď připnutý map_ref, pravidlo výběru,
konkrétní vybrané URL a chybějící povinné skupiny. U všech variant uveď,
které URL a očekávání jsou určené pro dané prostředí a která očekávání
chybí. Pokud je třeba zjistit strukturu filtrů nebo stránkování,
zdokumentuj kandidáty z povolené inventury či průchodu. Projekt potvrdí
zamýšlený canonical, indexovatelnost a další věcná očekávání.

Dosavadní schválené nastavení použij, pokud se jeho pokrytí a význam
při povýšení nezměnily. Změnu pravidla, rozsahu nebo očekávání předlož
v PR implementace s náhledem dopadu. Nový katalogový scénář vyžaduje
projektové zapnutí. Při chybějící konfiguraci označ dotčenou položku jako
NEOVĚŘENO a uveď konkrétní důvod. Nezávislé připravené kontroly mohou
pokračovat. Běh eviduje použitý profil, map_ref, je-li potřeba, a seznam
plánovaných i ověřených URL.

### Souběh fronty při povýšení

Při povýšení implementace Web Testera použij jako výchozí profil společné
fronty následující hodnoty. Ulož je v konfiguraci projektu, kterou předává
svému koordinátoru. Při změně zachovej ostatní schválené limity a nastavení obnovy.

```yaml
parallelism: 3
resources:
  browser: 1
  verify_cpu: 1
  llm: 1
roles:
  overovatel: 2
reserve_verify_cpu: true
```

Hodnoty platí pro celou frontu. Jeden prohlížečový test může běžet s jedním
programovým a jedním obsahovým ověřením jiných úloh. Python a Ollama jsou
dvě fáze stejné role `overovatel`, proto potřebují dva sloty role. Na jedné
úloze fáze dál navazují postupně. Rezervace CPU podrží prostor pro rychlá
programová ověření. Priorita scénáře řadí připravenou práci v rámci dostupných
slotů a nastavuje se zvlášť.

V projektovém PR k povýšení dolož, jakou konfiguraci koordinátor skutečně
načetl, a ověř místní zkouškou, že přidělí současně tři různé úlohy se zdroji
`browser`, `verify_cpu` a `llm`. Použij řízenou náhradu modelu. Odchylku
kvůli kapacitě hostitele zapiš a ověř v témže PR. Tato změna nastavení patří
do postupu povýšení projektu, který používá Web Tester.

## Místní přejímka sady

Připrav projektový slovník scénářů pomocí `core.web_audit.profile.enqueue_profile`.
Profil určí variantu, očekávání a požadavky na interakci nebo měření pro
jednotlivá ID. Fronta sdílí mapu a snapshot a sestaví katalogový report.

Přejímku spustíš příkazem:

```text
python -X utf8 -m unittest discover -s testing/tests -p "test_web_audit_acceptance.py" -v
```

Místní průchody pokrývají zvolenou variantu 33 scénářů. Doplňuje je
samostatná zkouška `UX-LANG-02` s řízenou odpovědí obsahového ověření.
Pro plný rozsah zkontroluj, že prohlížečové testy nebyly přeskočené
a že byl dostupný i Firefox a OpenSSL. Projektová přejímka doplní povinné varianty,
selektory, jazykové adresy, rozpočty a konkrétní důkazy. Automatické
odeslání testovacího formuláře v této šabloně používá jediný povolený POST
na izolovaném loopback přijímači a kontroluje korelační potvrzení.

### Obnova výsledku kontaktního formuláře

Pro `WEB-FORM-03` nastav prostředí `test`, příznaky
`profile_context.authorized_test_form` a `profile_context.isolated_recipient`
a jedinečné syntetické `profile_context.correlation_id`. Formulář, adresa
POSTu a `interaction.expected.receipt_url` musí mít stejný loopback origin.
Na potvrzovací adrese vystav čtecí GET s parametrem `correlation_id` a
odpovědí JSON obsahující totéž ID a skutečný počet přijetí `count`.

Fronta před otevřením prohlížeče uloží rezervaci podle `site_id` a
korelačního ID. Rezervace přetrvá pád, další běh i archivaci úlohy v dané
databázi. Po nejasném výsledku dohledej původní korelaci u izolovaného
příjemce. Další běh se stejnou korelací pouze přečte potvrzení a může
doložit příjem v C2. Vizuální potvrzení v C1 vyžaduje samostatný důkaz
z prohlížeče. Pokud čtecí endpoint příjem ještě nedoloží, report uvede
`form_submission.status: outcome_unknown`. Pro nový záměr použij nové
korelační ID.

Lokální přejímka je v `testing/tests/test_web_contact_form.py`.

#### Samostatné odeslání a kontrola příjemce

`WEB-FORM-05` vyhodnotí HTTP odpověď jednoho povoleného testovacího
POSTu a potvrzení ve webu. `WEB-FORM-06` čte pouze původního izolovaného
příjemce. Čeká na ukončení `WEB-FORM-05` ve stejném běhu a vyžaduje
trvalou rezervaci stejného webu a korelace. Při ztraceném potvrzení ve
webu nebo obnově přerušené úlohy může příjem doložit samostatně. Znovu
spuštěný profil se stejnou korelací používá pouze čtení.
Restart služby vyžaduje předchozí výslovný souhlas uživatele.

```yaml
environment:
  name: test
  origin: http://127.0.0.1:8080
scenarios:
  WEB-FORM-05:
    url: http://127.0.0.1:8080/form
    applicable:
      C1: {operator: eq, expected: true}
      C2: {operator: eq, expected: true}
    profile_context:
      authorized_test_form: true
      isolated_recipient: true
      correlation_id: contact-fixture-001
    interaction:
      action: isolated_form_submission
      expected:
        post_url: http://127.0.0.1:8080/post
        receipt_url: http://127.0.0.1:8080/receipt
        correlation_selector: '#correlation'
        submit_selector: '#submit'
        confirmation_selector: '#confirmation'
        confirmation_text: Zpráva přijata
  WEB-FORM-06:
    applicable:
      C1: {operator: eq, expected: true}
```

Testovací formulář posílá `application/x-www-form-urlencoded` s právě
jedním polem `correlation_id` pro danou korelaci. Čtecí endpoint vrací JSON
s `correlation_id` a počtem `count`. Počítá všechny zprávy pro korelaci.
`WEB-FORM-06` vyhodnotí jedno přijetí jako `SPLNĚNO` a duplicitu jako
`NESPLNĚNO`. Pokud je POST doložen a příjemce vrátí nulu, výsledek je
`NESPLNĚNO`. Při obnově po nejasném výsledku je nula `NEOVĚŘENO` a
stav je `outcome_unknown`. Chybějící nebo cizí odpověď zůstává
`NEOVĚŘENO`. Důkaz o příjmu ukládá jen korelaci a počet.

`WEB-FORM-01` a `WEB-FORM-02` lze použít samostatně pro průchod
a validaci. Stávající profil může dál použít `WEB-FORM-03` jako
společnou variantu. Pro jednu korelaci ve stejném běhu vyber buď
`WEB-FORM-03`, nebo `WEB-FORM-05` s navazujícím `WEB-FORM-06`.

## Zdroj katalogu

- [Katalog webových scénářů](https://drive.google.com/file/d/1oxtREfl2mALJiiwMYUOoCoXREBuhgqnE/view)

- [x] Pro kandidáta v2.10.0 byl sdílený katalog na Google Drivu
  aktualizován podle [PR #23](https://github.com/sedlarpetr-design/codex-agent-template/pull/23).
  Obsahuje 94 testovacích ID, dvě obslužná ID a závislosti mezi webovými
  a serverovými kontrolami.
- [ ] Při dalším předání promítnout nové změny z registru šablony do
  sdíleného katalogu.

## Schválené scénáře s projektovými důkazy

Sada katalogu přidává 18 ID do stejné fronty. Profil zapíná konkrétní scénáře v
`scenarios` a pro každý určuje `applicable`, zdroj měření a očekávání.
Scénář pracující pouze s uloženými důkazy nepotřebuje novou mapu ani prohlížeč.
URL a profil pro živá měření určuje projekt. Seznam měření může využít
jeden společný snapshot. Podmíněné kritérium vynech jen tehdy, když podle
schváleného profilu pro daný rozsah neplatí.

| ID | Co musí projekt dodat |
|---|---|
| UX-WIKI-03 | Záznam místního průchodu košíkem, položky, množství, ceny a režim DPH. |
| UX-WIKI-04 | Záznam dostupných způsobů dopravy, odběrného místa, ceny a obou termínů. |
| UX-WIKI-05 | Záznam izolovaného průchodu, nabízené možnosti, rozpis ceny a doložený koncový krok před objednáním. |
| UX-WIKI-07 | Podmínky vrácení pro určený trh a jejich uložené výřezy. |
| UX-L10N-01 | Pseudolokalizovanou variantu a důkaz čitelnosti a použitelnosti pro každý zapnutý profil. |
| UX-L10N-02 | Vykreslené hodnoty a jejich referenční čísla, měny a formáty. |
| AI-SEARCH-01 | Uloženou odpověď a časově srovnatelnou referenci varianty, ceny a dostupnosti. |
| AI-SEARCH-02 | Uložené tvrzení, citaci podle profilu a odpovídající výřez zdroje. |
| SEO-VIS-01 | Párové exporty CSV s přehledem filtrů a jednoznačnou vazbou dotazu a URL. Google a Bing se evidují odděleně. |
| AI-SEARCH-03 | Schválené dotazy a uložené odpovědi nebo exporty s jednotkami každého poskytovatele. |
| SEO-TECH-05 | Rozsah URL nebo přiřazenou mapu, očekávaný absolutní canonical, pravidla indexovatelnosti a případné odkazy. Použij měření ze snapshotu. |
| SEO-LOCAL-01 | Referenční údaje a uložené hodnoty z webu a veřejného profilu. |
| SHOP-PRICE-01 | Shodnou identitu položky v jednotlivých krocích, referenční cenu a položkový rozpis. |
| SHOP-PROMO-01 | Záznam oddělených testovacích relací pro platný a neplatný kód. |
| SHOP-FEED-01 | Export v projektovém formátu CSV, klíč SKU a ověřené údaje webu pro stejný trh a období. |
| WEB-MEASURE-01 | Zachycenou událost a potvrzení příjemce s korelačním ID a počtem. Samotné odeslání nestačí. |
| WEB-MEASURE-02 | Správný obsah jedné zachycené události a nulový počet předaných událostí. |
| WEB-MEASURE-03 | Shodnou událost přijatou právě jednou schváleným testovacím kolektorem. |
| AI-SEARCH-04 | Matici schválených záměrů a jazyků a uloženou odpověď pro každou kombinaci. |
| AI-SEARCH-05 | Deklarovanou integraci, uloženou reakci na chybějící oporu a případný důkaz náhradní cesty. |

Sběr ze snapshotu nastav přes `measurements` a průchod přes existující
`interaction`. Pro uložené soubory použij `evidence_bindings`. Klíč případu
odpovídá například jazyku, období, zařízení nebo variantě. Ulož vstupy pod
kořen artefaktů daného běhu a připni jejich SHA-256. Hodnota odkazuje na
pole ve zdrojovém JSON, jednu řádku CSV nebo rozpis k přepočtu. Při chybě
souboru, neshodě otisku, chybějícím sloupci nebo nejednoznačném řádku důkaz
nepostačuje a výsledek je `NEOVĚŘENO`. Porovnávané hodnoty v záznamu musí
pocházet z měření. Údaj o přítomnosti důkazu sám o sobě kritérium nesplňuje.

```yaml
evidence_bindings:
  C2:
    cases:
      cz-mobile:
        file: source/cz-mobile.json
        sha256: "<hash souboru>"
        path: [product, price]
        operation: decimal
```

Očekávaná hodnota v příkladu má typ slovníku, například
`{cz-mobile: "500"}`. Pro jeden případ lze nastavit `scalar: true`.
Operace `decimal_total` počítá součet `amount × quantity` z pole položek.
Operace `csv_row` vyžaduje `match` s přesnými hodnotami klíčových sloupců a
`fields` se seznamem čtených sloupců. Oddělovač lze určit jako `delimiter`.
Chybějící řádek se nepřevádí na nulu. Obsahové kritérium s operátorem
`content` předává podklady existující druhé vrstvě Ověřovatele. Pro lokální
obsahové posouzení nastav textový výřez jako skalární hodnotu.

Projekt zajišťuje sběr podle svého prostředí. Tato sada nemá vlastní
přihlášení do konzolí vyhledávačů, odesílání dotazů externím AI službám ani
univerzální konektory pro checkout, produktové feedy a potvrzení analytiky.

## Průběh a obnova UX-LANG-02

`UX-LANG-02` zůstává jedinou úlohou v hlavní frontě. Programová fáze čte
připnutý snapshot postupně a používá dočasnou SQLite pro mezivýsledky.
Plán obsahového ověření uloží do `hot.db` do tabulky `task_item`, kde je
každá položka navázaná na `job.id`. Identita položky vychází z otisku
snapshotu, dvojice URL a pole (například H1 nebo hlavní text).

Ověřovatel čte položky v dávkách a ukládá výsledek po každém porovnání.
Pracovník s vypršelým zámkem už výsledek nezapíše. Po obnovení hlavní
úlohy se dokončené položky použijí znovu. Rozpracované porovnání bez
uloženého výsledku se může provést znovu. Při nedostupnosti modelu
zůstávají nezpracované položky otevřené a platí běžný rozpočet
technických opakování fronty.

V průběžném výstupu katalogu má scénář pole `items` s počty `total`,
`completed` a `pending`. Souhrn zároveň zůstává v konečném reportu.
Při přesunu uzavřené úlohy do archivu se aktuálně přenáší její výsledný
report. Pracovní položky se odstraní z aktivní databáze spolu s úlohou.

Stejný vzor má smysl pro externě nákladné kroky. Mapování webu
(`discover`) a pořizování snapshotu (`collect_snapshot`) ještě
potřebují vlastní ověření obnovy po URL. U programových měření nad
uloženým snapshotem zvaž checkpoint podle doby a ceny opakování.

### Samostatné jazykové kontroly 02A–02F

Pro 02D–02F může projekt uvést `language.applies_to` jako CSS selektor
společný pro obě jazykové verze. Když ho nesplní ani jedna verze, položka je
`not_applicable`. Nesoulad použitelnosti mezi verzemi, chybějící pole profilu
nebo chybějící podklad se evidují jako `blocked` s konkrétním důvodem.
Položky přeskočené po 02A nebo 02D uvádějí důvod a odkaz na závislost.
JSONL obsahuje stav a `reason_code`. Souhrn uvádí `item_states` a
`reason_counts`. Součty verdiktů se počítají z použitelných kontrol.

Před obsahovým ověřením může profil u jednotlivého pole nastavit zakázané
zástupné fráze (forbidden_text), spodní mez pro zakázaný shodný text
(identical_min_chars) a výjimky (identical_allow). Volitelný
preserve_tokens_pattern označuje identifikátory, které se mají zachovat.
Tato pravidla používej podle schváleného očekávání projektu. Parametr
identical_language_pairs omezuje hlášení shody na vybrané směry, například
[[cs, en]]. Odpovídá základní jazyk, takže se pravidlo vztahuje i na en-GB.

| Kontrola | Programově ověř před LLM | Potřebné projektové zadání |
| --- | --- | --- |
| 02B | Přítomnost title a meta description, zástupné fráze a schválené případy shodného textu | Povinná pole, směry, technické názvy a výjimky |
| 02C | Přítomnost povinných nadpisů a strukturu H1–H6, případně nepovolený shodný text | Rozsah nadpisů a názvy produktů, které se zachovávají |
| 02D | Kódy a hodnoty, případně přepočet explicitně uvedených jednotek | Pole, jednotky a pravidla porovnání |
| 02E | Povinný obsah, zástupné fráze, shodné popisy a zachování chráněných identifikátorů | Selektory popisů výrobků a služeb a očekávaný význam |
| 02F | Přítomnost ustanovení a zástupné fráze, shodu textu podle zamýšleného jazyka | Rozsah podmínek a povolené rozdíly mezi trhy |

02C před obsahovým posouzením projde každý nadpis H1–H6 ve zdrojové
i cílové stránce. Zapíše všechny prázdné nadpisy a skoky v hierarchii
s pořadím nadpisu a chybějícími úrovněmi. Výchozí rozsah je main.
Projekt může zvolit užší rozsah pomocí language.heading_scope.
Při těchto doložených nálezech položka nepotřebuje obsahové volání modelu.

Pro číselné pole s jednotkou použij normalize: quantity. V units uveď
symboly a převod do společné referenční jednotky pomocí factor a
volitelného offset. Například pro bar má bar factor 1 a MPa factor 10.
Neznámý formát či jednotka se vykáže jako neověřené. Když chybí povinné
pole v načtené stránce, report uvádí, ve které jazykové verzi chybí.

V rámci jednoho scénáře použije šablona stejný verdikt pro totožný vstup
stejného směru překladu. JSONL zachová všechny URL a odkaz
reused_from_item k původnímu výsledku. Souhrn rozlišuje počet položek k
obsahovému ověření, plánovaná volání modelu a počet položek se sdíleným
verdiktem.

Pro pole, jejichž obsah lze hodnotit samostatně, nastav language.review_mode
na fields. Volitelný review_batch_size určí maximální počet polí v jednom
volání. Šablona vyžaduje právě jeden validní verdikt pro každé ID. V reportu
jsou výsledky po polích i souhrnný verdikt a počet dokončených požadavků. Detail
po polích je artefakt. V task_item zůstává souhrnný verdikt a odkaz.
Suchý plán uvádí horní odhad před opakovaným použitím a seskupením.
Výchozí režim pair zachovává společný kontext více polí v jedné dvojici.

Pro opakované běhy lze u jazykové kontroly zapnout language.reuse_verified.
Šablona uloží SHA-256 zdrojového a cílového obsahu a znovu použije výsledek,
pokud se shodují web, prostředí, scénář, směr, text, pravidla a otisk
nainstalovaného modelu. Používají se pouze uzavřené verdikty SPLNĚNO a
NESPLNĚNO. V JSONL je dohledatelný původní snapshot, úloha i položka.
Souhrn uvádí reused_from_previous_run. Při změně zadání modelu nebo formátu
klíče navyš verzi klíče, aby se dřívější verdikty znovu prověřily.

Během aktivního běhu se nové verdikty odkládají do malých JSON záznamů
v language-review-cache. Po vyprázdnění provozní fronty koordinátor
importuje nejvýše 128 záznamů do samostatné language-review-cache.sqlite
a odstraní úspěšně převedené záznamy. Import zachovává historii verzí
porovnání. Uložený detail obsahuje otisky obou textů, pravidel a modelu
a odkaz na původní snapshot, úlohu, položku a důkazy. Živé vyhledávání
používá index v samostatné databázi, případně dosud neimportovaný JSON
pro přesný klíč. Velký zbytek lze zpracovat opakováním omezené dávky,
například příkazem python -m core.web_audit.review_cache --queue-db hot.db
--artifacts artifacts --limit 128. Databázi cache i dosud čekající JSON
zahrň do zálohy artefaktů.



Při novém nastavení zvol 02A a požadovanou podmnožinu 02B–F. Starší
`UX-LANG-02` ponech pro historické profily. Stejný profil nesmí kombinovat
staré ID s novými. 02A používá matici povinných dvojic, kterou projekt
může připravit z ověřené mapy variant. Test porovná očekávaný cíl
s pozorovaným `hreflang`, stavem HTTP a deklarací jazyka. Výjimku
`allow_missing_hreflang: true` lze uvést u daného páru. Mapu a HTML/HTTP pro
všechny zvolené testy sdílí jeden snapshot.

| ID | Ověření | Výchozí priorita |
|---|---|---:|
| UX-LANG-02A | Matice URL, stav cíle, deklarace jazyka, hreflang | 10 |
| UX-LANG-02B | Titulek a meta description, případně význam | 30 |
| UX-LANG-02C | Nadpisy podle selektorů profilu, standardně H1 uvnitř main | 30 |
| UX-LANG-02D | Měřitelné údaje a očekávání jednotlivých trhů | 15 |
| UX-LANG-02E | Význam popisů produktů a služeb | 25 |
| UX-LANG-02F | Význam obchodních podmínek | 20 |

`priority` lze přepsat pro každý scénář. Koordinátor vybírá od nižšího
čísla mezi připravenými úlohami a kontroluje kapacity. Počítej s
`parallelism >= 2` a zdroji `verify_cpu` a `llm` alespoň po jednom slotu,
včetně odpovídající kapacity role `overovatel`. 02A běží před následníky a
předá i výsledky chybných párů. 02E může vyžadovat 02D přes
`requires_data: true`. Každá obsahová dávka uvolní slot, přidělení další
dávky respektuje nastavení priorit. Nastav `batch_size` podle kapacity hostitele.

```yaml
scenarios:
  UX-LANG-02A:
    applicable: {C1: {operator: eq, expected: true}}
    language:
      pairs:
        - url: https://example.invalid/cs/produkt
          target_url: https://example.invalid/en/product
          source_language: cs
          target_language: en
  UX-LANG-02E:
    applicable:
      C1: {operator: eq, expected: "Zachovat omezení použití produktu."}
    language:
      batch_size: 8
      fields:
        description:
          selector: "#popis"
          target_selector: "#description"
```

U 02B–F nastav `language.fields` podle projektu. Pole podporuje `attribute`,
`required`, `expected: {source: [...], target: [...]}`, `same_value`,
`flag_identical` a `review`. Výchozí je přesná hodnota, režim
`normalize: decimal` umožňuje nastavit `source_separators` a
`target_separators` s klíči `group` a `decimal`. 02D žádné volání modelu
neplánuje. 02E a 02F posílají společně vybrané bloky jednoho páru. Příliš
dlouhý požadavek vyjde jako `NEOVĚŘENO`. Pole, které už bylo ověřeno
jinde, vyjmi z požadavku nastavením `review: false` a stanov odpovídající
programové očekávání.

Průběh po dvojicích ukládá `task_item`. JSONL report má pro každý pár
programový verdikt, stav, výsledný verdikt, důkaz a případný odkaz na
blokující položku. `catalogue_results` zveřejní programový souhrn už
během obsahové fáze. Pro suchý průchod nastav ve všech zvolených jazykových
testech `language.dry_run: true` a při volání `enqueue_profile` předej
`snapshot_job_id` již dokončeného sběru stejného prostředí a revize.
Suchý průchod nevolá Ollamu ani web. Ukáže počet plánovaných porovnání,
dobu programové přípravy a orientační odhad podle `requests_per_hour`
(výchozí 470).

## Závěrečný report vybrané sady

Jednotlivé výsledky a verdikty jsou ve frontě dostupné po dokončení
každého scénáře. Pokud projekt potřebuje společný strojový výstup,
nastaví v profilu `finalize_report: true`. `enqueue_profile` vrátí
`report_job_id` Koordinátorovy úlohy ve fázi `finalize`. Tato úloha čeká
na terminální stav všech vybraných scénářů. Report zahrne i neúspěšné,
neověřené a blokované scénáře. Jiné zakázky ji neblokují.

Úloha zapíše `report.json` atomicky pod kořen artefaktů. Po úspěchu
eviduje `report_saved`, relativní cestu a SHA-256. Verdikt úlohy vypovídá
o zápisu souboru. Při chybě zápisu eviduje `report_write_failed` a vrátí
`NEOVĚŘENO`. Projekt může přidat oznámení jako další úlohu se závislostí
vyžadující `SPLNĚNO` od úlohy zápisu. Odesílání není součástí tohoto kroku.

Pro slovní souhrn předej Syntetizátorovi uložené ověřené výstupy s odkazy
na jejich důkazy. Pro zapojení použij `reporting.synthesize_saved_report`
s generátorem projektu. Blokace a neověřené položky předej jako mezery. Výstup
Syntetizátoru ukládej zvlášť. Strojový report vzniká bez modelu.

## Společná vstupní kontrola běhu

Běžný spouštěč `enqueue_profile` použije vstupní kontrolu, pokud projektový
profil obsahuje `preflight`. Projekt určí `preflight.website_type`, povolené
hosty a cesty ve scope, `primary_url` a pro vícejazyčný web
`content_languages`. Výchozí mapování používá sitemap a interní odkazy.
Volitelnými parametry jsou `sitemaps`, `max_pages`, `required_locales`
a `features`. Uváděj pouze ověřené projektové příznaky. Výslovné
`features.form: false` zaznamená příslušné kontroly jako nepoužitelné.
Konkrétní rozsah scénáře lze předat v `preflight_urls`.

Zařazení vrátí `setup_job_id`, `map_job_id`, `plan_job_id` a stabilní ID
scénářů. Všechny etapy běží ve společné frontě nad stejným adresářem
artefaktů (`CODEX_WEB_AUDIT_ARTIFACTS`).

1. Setup lokálně ověří konfiguraci a skončí bez přístupu k síti. Do
   `task_item` setupu ukládá stav kontroly rozsahu, jazyků, scénářů,
   zdrojů a výstupů. Jeho artefakt odkazuje na neměnnou konfiguraci
   pomocí `configuration_ref`. Pověření spravuje prostředí projektu.
2. Mapování načte konfiguraci a uloží zpracované sitemapy a URL do vlastních
   `task_item`. Z checkpointů obnoví i nalezené odkazy, takže dokončené URL
   znovu nestahuje. Výsledný inventář a pozorované deklarace odkazuje
   jako `observed_map_ref`. Kandidátní dvojice z mapy ověřuje až `02A`.
3. Plán sběru použije stejnou konfiguraci a dokončenou mapu. Z artefaktu
   `plan_job_id` čti `setup_ref`, `capture_id`, výsledná ID scénářů
   a případné `report_job_id`. Starší již založené běhy mohou tyto údaje
   nadále vracet z artefaktu setupu. Rozpracovaný běh se zakládá na původní
   konfiguraci i po pozdější změně projektového profilu.
4. Sběr ukládá výsledek po URL a profilu do vlastních `task_item`. Pro
   samostatné HTML použije kompatibilní důkaz z mapy. Při současné
   potřebě HTML a DOM dodrží pravidlo stejné navigace. Výpadky jednotlivých
   druhů důkazu eviduje zvlášť. Scénáře dostanou uzavřený snapshot.

Pokud projekt předá 02A vlastní jazykovou matici, zůstane jeho mapování
očekáváním. Jinak mapování sestaví kandidátní matici z deklarací webu a očekávaných
jazyků. 02A rozlišuje základní jazyk a region a kontroluje deklarované
cíle i případné rozporné zpětné vazby. Přesnou cílovou adresu u vazby,
kterou web nedeklaruje, může doložit nezávislé projektové mapování.
Objednané regionální varianty určuje projekt. Pro automatickou volbu
jazyka nastav v očekávání příslušné interakce `auto_locale`.

Při mapování se chyba načtení, chybějící HTML, odmítnutí HTML parserem,
HTTP 429 nebo HTTP 5xx eviduje u URL. Mapování pokračuje další URL.
Soubor s jiným typem obsahu má informativní záznam a do počtu chyb se
nezapočítává. Volitelný `preflight.mapping_error_limit` (celé číslo od 2)
ukončí úlohu mapování při dosažení zadaného počtu chyb. Při zapnutém oznámení
dostane příjemce počet, limit a poslední důvod. Výchozí nastavení limit nemá.

Při `notify: true` koordinátor zařadí oznámení startu před mapování.
Existující notifier čte nastavení kanálů z prostředí. Přepínač
`finalize_report` určuje tvorbu reportu. Pokud je report povolený,
běžné závěrečné oznámení se odešle až po jeho úspěšném zápisu.
Pokud setup, mapa, plán, sběr nebo zápis reportu skončí chybou, odešle se oznámení
`ERROR` s důvodem a bez odkazu na report.
Při pokusu o doručení dostane oznámení `SPLNĚNO`, pokud jej přijal
alespoň jeden kanál. Výsledek bez doručení se uloží jako `NEOVĚŘENO`
se stavem `sent: false`. Interní přejímka používá simulovaný notifier.

```powershell
python -X utf8 -m unittest discover -s testing/tests -p test_web_preflight.py -v
python -X utf8 -m unittest discover -s testing/tests -q
```

### Technické chyby a závěrečné oznámení

Technickou chybu scénáře vykazuje výstup katalogu a report pomocí
`execution_status` a `job_error`. Při terminální chybě není verdikt
kontroly vyplněn. Stav `CHYBA ÚLOHY` se nezapočítává jako nález na webu.

Pokud projekt zapnul oznámení, chyba setupu, mapy, plánu, sběru nebo zápisu reportu vytvoří
jedno závěrečné hlášení `ERROR` bez přílohy. Má přednost před úspěšným
shrnutím a obsahuje diagnostiku úlohy. Závěrečný report při úspěchu
zůstává podmíněný skutečným zápisem. Stav doručení eviduje samostatná
úloha oznámení.
