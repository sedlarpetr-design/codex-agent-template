# Rezervace skladu v e-shopu

| Scénář | Co ověřuje |
| --- | --- |
| `UX-WIKI-03` | Varianty a množství v košíku, mezisoučet a stav po odebrání položky a opětovném otevření. |
| `SHOP-STOCK-01` | Vznik skladové rezervace a její uvolnění po odebrání položky a po vypršení rezervace. |

## Převzetí do projektového profilu

Povol oba scénáře v profilu prostředí `test`. Fronta uvolní
`SHOP-STOCK-01` až po výsledku `SPLNĚNO` u `UX-WIKI-03` ve stejném
běhu. Při chybě nebo chybějícím webovém důkazu report uvede předchůdce
v `blocked_by`.

V obou kontrolách použij stejnou variantu a množství. Projektový
akceptační test použije izolovaný sklad se známým výchozím množstvím
a dva oddělené košíky. V jednom položku odebere před vypršením
rezervace. U druhého nechá rezervaci vypršet a doloží stav po
zpracování expirace. Změny košíku provádí projektový test. Web Tester
vyhodnocuje záznam z košíku a z autoritativního skladového systému.

Pokud projekt pořizuje serverové důkazy až po webové kontrole, zařaď
nejprve samotný `UX-WIKI-03`. Po jeho kladném výsledku proveď oba
testovací průchody a přidej `SHOP-STOCK-01` přes `enqueue_catalogue`
se stejným `run_id` a rozsahem projektu.

```yaml
scenarios:
  UX-WIKI-03:
    applicable:
      C1: {operator: eq, expected: true}
      C2: {operator: eq, expected: true}
      C3: {operator: eq, expected: true}
    # Doplň evidence_bindings pro webové pozorování.
  SHOP-STOCK-01:
    stock_reservation:
      sku: lamp-1
      variant: black
      warehouse_id: warehouse-test
      quantity: 2
      correlation_id: stock-reservation-fixture-001
```

Dostupné množství znamená množství dostupné k prodeji po započtení
rezervací. Odečty pořizuj na stejném SKU, variantě a skladu. V průběhu
případu vyhraď tuto testovací zásobu pro daný scénář. Časy zapisuj
ve formátu ISO 8601 s časovým pásmem.

## Záznam průchodů

| Klíč JSON | Obsah |
| --- | --- |
| `context` | `run_id`, `site_id`, `environment`, `scenario_id: SHOP-STOCK-01` a `correlation_id` daného běhu. |
| `removed` a `expired` | Každý obsahuje vlastní `cart_id`, výchozí `available_before` a objekty `reserved` a `after`. Případ `removed` navíc obsahuje skutečný čas odebrání `removed_at`. |
| `reserved` | `cart_id`, `reservation_id`, `sku`, `variant`, `warehouse_id`, rezervované `quantity`, dostupné `available`, `state: active`, `created_at` a `expires_at`. |
| `after` | Stejné identifikátory košíku, rezervace, varianty a skladu. Obsahuje `state`, `checked_at`, `available` a `reserved_quantity`. U dokončeného uvolnění přidej `released_at` a `reason` s hodnotou `cart_removed` nebo `expired`. |
| `isolation` | Boolean `sandbox_inventory`, `warehouse_id` a počty `external_reservations` a `orders_created`. Oba počty mají být nula. |

Ulož JSON přes `core.web_audit.capture.put_blob` do sdílených artefaktů
a SHA-256 doplň do
`scenarios.SHOP-STOCK-01.stock_reservation.evidence_sha256`.
Chybějící důkaz nebo kontrola stále aktivní rezervace před expirací
dává `NEOVĚŘENO`. Doložené předčasné uvolnění, scházející uvolnění po
expiraci nebo nesprávné množství dávají `NESPLNĚNO`.

```sh
python -X utf8 -m unittest testing.tests.test_web_stock_reservation -v
```
