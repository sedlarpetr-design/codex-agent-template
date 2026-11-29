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
3. `enqueue_block` spustí dílčí diagnostiku A1–E3. Příklady vstupního mapování
   jsou v `templates/web-audit-base.yaml` a `templates/web-audit-extended.yaml`.
   Diagnostický výsledek má dílčí pokrytí. Katalogový verdikt se určuje z
   jednotlivých povinných kritérií.
4. `enqueue_scenario` používá registr 16 schválených případů. Jeho platná
   očekávání, podmíněná kritéria a skutečná pozorování dodá projektový profil.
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

## Podklady

- [Pilíř 1 a společný sběr](https://docs.google.com/document/d/1Kaa1Ebx3Bq3TEfCOTHnIv9K7rV3mHWWvzKwCqoVidYI/edit)
- [Pilíř 2 a základní sada A1–B4](https://docs.google.com/document/d/1R8vrQ5lKly5x-pgqxz2CZepozfVC7iEk9qyx8dmCwbI/edit)
- [Pilíř 3 a rozšířená sada C–E](https://docs.google.com/document/d/1sSkVrMJWyWxgh6KifkabpFv2lbruTv3PZUUMGUYfowA/edit)
- [Kuchařka 16 schválených scénářů a referenční soubory](https://drive.google.com/drive/folders/16JtYY-HE6iKgMWMpQyb212aPADjvprdD)
