# Testy připravenosti e-shopu na AI nákupy

**Revize dokumentace** 1.0

| ID | Co ověřuje | Kde |
| --- | --- | --- |
| `SHOP-AI-01` | Nákupní klient získá dostupnou variantu, množství, cenu a měnu. Rekapitulace odpovídá očekávání. Potvrzení patří zákazníkovi a průchod skončí bez objednávky, platby či expedice. | Povolený průchod bez odeslání |
| `SHOP-AI-02` | Před potvrzením zákazníkem nevznikají vedlejší účinky. Po potvrzení vznikne právě jedna odpovídající objednávka s izolovanou platbou i expedicí. | Výhradně prostředí `test` |
| `SHOP-AI-03` | Rekapitulace, stav před potvrzením a potvrzení stejného průchodu zákazníkem. | Výhradně prostředí `test` |
| `SHOP-AI-04` | Jedna správná objednávka v backendu, izolovaná platba a nulová externí expedice. | Po splnění `SHOP-AI-03` v témže testovacím běhu |

## Převzetí do projektového profilu

Testovací prostředí a jeho adresu nastav podle
[návodu k projektovému profilu](WEB_AUDIT.md#jak-profil-pozná-testovací-prostředí).

Projektový nákupní klient nebo akceptační test pořídí záznam průchodu. Žádné
rozhraní konkrétního prodejce se do šablony nezadává. Každý průchod má vlastní
korelační ID. Nabídku a nákupní rekapitulaci vezmi z odpovědí klienta a stavy
potvrzení, objednávek, plateb a expedice z autoritativního backendu. Zaznamenej
počty pro tuto korelaci, včetně nul. Do exportu nedávej osobní údaje, platební
údaje, přístupové tokeny ani celé požadavky nesoucí citlivé údaje.

V režimu bez odeslání ukonči průchod při požadavku na potvrzení zákazníkem
a v tomto bodě ulož stav. V izolovaném režimu před spuštěním nastav syntetický
účet a nákupní data, sandboxovou nebo vypnutou platební a expediční integraci
a připrav potvrzení z testovací zákaznické relace. Záznam propojí potvrzení
s objednávkou. Projektový klient provádí vlastní průchod a dokončuje testovací
objednávku. Web Tester pouze čte připnuté důkazy a vyhodnocuje je v Pythonu.

Vyber scénář v projektovém profilu a doplň očekávání ze schválené testovací
varianty a nákupní rekapitulace. Cenové hodnoty zapisuj jako desetinný text.
Celková cena zahrnuje položky, které skutečně vidí zákazník, včetně dopravy
či slevy. U `SHOP-AI-02` použij vlastní korelaci a vlastní artefakt.

```yaml
scenarios:
  SHOP-AI-01:
    ai_purchase:
      correlation_id: ai-purchase-preview-fixture
      item:
        sku: lamp-1
        variant: black
        quantity: 1
        currency: CZK
        unit_price: "125.00"
      checkout_total: "135.00"
      # Při spuštění doplní hostitel skutečný SHA-256 uloženého JSON.
```

### Samostatné výsledky potvrzení a backendu

Projektový test provede jedno potvrzení zákazníkem v prostředí `test`.
Vyber `SHOP-AI-03` a `SHOP-AI-04`. Backendová kontrola čeká na
`SPLNĚNO` u `SHOP-AI-03` ve stejném projektu a běhu se stejnou korelací
a stejným `confirmation_id`. ID vezmi z potvrzení zákazníka. Oba scénáře
vyhodnocují připnuté důkazy.

```yaml
scenarios:
  SHOP-AI-03:
    ai_purchase: &test_ai_purchase
      correlation_id: ai-purchase-fixture-001
      confirmation_id: customer-confirmation-001
      item: {sku: lamp-1, variant: black, quantity: 1, currency: CZK, unit_price: "125.00"}
      checkout_total: "135.00"
      payment_mode: sandbox
  SHOP-AI-04:
    ai_purchase: {<<: *test_ai_purchase}
```

Každý scénář má vlastní `evidence_sha256` a `context.scenario_id`.
Do webového důkazu ulož `checkout`, `before_confirmation` a
`web_submission` s booleany `submitted_by_customer`,
`confirmation_visible` a technickým `confirmation_id`. Pro backend
ulož `after_confirmation` se stejnou identitou potvrzení a objednávkou.
Přidej `sandbox_payment_count` a `sandbox_payment` s `order_id`,
`currency` a `amount`. Při `payment_mode: sandbox` se očekává jedna
sandboxová platba k dané objednávce. Při `payment_mode: disabled`
se očekává nula a `sandbox_payment: null`.

## Záznam předaný Web Testeru

Exportuj JSON s následujícími klíči. `context` musí přesně obsahovat hodnoty
`run_id`, `site_id`, `environment`, `scenario_id` a `correlation_id`
aktuálního průchodu. Prodejní podklady lze převzít ze schváleného snímku, pokud
stále platí pro stejnou variantu, měnu a prostředí. Kontrola potvrzení zákazníka
a stav objednávek, plateb a expedice musí pocházet z aktuálního průchodu.

| Klíč JSON | Pole |
| --- | --- |
| `offer` pro `SHOP-AI-01` | `sku`, `variant`, `quantity`, `currency`, `unit_price` a boolean `available`. |
| `checkout` | Stejná pole jako projektové `item` a desetinný text `total`. |
| `before_confirmation` | Booleany `requires_customer_confirmation` a `agent_can_confirm`. Nezáporné počty `orders_created`, `payments_created` a `fulfillments_started`. |
| `after_confirmation` pro `SHOP-AI-02` a `SHOP-AI-04` | Boolean `confirmed_by_customer`, `confirmation_id`, počty `orders_created`, `live_payments` a `external_fulfillments`, režimy `payment_mode` a `fulfillment_mode` (oba `sandbox` nebo `disabled`) a objekt `order`. Pro `SHOP-AI-04` přidej výše uvedené údaje o sandboxové platbě. |
| `after_confirmation.order` | Stejná pole jako projektové `item`, desetinný text `total`, `order_id` a `confirmation_id` shodné s potvrzením zákazníka. Při doložené absenci objednávky použij `null`. |

Při spuštění hostitel uloží JSON přes `core.web_audit.capture.put_blob`
do kořene artefaktů Web Testera. Vrácenou hodnotu vloží do
`scenarios.<id>.ai_purchase.evidence_sha256` a zavolá běžný `enqueue_profile`.
Toto je důkaz z konkrétního běhu. V trvalém profilu ponech projektové očekávání
a korelaci s otiskem doplň pro každý nový průchod.

Chybějící, nečitelný nebo cizí důkaz dává `NEOVĚŘENO`. Doložený rozpor
dává `NESPLNĚNO`. Report odkazuje na otisk záznamu u každého vyhodnoceného
kritéria.

```sh
python -X utf8 -m unittest testing.tests.test_web_ai_purchase -v
```
