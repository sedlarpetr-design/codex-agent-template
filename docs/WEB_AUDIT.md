# Společné webové kontroly v šabloně

Nainstaluj volitelné závislosti příkazem `python -m pip install -e ".[web-audit]"`.
Pro místní prohlížečové testy přidej `python -m playwright install chromium`.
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
3. Vyber konkrétní katalogová ID podle projektového profilu. Společný registr
   [webových scénářů](../core/web_audit/scenarios.yaml) obsahuje 52 testovacích
   a dvě obslužná ID. Chybějící ověřovací kritéria v registru označují
   referenční položku. Reportuje se jako `NESPUŠTĚNO`.
4. Pro položky s ověřovacími kritérii používá hostitel `enqueue_catalogue` a
   předá mapu vybraných ID a jejich nastavení. `catalogue_results` vrátí
   výsledky pod stejnými ID a u nevybraných položek stav `NESPUŠTĚNO`.
   Projekt dodá očekávání, podmíněná kritéria a skutečná pozorování.
   Report uvádí katalogové ID a důkaz ke každému ověřenému kritériu.
   `enqueue_interaction` dovoluje více ověřením sdílet jeden kompatibilní
   záznam podle prostředí, běhu, profilu, akce a očekávání. Test odeslání
   vyžaduje izolovaného příjemce, potvrzené oprávnění a korelační ID.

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

Výchozí programové ověření nevolá model. Obsahové ověření může proběhnout jen
s rozhodným důkazem a důvěryhodným adaptérem `review`. Verdikt platí pro
totožný scénář, kritérium a odkaz na důkaz. Chybějící či nekompatibilní
podklady znamenají `NEOVĚŘENO`. Konkrétní selektory, URL, jazykové varianty,
měřicí limity a živá přejímka jsou součástí projektu.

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

## Místní přejímka sady

Připrav projektový slovník scénářů pomocí `core.web_audit.profile.enqueue_profile`.
Profil určí variantu, očekávání a požadavky na interakci nebo měření pro
jednotlivá ID. Fronta sdílí mapu a snapshot a sestaví katalogový report.

Opakovatelná přejímka je v `testing/tests/test_web_audit_acceptance.py`.
Pro všech 33 scénářů používá místní stránky, Chromium a Firefox a místní TLS
certifikát vytvořený pomocí OpenSSL. Ověřuje doložený výsledek pro zvolenou
variantu každého scénáře. Projektová přejímka doplní povinné varianty,
selektory, jazykové adresy, rozpočty a konkrétní důkazy. Automatické
odeslání testovacího formuláře v této šabloně používá jediný povolený POST
na izolovaném loopback přijímači a kontroluje korelační potvrzení.

## Zdroj katalogu

- [Katalog webových scénářů](https://drive.google.com/file/d/1oxtREfl2mALJiiwMYUOoCoXREBuhgqnE/view)
