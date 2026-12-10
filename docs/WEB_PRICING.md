# Měny a kurzy v e-shopu

Šablona vyhodnocuje tři scénáře ve společné frontě Web Testera. Výsledek se
zapíše do katalogového reportu. Projekt nastavuje konkrétní pravidla ve svém
YAML profilu a předává datované podklady z e-shopu, kurzovního lístku nebo
z evidence importu.

| Scénář | Co ověřuje |
| --- | --- |
| `SHOP-CURRENCY-01` | Stejný produkt, trh, množství a měna v nákupní cestě. Součet cenových položek se znaménkem a účtovaná měna před potvrzením. |
| `SHOP-FX-01` | Pevný ceník nebo skutečně použitý kurz, typ kurzu, jmenovitá jednotka, veřejný či interní zdroj, verze, přirážka a zaokrouhlení. |
| `SHOP-FX-02` | Čas vydání, importu a účinnosti kurzu podle provozního kalendáře. Chování při výpadku kurzu a po změně ceny v košíku. |

Pokud setup doloží, že web nabízí jedinou měnu, scénáře pro více měn
vyřadí. Očekávané měny, které jsou na stránce vidět až po přepnutí nebo
přihlášení, uveď v `scope.content_currencies`.
[Automatická detekce v setupu](WEB_AUDIT.md#automatické-vyřazení-kontrol-podle-jazyka-a-měny)

## Jak scénáře zapojit do implementace šablony

1. Připni vydaný tag i commit šablony. Převezmi katalog, Python modul a též
   `testing/tests/test_web_pricing.py` podle [návodu k převzetí](IMPLEMENTATIONS.md).
2. V projektovém profilu vyber příslušná katalogová ID. Do `pricing.cases`
   přidej pojmenované případy pro všechny trhy a měny v přejímce. Pro pevné
   ceníky použij `mode: fixed`, `price_list` a `fixed_amount`. FX-02 vyber
   pro případy s importovanými kurzy.
3. V rámci konkrétního `run_id` ulož schválené podklady jako jeden JSON do
   adresáře artefaktů. `core.web_audit.capture.put_blob(root, data)` vrátí
   SHA-256, který předáš jako `pricing.evidence_sha256`. Stejný důkaz může
   být použit u více scénářů. Uchovej původní datované výřezy nebo reference
   na ně v projektové evidenci a vynech osobní a přístupové údaje.
4. Spusť stejný `enqueue_profile` jako pro ostatní scénáře. Z reportu dolož
   rozsah pokrytí všech případů. Vstupy k výpočtu a skutečná pozorování
   pocházejí z oddělených zdrojů. Pokud chybí důkaz, report vykáže
   `NEOVĚŘENO`. Dokázaný rozpor znamená `NESPLNĚNO`, i když u jiného případu
   téhož kritéria ještě chybí důkaz.

## Příklad projektového profilu

Jména banky, lístku a produktu jsou fiktivní. Peněžní částky a kurzy zapisuj
jako řetězce, aby se zachovala desetinná přesnost.

```yaml
scenarios:
  SHOP-CURRENCY-01:
    pricing:
      evidence_sha256: "<sha256-z-projektoveho-behu>"
      cases:
        cz-jpy:
          sku: item-17
          market: cz
          currency: CZK
          quantity: '2'
          payment_currency: CZK
          stages: [product, cart, checkout]
  SHOP-FX-01:
    pricing:
      evidence_sha256: "<sha256-z-projektoveho-behu>"
      cases:
        cz-jpy:
          sku: item-17
          market: cz
          currency: CZK
          mode: converted
          quantity: '2'
          source:
            provider: example-bank
            list_id: daily-list
            quote_type: reference
            visibility: public
            source_ref: https://rates.example.test/list
            base_currency: JPY
            currency: CZK
            direction: target_per_base
            unit: '100'
          markup_percent: '1'
          decimal_places: 2
          rounding: half_up
          round_at: line
          require_disclosure: false
  SHOP-FX-02:
    pricing:
      evidence_sha256: "<sha256-z-projektoveho-behu>"
      cases:
        cz-jpy:
          sku: item-17
          market: cz
          currency: CZK
          provider: example-bank
          list_id: daily-list
          schedule:
            timezone: Europe/Prague
            weekdays: [0, 1, 2, 3, 4]
            import_by: '16:00'
            holidays: ['2026-12-24']
            max_age_hours: 24
          cart_policy: lock
          stale_policy: hold_last
```

`target_per_base` znamená, že kurz je v cílové měně za uvedenou jednotku
výchozí měny. Ve vzoru je to CZK za 100 JPY. `base_per_target` znamená
opačnou kotaci. `round_at: unit` zaokrouhlí jednotkovou cenu před násobením
množstvím. `line` zaokrouhlí až násobený řádek. `visibility: internal` používá
bezpečný identifikátor interního zdroje v `source_ref`. U veřejného zdroje
použij HTTPS adresu bez přihlašovacích údajů, dotazu a fragmentu.

`weekdays` má pondělí `0` a neděli `6`. Denní obnovu včetně víkendů nastav
všemi sedmi dny. `holidays` vynechá svátky podle kalendáře zdroje. `import_by`
znamená čas, do kterého má být kurz importovaný a účinný. `lock` zachovává
kurz otevřeného košíku a `reprice` ho přepočítá. Při výpadku aplikuj
`hold_last` nebo `suspend_converted_price` podle skutečného pravidla e-shopu.

## Podklady a hranice ověření

JSON má objekt `scope` s poli `site_id`, `environment` a `run_id`. Musí
odpovídat profilu. Objekt `cases` používá stejná jména jako `pricing.cases`.
Každý případ má `sku`, `market` a `currency` a následující podklady podle
vybraného scénáře:

| Část | Potřebná pole |
| --- | --- |
| Nákupní cesta | `steps` podle jmen etap. Každá etapa obsahuje `sku`, `market`, `currency`, `quantity`, `total`, `components` jako seznam částek `amount` s měnou `currency`. Sleva je záporná částka. `checkout` navíc obsahuje `payment_currency` a `payment_currency_disclosed`. Pro ověření návratu, změny měny nebo přepnutí trhu zařaď další pojmenované etapy či případy. |
| Pevný ceník | `record` obsahuje `mode`, `currency`, `observed_amount`, `price_list` a `price_list_version`. `disclosed_source` nese doložený veřejný údaj nebo `null`, pokud se nezobrazuje. |
| Kurz a cena | `reference` obsahuje všechna pole `source` plus `rate_id`, `rate` a `published_at`. `record` obsahuje `mode`, `currency`, `quantity`, `base_unit_amount`, `observed_amount`, `observed_at` a `applied` se stejnou identitou zdroje, `rate_id`, `rate` a `effective_at`. Veřejné tvrzení o zdroji ulož do `disclosed_source` nebo uveď ověřené `null`. |
| Historie | `window_start`, `window_end` a `imports`. Každý import obsahuje `provider`, `list_id`, `currency`, `rate_id`, `rate`, `rate_date`, `published_at`, `imported_at`, `effective_at`. Časové údaje obsahují posun vůči UTC. Okno má prokázat alespoň dva úplné naplánované dny. `history_complete: true` použij jen nad skutečně úplnou historií. Nové ID verze může doložit import i při stejné hodnotě kurzu. |
| Výpadek a košík | `outage` má `source_unavailable`, `observed_at`, `last_effective_at`, `policy`, `alert_recorded`. `change` má `previous_rate_id`, `new_rate_id`, `observed_at`, `fresh_cart_rate_id`, `existing_cart_rate_id` a případně `confirmed_order_rate_id`. Změna musí mít dvě různé doložené hodnoty kurzu. Výpadek simuluj v testovacím prostředí. |

Pozorování z webu pořizuj v povoleném rozsahu do rekapitulace před
objednávkou či platbou. Python kontroluje shodu údajů, počítá ceny s
`Decimal` a porovnává časové záznamy. Model může při práci agentů pomoci
najít pasáž obchodních podmínek či navrhnout, kde zdroj hledat. Verdikt
vychází z připnutého důkazu. Podobná veřejná cena nedokládá zdroj kurzu a
jediný snímek nedokládá frekvenci importu.

Místní test celé sady používá fiktivní kurz a běžný vstup fronty.

```sh
python -X utf8 -m unittest testing.tests.test_web_pricing -v
```
