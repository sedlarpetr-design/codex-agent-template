# Testy analytických událostí

| Scénář | Co ověřuje |
| --- | --- |
| `WEB-MEASURE-01` | Původní společná kontrola obsahu a příjmu. Projekty ji mohou dál používat se stávajícím nastavením. |
| `WEB-MEASURE-02` | Jedna správná událost zachycená před síťovým odesláním. Počet předaných událostí je nula. |
| `WEB-MEASURE-03` | Správná událost a právě jedno doložené přijetí u schváleného izolovaného příjemce v prostředí `test`. |
| `WEB-MEASURE-04` | Web odešle správnou událost právě jednou do izolovaného kolektoru. |
| `WEB-MEASURE-05` | Kolektor eviduje právě jedno přijetí stejné události po úspěšném webovém odeslání. |

## Převzetí do projektového profilu

Projektový akceptační test zachytí událost pro definovanou akci a přidělí
jí technické korelační ID. Pro každý průchod použij samostatnou korelaci.
U `WEB-MEASURE-02` zachyť událost před síťovým požadavkem a zablokuj jeho
předání. U `WEB-MEASURE-03` zvol `scope.environment: test` a směruj
událost do izolovaného kolektoru. Potvrzení a počet přijetí čti ze
záznamu kolektoru. Doručení mimo kolektor ověř ze síťového záznamu testu.
Akci, zachycení i izolované doručení provádí projektový test. Web Tester
vyhodnocuje jeho připnutý záznam.

```yaml
scenarios:
  WEB-MEASURE-03:
    analytics:
      event_name: view_item
      correlation_id: analytics-test-001
      parameters:
        currency: CZK
        items:
          - sku: lamp-1
            quantity: 1
      receiver_id: analytics-sandbox
```

U `WEB-MEASURE-02` použij vlastní korelaci a vynech `receiver_id`.
`parameters` obsahuje úplnou očekávanou sadu povolených parametrů a jejich
hodnoty. Vyhodnocení porovnává vnořené hodnoty i datové typy. Pořadí klíčů
objektu se může lišit. Pro test používej syntetické identifikátory a
z exportu vynech osobní údaje, cookies, tokeny a nesouvisející obsah.

### Samostatné výsledky odeslání a příjmu

V prostředí `test` vyber `WEB-MEASURE-04` a `WEB-MEASURE-05`. Serverové
ověření čeká na `SPLNĚNO` u `WEB-MEASURE-04` ve stejném běhu, pro stejný
projekt a se stejnou korelací, kolektorem, názvem i typy hodnot události.
Projektový test odešle událost jednou a vytvoří samostatný síťový a
serverový důkaz. Obě úlohy Web Testeru vyhodnocují uložené důkazy.

```yaml
scenarios:
  WEB-MEASURE-04:
    analytics: &test_event
      event_name: view_item
      correlation_id: analytics-test-001
      parameters: {currency: CZK, items: [{sku: lamp-1, quantity: 1}]}
      receiver_id: analytics-sandbox
  WEB-MEASURE-05:
    analytics: {<<: *test_event}
```

Ke každému scénáři přidej vlastní `evidence_sha256` a v JSON nastav jeho
`context.scenario_id`. Pro `WEB-MEASURE-04` ulož skutečně odeslanou
`event` a směrování v `dispatch`. Pro `WEB-MEASURE-05` ulož
`receipt` s událostí přečtenou ze záznamu kolektoru a s počtem přijetí.

## Záznam průchodu

| Klíč JSON | Obsah |
| --- | --- |
| `context` | `run_id`, `site_id`, `environment`, `scenario_id` a `correlation_id` aktuálního průchodu. |
| `event` | Zachycená událost s poli `name`, `correlation_id` a objektem `parameters`. |
| `capture` pro `WEB-MEASURE-02` | Boolean `blocked_before_network`, počet zachycených událostí `intercepted_count` a počet skutečně předaných událostí `forwarded_count`. |
| `dispatch` pro `WEB-MEASURE-04` | `receiver_id`, boolean `isolated_receiver` a počty `forwarded_count` do kolektoru a `external_requests` mimo kolektor pro stejnou korelaci. |
| `receipt` pro `WEB-MEASURE-03` a `WEB-MEASURE-05` | `receiver_id`, `correlation_id`, boolean `isolated_receiver`, počet přijatých událostí `count`, počet doručení mimo testovací kolektor `external_deliveries` a záznam přijaté události `event` ve stejném formátu. |

Ulož JSON přes `core.web_audit.capture.put_blob` do sdílených artefaktů a
vrácený SHA-256 doplň do `scenarios.<id>.analytics.evidence_sha256`.
Chybějící nebo cizí důkaz dává `NEOVĚŘENO`. Doložený rozpor, nulový nebo
duplicitní příjem dává `NESPLNĚNO`. Report odkazuje na otisk důkazu.

```sh
python -X utf8 -m unittest testing.tests.test_web_analytics -v
```
