# Odmítnutí analytiky v e-shopu a na webu

| Scénář | Co ověřuje |
| --- | --- |
| `WEB-CONSENT-00` | Před ostatními scénáři zkontroluje měřicí cookies a nabídku souhlasu v čisté relaci. |
| `WEB-CONSENT-01` | Odmítnutí v prohlížeči, zachování volby při obnovení stránky a stav měřicích cookies. |
| `WEB-CONSENT-02` | Původní společné ověření zápisu, opětovného přečtení a nulového doručení analytiky. |
| `WEB-CONSENT-03` | Odeslání odmítnutí v prostředí `test`, ověřené ze záznamu klientského požadavku a jeho HTTP odpovědi. |
| `WEB-CONSENT-04` | Serverové ověření po úspěšném `WEB-CONSENT-03` ve stejném běhu, pro stejný subjekt a korelaci. |

## Předběžná kontrola cookies a nabídky souhlasu

Do projektového profilu přidej blok `consent_precheck`. K vybraným scénářům
souhlasu se automaticky přidá `WEB-CONSENT-00`. Prohlížeč otevře čistou
relaci a zapíše názvy cookies při načtení i po čekání na zobrazení lišty.
S profilem `WEB-CONSENT-01` převezme jeho adresu a profil prohlížeče.
Jinak použije výchozí vstupní stránku projektu.

```yaml
consent_precheck:
  banner_selector: '#cookie-banner'
  accept_selector: '#cookie-accept'
  reject_selector: '#cookie-reject'
  measurement_cookie_prefixes: ['analytics_']
  necessary_cookie_names: ['session_id']
  observation_ms: 2500
```

Selektory jsou CSS. Uveď skutečné selektory projektu a schválené prefixy
měřicích cookies. Pomocí `necessary_cookie_names` lze vyjmout nezbytné
cookies i při shodě prefixu. Pokud se založí měřicí cookies a lišta ani
žádný z nastavených ovládacích prvků nejsou viditelné, report u
navazujících scénářů uvede `PŘESKOČENO` a důvod
`measurement_cookies_without_consent`. Nejasný výsledek nechá scénáře
pokračovat.

Fronta vyhodnotí podmínku před prohlížečovou interakcí a serverovým GETem.
Pokud klientský požadavek vytváří samostatný projektový test, spusť jej
až podle výsledku `WEB-CONSENT-00`. Samostatnou předběžnou kontrolu lze
zařadit jako `WEB-CONSENT-00` s kritériem `C1: {operator: eq, expected: true}`
v `applicable` a interakcí `consent_precheck`. Hodnoty z ukázky vlož v
tomto případě do `interaction.expected`.

## Samostatné odeslání a serverové ověření

Projektový test odešle odmítnutí jako běžný uživatel a připne pro
`WEB-CONSENT-03` záznam klientského požadavku. K tomuto kroku stačí
přístup k formuláři a HTTP odpovědi. Předá `context` s ID běhu,
webu, prostředím, scénářem a korelací. Do `submitted_choice` vloží
skutečně odeslané hodnoty `subject_id`, `correlation_id` a
`analytics: denied`. Do `http_submission` vloží `requests_sent`,
`correlation_id` a `http_status`. Čeká se na jeden požadavek s
odpovědí 2xx. Při ztracené odpovědi zůstane odeslání neověřené.

```yaml
scenarios:
  WEB-CONSENT-03:
    consent:
      subject_id: synthetic-session
      correlation_id: consent-reject-test-001
      # Hostitel doplní evidence_sha256 z klientského záznamu.
  WEB-CONSENT-04:
    consent:
      subject_id: synthetic-session
      correlation_id: consent-reject-test-001
      event_name: view_item
      receiver_id: analytics-sandbox
      backend_evidence_url: https://test.shop.example/consent/evidence
```

`WEB-CONSENT-03` lze vybrat samostatně. Pokud vybereš i
`WEB-CONSENT-04`, fronta jej uvolní až po verdiktu `SPLNĚNO`
prvního scénáře. Při porušení nebo chybějícím důkazu hlavní report
uvede důvod blokace v `blocked_by`.

Při `backend_evidence_url` provede ověřovatel po uvolnění úlohy
čtecí GET do adresy v povoleném testovacím rozsahu. Připojí
`run_id`, `site_id`, `subject_id` a `correlation_id`. Odpověď
použije stejná serverová pole jako níže s `context.scenario_id`
nastaveným na `WEB-CONSENT-04`. Pole `submitted_choice` dokládá
předchůdce. Server může alternativně předat připnutý záznam v
`evidence_sha256`.

## Zapojení původního společného scénáře

V projektu vyber testovací profil a nastav `scope.environment: test`.
Projektový akceptační test použije syntetický subjekt a samostatnou
korelaci. Odešle odmítnutí, provede nové načtení a přečte stav z
autoritativního backendu, například ze serverového testovacího API.
Potom provede akci, která při povolené analytice běžně vytváří událost.
Pro korelaci zkontroluje příjem v izolovaném kolektoru a odchozí
měřicí požadavky mimo kolektor. Záznam musí pokrýt projektový interval
pro doručení zpožděných nebo dávkovaných událostí.

Projektový test provádí změnu souhlasu a sběr. Web Tester vyhodnocuje
jeho připnutý záznam. Pokud projekt ověřuje i doručení při povolené
analytice, použije `WEB-MEASURE-03` s vlastní korelací.
[Návod k analytice](WEB_ANALYTICS.md)

```yaml
scenarios:
  WEB-CONSENT-02:
    consent:
      subject_id: synthetic-session
      correlation_id: consent-reject-test-001
      event_name: view_item
      receiver_id: analytics-sandbox
```

`subject_id` je technický identifikátor testovacího subjektu. Identifikátor
lze odvodit z testovací relace. Z exportu vynech hodnoty cookies a tokenů.

## Záznam průchodu

| Klíč JSON | Obsah |
| --- | --- |
| `context` | `run_id`, `site_id`, `environment`, `scenario_id: WEB-CONSENT-02` a `correlation_id` aktuálního průchodu. |
| `submitted_choice` | `subject_id`, `correlation_id` a skutečná volba `analytics`. Pro odmítnutí má hodnotu `denied`. |
| `server_write` | Stejná pole jako `submitted_choice`, dále `record_id` s identitou logického serverového záznamu a boolean `committed`. Doloženou absenci zápisu označ `null`. |
| `server_read_after_reload` | `subject_id`, `correlation_id`, `analytics`, stálé `record_id` a booleany `page_reloaded` a `read_from_server`. Doloženou absenci záznamu označ `null`. |
| `measurement_action` | `subject_id`, `correlation_id`, `event_name` a booleany `completed` a `after_denial` dokládající provedení akce po odmítnutí. |
| `receipt` | `receiver_id`, `correlation_id`, boolean `isolated_receiver`, skutečné počty `count` a `external_deliveries` a boolean `window_complete`. `count` zahrnuje všechny měřicí události dané korelace. |

Ulož JSON přes `core.web_audit.capture.put_blob` do sdílených artefaktů a
vrácený SHA-256 doplň do `scenarios.WEB-CONSENT-02.consent.evidence_sha256`.
Nulový příjem je doložený po úplném pozorovacím intervalu. Pokud doklad
chybí nebo interval nedoběhne, kritérium je `NEOVĚŘENO`. Doložené
doručení nebo jiný rozpor znamenají `NESPLNĚNO`.

```sh
python -X utf8 -m unittest testing.tests.test_web_consent -v
```
