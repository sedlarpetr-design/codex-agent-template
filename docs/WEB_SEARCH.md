# Vyhledávání, filtry a stránkování v e-shopu

**Revize dokumentace** 1.3 · 9. prosince 2026

## SHOP-SEARCH-01 – Kategorie, značka a zachování hledání při stránkování

**Stav v pracovní kopii šablony.** Implementováno a místně ověřeno na zkušebním e-shopu. Projekt přebírá scénář z vydaného tagu.

**Důležitost:** Důležité

**Štítky:** `shop`, `interni-vyhledavani`, `filtry`, `strankovani`, `kategorie`

**Vstupy a mapa:** Projektový profil určí ověřený vzorek výrobků, jejich SKU, značku a kategorii, samostatný hledaný výraz a výchozí stránku. Pro zkoušku stránkování vyber dotaz, který má v kontrolovaném prostředí alespoň dvě stránky. Pokud je výběr výrobku náhodný, ulož vybrané SKU a zaznamenej způsob výběru pro opakování. Mapa je volitelná.

**Kroky:** V prvním průchodu začni v čisté relaci a nastav jen filtr značky. Z nabídky kategorií vyber očekávanou kategorii. Zkontroluj, že značka zůstala vybraná, výsledky odpovídají značce i kategorii a ve výpisu lze dohledat vybrané SKU. Ve druhém průchodu zadej hledaný výraz, například „blikačka“, a v případě zadání přidej filtr značky. Přejdi na druhou stránku prostřednictvím ovládání výsledků. Zkontroluj zachovaný výraz, aktivní filtry a skutečné položky na druhé stránce.

**Kritéria a důkazy:** C1 Po výběru kategorie výpis zachová filtr značky, odpovídá oběma podmínkám a obsahuje referenční SKU. C2 Stisk ovládacího prvku další stránky zobrazí další sadu výsledků. C3 Dotaz a nastavené filtry jsou zachované a položky na další stránce jim odpovídají. Samotný nezměněný text v hledacím poli nestačí. Ulož vybrané SKU, obě podmínky výpisu, snímek před a po stránkování, identifikátory pozorovaných položek a aktuální stránku nebo stav stránkovacího prvku.

**Závislost při návazném běhu:** Pokud je tento scénář v projektovém profilu zařazen jako pokračování `UX-WIKI-01`, jeho prohlížečový průchod lze spustit až po verdiktu `SPLNĚNO` tohoto předchůdce pro stejné SKU, projekt, prostředí a běh. Výsledek jiného SKU se nepoužije. Při neúspěšném nebo neověřeném předchůdci označ navazující případ jako zablokovaný a uveď odkaz na důvod. Výsledek se v takovém případě nepočítá jako samostatný nález. Samostatný běh scénáře je možný v profilu bez závislosti.

## Jak scénář převzít ze šablony

Připni vydaný tag i commit jako u ostatních [projektových implementací](IMPLEMENTATIONS.md).
V projektovém profilu vyber `SHOP-SEARCH-01` a připrav SKU a dotaz, pro
který projekt očekává druhou stránku. Obsah výpisů test zkoumá ve dvou
oddělených relacích. Používá čtecí prohlížečový adaptér šablony.

```yaml
scenarios:
  SHOP-SEARCH-01:
    url: https://shop.example.test/
    requires_product_search: false
    interaction:
      action: shop_search
      expected:
        sku: lamp-17
        brand: Acme
        category: lights
        query: blikačka
        search_category: lights
        search_with_brand: true
        brand_control: '[data-filter="acme"]'
        brand_active: '[data-active-brand="acme"]'
        category_control: '[data-nav-category="lights"]'
        category_active: '[data-active-category="lights"]'
        query_input: 'input[name="q"]'
        search_button: '#search'
        next_page: 'a[rel="next"]'
        page_marker: '[aria-current="page"]'
        first_page: '1'
        second_page: '2'
        cards: '.product-card'
        results_ready: '#results[aria-busy="false"]'
```

Výchozí vazby čtou `data-sku`, `data-brand` a `data-category` z karty. U jiné
struktury nastav `card_fields`. Hodnota `selector` vybere prvek uvnitř
karty. `attribute` určuje atribut ke čtení. Bez atributu se použije text.
`results_ready` je volitelný selektor výsledků po dokončení načítání.

```yaml
card_fields:
  sku: {selector: '[itemprop="sku"]', attribute: content}
  brand: {selector: .product-brand}
  category: {attribute: data-product-type}
```

## Opětovné použití uložených detailů

Pokud ve výpisu chybí značka nebo kategorie, lze je pro viditelné SKU doplnit
z uloženého snímku detailu. Plán sběru nejprve využije kompatibilní podklady
z mapování. Z detailu se musí znovu přečíst stejné SKU. Údaj viditelný přímo
na kartě má přednost. Prohlížeč při každém běhu ověří skutečný výpis, aktivní
filtry a zachování dotazu při stránkování.

Pro převzetí snímků z předchozích běhů předá projekt v `prior_capture_ids`
ID dokončených sběrů z `capture.job_id` v jejich reportech. U staršího
reportu bez tohoto pole použij ID úlohy `WEB-CAPTURE-00` daného běhu
z provozní fronty. Sběr prochází odkazy v pořadí uvedeném v nastavení.
Vyžaduje shodu webu a prostředí,
revize (včetně toho, že chybí v obou bězích), URL, typu snímku a nastavení
profilu. Ověří také kontrolní součet souboru a jeho stáří od pořízení.
`max_age_hours` je kladné celé číslo a výchozí hodnota je 24 hodin.
Pokud má aktuální běh přísnější limit stáří, použije se jeho limit.
Pokud není odkaz dostupný ve frontě, soubor prošel expirací nebo je porušený,
sběr zkusí další snímek nebo načte detail znovu. Detail výhradně pro
`SHOP-SEARCH-01` lze převzít, zatímco stránka požadovaná i pro jiný účel
se řídí pravidly společného sběru.

Report v `capture.reused_artifacts` uvádí původní ID běhu, čas pořízení,
URL, profil a SHA-256 převzatého snímku. Ke konkrétnímu kritériu připojí otisk
detailu, pokud z něj skutečně doplnil údaj.

Do `interaction.expected` lze přidat tento projektový výřez. `kind` může
být `html` nebo `rendered_dom` podle toho, kde je údaj dostupný.

```yaml
saved_product_details:
  kind: html
  # Volitelně uveď skutečnou hodnotu capture.job_id z předchozího reportu.
  prior_capture_ids: [capture-…]
  max_age_hours: 24
  urls:
    lamp-17: https://shop.example.test/p/lamp-17
  fields:
    sku: {selector: '[itemprop="sku"]', attribute: content}
    brand: {selector: .product-brand}
    category: {selector: .product-type}
```

Pro návazný běh nastav `requires_product_search: true` a zařaď `UX-WIKI-01`
do stejného profilu. Kritérium C2 v něm nastav na `operator: eq` a
`expected` rovné přesně tomu samému SKU. Pozorování C2 musí SKU skutečně
načíst z cílového detailu. Lze použít měření atributu identifikátoru nebo
projektový důkaz ze stejného běhu. Hotová konfigurace předchůdce pro jiné
SKU se změnou prvního testu plošně nepřepíše. Závislost blokuje už samotnou
prohlížečovou interakci nového scénáře a report uvede `blocked_by`.

Ověřený průchod zaznamená dotaz, aktivní filtr, karty produktů a snímky
před i po stránkování. Ztracený dotaz se projeví jako porušení při doložené
druhé stránce i tehdy, když samotné karty vypadají správně. Chybějící
nebo nečitelné důkazy dostanou `NEOVĚŘENO`.

```sh
python -X utf8 -m unittest testing.tests.test_web_shop_search -v
```
