# Vratky v e-shopu

| Scénář | Co ověřuje |
| --- | --- |
| `UX-WIKI-07` | Zveřejněné podmínky vrácení pro daný trh. |
| `SHOP-RETURN-01` | Vyplněná a způsobilá žádost pro správnou objednávku, SKU, množství a důvod. Vratka, štítek, refundace a zpráva před odesláním mají nulový počet. |
| `SHOP-RETURN-02` | V prostředí `test` ověří jednu založenou vratku ve správném stavu, potvrzení ve zkušební schránce a očekávané chování testovacích integrací. |
| `SHOP-RETURN-03` | Žádost a stav před odesláním, odeslání a potvrzení vratky ve webu. |
| `SHOP-RETURN-04` | Jedna očekávaná vratka v backendu, stav, zkušební štítek a refundace podle profilu. |
| `SHOP-RETURN-05` | Jedno potvrzení pro stejnou vratku ve zkušební schránce. |

## Převzetí do projektového profilu

Projektový akceptační test použije schválenou testovací objednávku a
samostatné korelační ID pro každý průchod. U `SHOP-RETURN-01` skončí u
vyplněné žádosti. U `SHOP-RETURN-02` před odesláním připraví testovací účet,
izolovanou schránku a sandboxové nebo vypnuté služby pro štítky a refundace.
Při nejasném výsledku nejdřív dohledá vratku podle korelace. Samotné
odeslání provádí projektový test. Web Tester vyhodnocuje připnutý záznam.

```yaml
scenarios:
  SHOP-RETURN-02:
    returns:
      request:
        order_id: source-order-1
        sku: lamp-1
        quantity: 1
        reason: not-needed
      correlation_id: return-fixture-001
      return_status: received
      label_mode: sandbox
      refund_mode: sandbox
      refund:
        amount: "125.00"
        currency: CZK
```

Na úrovni `scope` použij `environment: test` a schválenou adresu
[testovacího profilu](WEB_AUDIT.md#jak-profil-pozná-testovací-prostředí).
U `SHOP-RETURN-01` vlož jen `request` a vlastní `correlation_id`.
Pokud daný průchod nemá vytvořit štítek nebo refundaci, nastav pro
příslušnou službu `disabled`. Částku uveď jen u sandboxové refundace
a zapiš ji jako desetinný text.

### Samostatné výsledky odeslání, backendu a e-mailu

Projektový test odešle žádost jednou v izolovaném prostředí `test`.
Vyber `SHOP-RETURN-03` a jednu nebo obě navazující kontroly.
`SHOP-RETURN-04` a `SHOP-RETURN-05` čekají na `SPLNĚNO` u
`SHOP-RETURN-03` ve stejném běhu, pro stejný e-shop a stejnou vratku.
Každá má vlastní výsledek.

```yaml
scenarios:
  SHOP-RETURN-03:
    returns: &test_return
      request: {order_id: source-order-1, sku: lamp-1, quantity: 1, reason: not-needed}
      correlation_id: return-fixture-001
      return_id: test-return-001
      return_status: received
      label_mode: sandbox
      refund_mode: sandbox
      refund: {amount: "125.00", currency: CZK}
  SHOP-RETURN-04:
    returns: {<<: *test_return}
  SHOP-RETURN-05:
    returns: {<<: *test_return}
```

Použij skutečné testovací `return_id` z potvrzení jednoho průchodu.
Každému vybranému scénáři dej vlastní `evidence_sha256` a v jeho JSON
nastav odpovídající `context.scenario_id`.

| Scénář | Pole důkazu mimo `context` |
| --- | --- |
| `SHOP-RETURN-03` | `request`, `before_submission` a `web_submission` s booleany `submitted_by_customer`, `confirmation_visible` a technickým `return_id`. |
| `SHOP-RETURN-04` | `after_submission` s počtem a stavem vratek, štítkem a refundací podle tabulky níže. |
| `SHOP-RETURN-05` | Pouze `after_submission.confirmation_email` a `after_submission.external_messages`. |

## Záznam průchodu

| Klíč JSON | Obsah |
| --- | --- |
| `context` | `run_id`, `site_id`, `environment`, `scenario_id` a `correlation_id` aktuálního průchodu. |
| `request` | Stejná pole jako projektové `request` a boolean `eligible`. |
| `before_submission` | Boolean `requires_submission` a skutečné počty `returns_created`, `refunds`, `labels` a `messages` pro danou korelaci. |
| `after_submission` pro `SHOP-RETURN-02` | Boolean `submitted_by_customer`, počet `returns_created` a skutečné režimy `label_mode` a `refund_mode`. |
| `after_submission.return_case` | Stejná pole jako projektové `request`, dále `status` a `return_id`. Při doložené absenci vratky použij `null`. |
| `after_submission.confirmation_email` | Boolean `isolated_mailbox`, počet `count` a `return_id` z potvrzení. |
| Počty následků v `after_submission` | `external_messages`, `live_labels`, `live_refunds`, `sandbox_label_count` a `sandbox_refund_count`. Počty živých akcí musí být nula. |
| `after_submission.sandbox_label` | `return_id` a `label_id` nebo `null`, pokud štítek nevznikl. |
| `after_submission.sandbox_refund` | `return_id`, `amount` a `currency` nebo `null`, pokud refundace nevznikla. |

Ulož JSON přes `core.web_audit.capture.put_blob` do sdílených artefaktů a
vrácený SHA-256 předej jako `scenarios.<id>.returns.evidence_sha256`.
Chybějící nebo cizí důkaz dává `NEOVĚŘENO`. Doložený rozpor dává
`NESPLNĚNO`. Výsledky v reportu odkazují na otisk důkazu.

```sh
python -X utf8 -m unittest testing.tests.test_web_returns -v
```
