# Běžná objednávka v e-shopu

| Scénář | Rozsah |
| --- | --- |
| `UX-WIKI-05` | Průchod checkoutem před potvrzením. Ověřuje dopravu, platbu, celkovou cenu a případný nákup bez účtu. |
| `SHOP-ORDER-01` | Ověření jedné dokončené objednávky v prostředí `test`, včetně potvrzení v izolované schránce. |
| `SHOP-ORDER-02` | Rekapitulace, stav před potvrzením a úspěšné odeslání s potvrzením ve webu. |
| `SHOP-ORDER-03` | Jedna očekávaná objednávka v backendu, izolovaná platba a nulová externí expedice. |
| `SHOP-ORDER-04` | Jedna potvrzovací zpráva pro stejnou objednávku ve zkušební schránce. |

## Převzetí do projektového profilu

Povol `SHOP-ORDER-01` jen v testovacím profilu. Projektový akceptační test
provede checkout se syntetickým účtem, izolovanou schránkou a sandboxovou
nebo vypnutou platební a expediční integrací. Přidělí korelační ID před
průchodem a ověří stav před potvrzením i po něm. Při nejasném výsledku
nejprve dohledá objednávku podle korelace. Samotné potvrzení provádí
projektový test. Web Tester vyhodnocuje jeho připnutý záznam.

```yaml
scenarios:
  SHOP-ORDER-01:
    checkout:
      item:
        sku: lamp-1
        variant: black
        quantity: 1
        currency: CZK
        unit_price: "125.00"
      checkout_total: "135.00"
      payment_mode: sandbox
      correlation_id: order-fixture-001
```

Při volání `enqueue_profile` nastav `scope.environment: test`. Použij
[testovací profil se schválenou adresou](WEB_AUDIT.md#jak-profil-pozná-testovací-prostředí).
Očekávanou cenu včetně dopravy, poplatků a slev uveď jako desetinný text.
Pro průchod bez zpracování platby nastav `payment_mode: disabled`.

### Samostatné výsledky odeslání, backendu a e-mailu

Projektový test provede jedno izolované potvrzení objednávky. Vyber
`SHOP-ORDER-02` a jednu nebo obě navazující kontroly. `SHOP-ORDER-03`
a `SHOP-ORDER-04` čekají na `SPLNĚNO` u `SHOP-ORDER-02` ve stejném
běhu, pro stejný e-shop a stejnou objednávku. Každá má vlastní výsledek.

```yaml
scenarios:
  SHOP-ORDER-02:
    checkout: &test_order
      item: {sku: lamp-1, variant: black, quantity: 1, currency: CZK, unit_price: "125.00"}
      checkout_total: "135.00"
      payment_mode: sandbox
      correlation_id: order-fixture-001
      order_id: test-order-001
  SHOP-ORDER-03:
    checkout: {<<: *test_order}
  SHOP-ORDER-04:
    checkout: {<<: *test_order}
```

Použij skutečné testovací `order_id` z potvrzení jednoho průchodu. Každému
vybranému scénáři dej vlastní `evidence_sha256` a v jeho JSON nastav
odpovídající `context.scenario_id`. Pole podle scénáře vycházejí ze
záznamu popsaného níže.

| Scénář | Pole důkazu mimo `context` |
| --- | --- |
| `SHOP-ORDER-02` | `checkout`, `before_confirmation` a `web_submission` s booleany `submitted_by_customer`, `confirmation_visible` a technickým `order_id`. |
| `SHOP-ORDER-03` | `after_confirmation` se záznamem objednávky, počty, platbou a expedicí. |
| `SHOP-ORDER-04` | Pouze `after_confirmation.confirmation_email` s počtem, izolací a ID objednávky. |

## Záznam průchodu

Exportuj JSON s následujícími údaji. Identifikátory mají být technické
identifikátory testovacích záznamů. Z potvrzovacího e-mailu stačí počet a
odkaz na objednávku.

| Pole | Obsah |
| --- | --- |
| `context` | `run_id`, `site_id`, `environment`, `scenario_id: SHOP-ORDER-01` a `correlation_id` tohoto průchodu. |
| `checkout` | Stejná pole jako projektové `item` a `total` v podobě desetinného textu. |
| `before_confirmation` | Boolean `requires_customer_confirmation` a počty `orders_created`, `payments_created`, `fulfillments_started`. Počítej skutečné záznamy pro korelaci. |
| `after_confirmation` | Boolean `confirmed_by_customer`, `confirmation_id`, počty `orders_created`, `live_payments`, `external_fulfillments` a režimy `payment_mode` a `fulfillment_mode` s hodnotou `sandbox` nebo `disabled`. |
| `after_confirmation.order` | Stejná pole jako `checkout`, dále `order_id` a `confirmation_id` shodné s potvrzením. Při doložené absenci objednávky použij `null`. |
| `after_confirmation.sandbox_payment_count` | Počet sandboxových plateb pro korelaci. Při režimu `sandbox` se očekává jedna, při `disabled` nula. |
| `after_confirmation.sandbox_payment` | `order_id`, `currency` a desetinný text `amount`. Při doložené absenci platby použij `null`. |
| `after_confirmation.confirmation_email` | Boolean `isolated_mailbox`, počet potvrzení `receipt_count`, počet zpráv ven `external_messages` a `order_id` z potvrzení. |

Před předáním do Web Testeru ulož záznam pomocí `core.web_audit.capture.put_blob`
do kořene sdílených artefaktů. Vrácený SHA-256 doplň do
`scenarios.SHOP-ORDER-01.checkout.evidence_sha256` pro daný běh.
Chybějící nebo cizí důkaz dává `NEOVĚŘENO`. Doložený rozpor dává
`NESPLNĚNO`. Report odkazuje na otisk záznamu u vyhodnocených kritérií.

```sh
python -X utf8 -m unittest testing.tests.test_web_order -v
```
