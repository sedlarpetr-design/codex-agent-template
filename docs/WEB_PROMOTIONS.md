# Slevové kódy a jejich limit použití

| Scénář | Co ověřuje |
| --- | --- |
| `SHOP-PROMO-01` | Dopad platného a neplatného kódu na cenu a očekávanou hlášku. Lze použít schválené uložené podklady. |
| `SHOP-PROMO-02` | Čerpání omezeného kódu po potvrzení objednávky, zachování limitu po neplatném kódu a pravidlo pro opuštěný košík. |

## Převzetí do projektového profilu

Oba scénáře můžeš vybrat v jednom profilu prostředí `test`. Fronta
uvolní `SHOP-PROMO-02` až po výsledku `SPLNĚNO` u `SHOP-PROMO-01`
ve stejném běhu. Chybný nebo neověřený webový výsledek serverovou část
zablokuje a report označí předchůdce v `blocked_by`.

Pokud backendový důkaz vzniká až po webové kontrole, zařaď nejprve
samotný `SHOP-PROMO-01`. Po jeho kladném výsledku proveď izolované
průchody a přidej `SHOP-PROMO-02` přes `enqueue_catalogue` se stejným
`run_id` a rozsahem projektu. Před nasazením závislosti může být ve
frontě dříve zařazený serverový scénář. Vyhodnotí se jen při již
kladném výsledku webového scénáře ve stejném běhu.

Projektový akceptační test použije izolovanou kampaň s dostupnými
použitími, stejnými kódy pro webovou a serverovou kontrolu a třemi
oddělenými relacemi pro ověření limitu.
V jedné potvrdí testovací objednávku s platným kódem, v druhé zadá
neplatný kód a ve třetí opustí košík s přijatým platným kódem.
V každém průchodu zaznamená zůstatek téhož limitu před krokem a po něm
a počet čerpání z backendu. U dokončené objednávky ověří vazbu čerpání
na tuto objednávku. Objednávku provede pomocí izolovaných integrací
[nákupního testu](WEB_ORDER.md).

Pro opuštěný košík předej ustálený výsledek po lhůtě stanovené projektem.
`abandoned_consumes` určuje, zda má po této lhůtě zůstat čerpání nula,
nebo jedno použití. Projektový akceptační test provádí vlastní průchody.
Web Tester vyhodnocuje připnutý záznam.

```yaml
scenarios:
  SHOP-PROMO-01:
    applicable:
      C1: {operator: eq, expected: true}
      C2: {operator: eq, expected: true}
      C3: {operator: eq, expected: true}
    # Doplň evidence_bindings pro webové pozorování.
  SHOP-PROMO-02:
    promotion:
      correlation_id: promo-limit-test-001
      limit_id: test-campaign-limit
      coupon_id: valid-fixture
      invalid_coupon_id: invalid-fixture
      abandoned_consumes: false
```

Hodnoty `coupon_id` a `invalid_coupon_id` jsou technické identifikátory
testovacích kódů. Do záznamu ulož identifikátory a počty. Pokud projekt
testuje limit kampaně i limit na účet, pro každý limit připrav vlastní
případ a korelaci.

## Záznam průchodů

| Klíč JSON | Obsah |
| --- | --- |
| `context` | `run_id`, `site_id`, `environment`, `scenario_id: SHOP-PROMO-02` a `correlation_id` tohoto běhu. |
| Společná pole v `confirmed`, `invalid` a `abandoned` | Rozdílné `checkout_id`, stejné `limit_id`, `entered_coupon_id`, boolean `accepted` a nezáporné počty `remaining_before`, `remaining_after` a `redemption_count`. Před každým průchodem má být dostupné alespoň jedno použití. |
| `confirmed` | Navíc boolean `order_confirmed` a identifikátory `order_id` a `redemption_order_id`. Druhý pochází ze záznamu čerpání a musí odpovídat objednávce. |
| `abandoned` | Navíc booleany `checkout_abandoned`, `order_confirmed` a `settled`. Hodnota `settled: true` dokládá, že uplynula lhůta platná pro opuštěný košík. |
| `isolation` | `limit_id`, boolean `isolated_campaign` a počet registrovaných čerpání mimo test `external_redemptions`. |

Ulož JSON přes `core.web_audit.capture.put_blob` do sdílených artefaktů a
vrácený SHA-256 doplň do `scenarios.SHOP-PROMO-02.promotion.evidence_sha256`.
Chybějící důkaz nebo nedoběhnutá lhůta znamená `NEOVĚŘENO`. Doložený
rozpor znamená `NESPLNĚNO`.

```sh
python -X utf8 -m unittest testing.tests.test_web_promotions -v
```
