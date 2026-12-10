# Registrace zákaznického účtu

Šablona odděluje průchod bez odeslání, přezkum pravidel ochrany účtu a
izolované odeslání. Každý scénář má vlastní výsledek ve společném reportu.

| Scénář | Kdy jej použít | Co ověřuje |
| --- | --- | --- |
| `SHOP-REG-01` | Povolený veřejný nebo testovací průchod. | Registrační stránku, povinná pole, volby souhlasu, klávesnicový průchod a případnou cestu bez účtu. Prohlížeč prochází navigaci a přepíná fokus bez kliknutí na odeslání. |
| `SHOP-REG-02` | Přezkum schválené konfigurace nebo výstupu bezpečnostní přejímky. | Doložené ověření identity, relaci, platnost ověření, omezení opakování a ochranu osobních a přístupových údajů. |
| `SHOP-REG-03` | Výhradně prostředí `test` s autorizovaným loopback příjemcem a izolovanou schránkou. | Jeden syntetický registrační POST, potvrzení e-shopu, právě jeden účet v požadovaném stavu a jedna ověřovací zpráva v testovací schránce. |
| `SHOP-REG-04` | Samostatné webové odeslání v prostředí `test`. | Jeden testovací POST, jeho HTTP výsledek a potvrzení ve webu. |
| `SHOP-REG-05` | Po splnění `SHOP-REG-04` ve stejném běhu. | V backendu existuje právě jeden účet pro danou korelaci ve sjednaném stavu. |
| `SHOP-REG-06` | Po splnění `SHOP-REG-04` ve stejném běhu. | Izolovaná schránka přijala právě jednu ověřovací zprávu pro syntetického zákazníka. |
| `SHOP-REG-07` | Výslovně povolená aktivace v prostředí `test` po splnění `SHOP-REG-05` i `SHOP-REG-06`. | Otevření ověřovacího odkazu a přechod stejného účtu z `pending_verification` do `active`. |

## Jak převzít scénáře ze šablony

Připni vydaný tag i commit jako u ostatních [projektových implementací](IMPLEMENTATIONS.md).
V `preflight.features` nastav `account_registration: true` pro projekty s
registrací. Vyber jen scénáře příslušného prostředí. Prohlížeč a síťový
rozsah používají stávající konfiguraci Web Testera. Lokální ochrana šablony
povolí zápis jen přes jeden určený POST na stejné loopback origině.

### Průchod bez odeslání

Použij `interaction.action: registration_preview`. Cesty z košíku či z
účtu nastav jako známé URL a selektory. Přípustné kroky jsou prostá
navigace, obnovení, návrat, kontrola viditelnosti a fokus přes `Tab` či
`Shift+Tab`. Pro mobil zvol projektový `browser_profile`. Scénář odmítne
`Enter`, kliknutí nebo odesílací interakci už při přípravě profilu.

```yaml
scenarios:
  SHOP-REG-01:
    url: https://shop.example.test/ucet/
    applicable:
      C1: {operator: eq, expected: true}
      C2: {operator: eq, expected: true}
      C3: {operator: eq, expected: true}
    interaction:
      action: registration_preview
      expected:
        checkpoints:
          - {criterion: C1, selector: 'form#registration'}
          - {criterion: C2, key: Tab, selector: '#email', focused: true}
          - {criterion: C3, selector: 'a#guest-checkout'}
```

U `SHOP-REG-02` nastav C1–C3 jako povinné hodnoty `eq: true` a k nim
připoj `evidence_bindings` s relativním souborem, SHA-256 a příslušným polem
schváleného auditního exportu. C1 dokládá identitu a relaci, C2 platnost a
omezení pokusů, C3 ochranu údajů. Pro pasivní signály veřejného formuláře
použij stávající `WEB-FORM-04`. Schopnost serveru zabránit zneužití musí
být doložena rozhodným projektovým podkladem. Chybějící důkaz znamená
`NEOVĚŘENO`.

### Izolované odeslání

Webový fixture a korelační potvrzení zprovozni na stejné loopback origině
například na `127.0.0.1`. Projekt má vyhrazený testovací účet a lokální
záchytnou poštu. Konkrétní jednotku odeslání autorizuj v `profile_context`
a použij unikátní `correlation_id`. Šablona z něj vytvoří adresu ve tvaru
`reg-001@registration.invalid` a jednorázové testovací heslo. Povolený
formát je běžný HTML formulář s tělem `application/x-www-form-urlencoded`.
Pravidlo pro POST zkontroluje syntetickou adresu v odesílaném poli.

```yaml
scenarios:
  SHOP-REG-03:
    url: http://127.0.0.1:8080/registrace
    applicable:
      C1: {operator: eq, expected: true}
      C2: {operator: eq, expected: true}
      C3: {operator: eq, expected: true}
    profile_context:
      authorized_test_registration: true
      isolated_mailbox: true
      correlation_id: reg-001
    interaction:
      action: registration_submission
      expected:
        post_url: http://127.0.0.1:8080/registrace
        receipt_url: http://127.0.0.1:8080/test/registrace/potvrzeni
        email_field: email
        email_selector: '#email'
        password_selector: '#password'
        submit_selector: '#register'
        confirmation_selector: '#confirmation'
        confirmation_text: Testovací účet čeká na ověření
        account_state: pending_verification
```

Testovací prostředí a jeho adresu nastav podle
[návodu k projektovému profilu](WEB_AUDIT.md#jak-profil-pozná-testovací-prostředí).

Po POSTu testovací endpoint vrací JSON podle předaného `correlation_id`.
Rozhodná pole jsou `correlation_id`, `account_count`, `account_state`,
`verification_count` a `isolated_mailbox`. Šablona ukládá jen tyto
omezené skutečnosti a výsledek vizuálního potvrzení. Jestliže výsledek
POSTu po pádu nelze potvrdit, běh jej neopakuje. Skutečný stav dohledá
obsluha podle korelačního ID v testovacím příjemci.

### Samostatné odeslání, kontrola účtu a kontrola e-mailu

Pro stejnou korelaci vyber buď kompatibilní společný scénář `SHOP-REG-03`,
nebo samostatné odeslání `SHOP-REG-04` a jednu či obě navazující kontroly.
Obě kontroly vyžadují výsledek `SPLNĚNO` z `SHOP-REG-04` ve stejném
běhu a prostředí se stejnou korelací. Každá má vlastní výsledek a čeká
jen na webové odeslání. Průchod `SHOP-REG-01` lze spustit samostatně.

```yaml
scenarios:
  SHOP-REG-04:
    url: http://127.0.0.1:8080/registrace
    applicable:
      C1: {operator: eq, expected: true}
      C2: {operator: eq, expected: true}
    profile_context:
      authorized_test_registration: true
      isolated_mailbox: true
      correlation_id: reg-001
    interaction:
      action: registration_submission
      expected:
        post_url: http://127.0.0.1:8080/registrace
        email_field: email
        email_selector: '#email'
        password_selector: '#password'
        submit_selector: '#register'
        confirmation_selector: '#confirmation'
        confirmation_text: Testovací účet čeká na ověření
  SHOP-REG-05:
    applicable:
      C1: {operator: eq, expected: true}
    registration_receipt:
      receipt_url: http://127.0.0.1:8080/test/registrace/ucet
      correlation_id: reg-001
      account_state: pending_verification
  SHOP-REG-06:
    applicable:
      C1: {operator: eq, expected: true}
    registration_receipt:
      receipt_url: http://127.0.0.1:8080/test/registrace/posta
      correlation_id: reg-001
```

Oba čtecí endpointy musí být na loopback adresách v povoleném rozsahu
běhu. Dostanou jediné `GET` s parametrem `correlation_id`, bez následování
přesměrování. Backend vrací `correlation_id`, `account_count` a
`account_state`. Záchytná schránka vrací `correlation_id`,
`verification_count`, `isolated_mailbox` a `recipient`. Schránka má
počítat ověřovací zprávy pro konkrétní registraci. Při asynchronní poště
má testovací endpoint vrátit rozhodný počet až po uplynutí projektové
lhůty pro doručení, případně vrátit nedostupný výsledek.

Chybějící nebo nekorelovaný výsledek je `NEOVĚŘENO`. Doložený chybný
počet, stav nebo příjemce je `NESPLNĚNO`. Důkaz ukládá počet a shodu,
bez těla zprávy, adresy či ověřovacího tokenu. `SHOP-REG-06` ověřuje
doručení.

### Aktivace přes ověřovací e-mail

Do stejného testovacího profilu s `SHOP-REG-04`, `SHOP-REG-05` a
`SHOP-REG-06` přidej následující scénář. V `SHOP-REG-05` nastav
`account_state: pending_verification`. Aktivace čeká na splnění obou
kontrol se stejnou korelací v jednom běhu.

```yaml
  SHOP-REG-07:
    applicable:
      C1: {operator: eq, expected: true}
      C2: {operator: eq, expected: true}
      C3: {operator: eq, expected: true}
    registration_activation:
      authorized_test_activation: true
      activation_url: http://127.0.0.1:8080/test/registrace/aktivovat
```

Testovací backend v odpovědi pro `SHOP-REG-05` přidá stabilní technické
`account_id`. Schránka v odpovědi pro `SHOP-REG-06` přidá
`activation_url` z ověřovací zprávy pro syntetického zákazníka.
Odkaz musí přesně odpovídat schválené loopback cestě s jediným parametrem
`token`. Testovací token má 16 až 512 znaků z množiny
`A–Z`, `a–z`, `0–9`, `_` a `-`. Projektový adaptér zpřístupňuje
odkaz výhradně v izolované schránce.

Web Tester bezprostředně před aktivací znovu ověří jeden čekající účet
a odpovídající zprávu. Rezervuje jeden pokus a pošle jediný `GET`
na ověřovací odkaz bez následování přesměrování. Backend musí po použití
odkazu doložit stejný `account_id` ve stavu `active`. Důkaz ukládá jen
korelaci a výsledky kritérií. Při nejasném výsledku se odkaz znovu
automaticky nepoužije. Skutečný stav dohledá obsluha v testovacím backendu.

## Přejímka

```sh
python -X utf8 -m unittest testing.tests.test_web_registration -v
```

Přejímka pokrývá odmítnutí odeslání mimo `test` a bez izolované schránky,
blokaci skutečné adresy, ochranu proti opakování po přerušení a redakci
odpovědi příjemce. Prohlížečová část potřebuje Playwright a Chromium.
V projektu dolož nula POSTů u průchodu bez odeslání a právě jeden testovací
POST u izolované registrace. U rozdělených kontrol dolož dva samostatné
výsledky po úspěšném odeslání a žádné čtení při neúspěšném nebo
nedoloženém odeslání. Pro aktivaci ověř otevření odkazu právě jednou,
zachování identity účtu a blokaci při neúspěchu kteréhokoli předchůdce.
