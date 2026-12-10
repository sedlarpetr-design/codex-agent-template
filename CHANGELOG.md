# Changelog

## 2.10.0

- Require confirmed languages and currencies before a new preflight run schedules scenarios for an unconfigured environment. The initial survey records configuration questions, and shops or sites with commerce disabled follow their configured applicability.
- Add a local Web Tester configuration page that displays evidence and saves reviewed language and currency confirmations and history to versioned, per-environment YAML files.
- Extend the Web Tester registry with currency and exchange-rate checks, product-filter persistence, registration and account activation, isolated order and return journeys, analytics, consent, promotions, and stock reservations.
- Track web submissions and follow-up checks separately. Server-side checks use matching run evidence and queue dependencies. Contact-form receipt recovery uses the original reservation without repeating the submission.
- Add a shared communication and operation catalogue with delivery audit, operator-approved recovery, and scoped access for project integrations.

## 2.9.0

- Split offline Web Tester setup, resumable site discovery, capture planning, and shared evidence collection into separate queue jobs.
- Pin validated configuration and checkpoint setup, sitemap traversal, URL discovery, and evidence capture so interrupted work can resume.

## 2.8.2

- Classify terminal agent failures separately from verification verdicts and store retry budgets and diagnostics per job.
- Enqueue one durable notification per terminal failure and track delivery separately. An interrupted send is recorded as unknown and is not retried automatically.
- Web Tester records technical errors in reports and sends a single run-level error notification when setup or report writing fails.
- Site discovery records non-HTML or rejected responses as gaps and continues mapping.
- Preflight supports a configurable mapping error limit and includes its cause in the terminal notification.

## 2.8.1

- Suppress end notifications after a failed report write and mark undelivered notifications as unverified.

- Add optional field-level translation verdicts and ID-checked batched model requests.
- Retry SQLite write transaction acquisition when the database is temporarily busy or locked.
- Report language-check applicability, missing configuration or evidence, and skipped dependencies separately.
- Reduce local translation model calls with explicit programmatic rules and content-fingerprint reuse within and across runs.

## 2.8.0

- Add shared web run preflight, a structured scenario catalogue, and resumable evidence collection.
- Discover language variants and validate regional links and headings across selected language pairs.
- Integrate optional reporting and lifecycle notifications, and document upgrade and rollback.

## 2.7.1 (2026-12-02)

- Let Web Tester projects finalize a selected set of tests through the shared queue and publish an optional JSON report, while keeping individual results available as tests finish.
- Expose the saved report as input to the existing Synthesizer.

## 2.7.0 (2026-12-01)

- Add shared queue evaluation for 18 web scenarios using project snapshots and pinned local JSON or CSV evidence.
- Document catalogue batches and project profile checks during template adoption.
- Add a public template for tracking implementation version pins, environments and AI adapters.
- Verify SQLite archive copies before pruning records and close the hot database when archive initialization fails.

## 2.6.0 (2026-12-01)

- Use the existing project LLM routing for evidence-backed content verification.
- Add catalogue translation comparison and all-direction language switching over a pinned site map.
- Support map-wide measurement of heading hierarchy and other content fields with per-URL evidence.

## 2.5.0 (2026-12-01)

- Unified catalogue with explicit scenario selection and results keyed by catalogue ID.
- Shared snapshot and Chromium interaction adapters, including a loopback-only test form receiver.
- Repeatable local acceptance for 33 scenarios using Chromium, Firefox and a TLS fixture.

## 2.4.0 (2026-11-30)

- Přidáno společné mapování webu a sběr HTTP, HTML, DOM, snímků a souborů
  se sdílenými snapshoty a kontrolou rozsahu.
- Doplněna základní i rozšířená diagnostika v 15 blocích A1–E3.
- Přidán registr 16 scénářů, společné záznamy interakcí a vyhodnocení
  jednotlivých kritérií z doložených artefaktů.
- Přidány volitelné závislosti web-audit a návod v docs/WEB_AUDIT.md.
  Projekt dodává konkrétní profil, pozorování interakcí a živou přejímku.

## 2.3.0

- Společný SQLite koordinátor vybírá připravené úlohy podle priority,
  plánovaného času a pořadí vytvoření. Současnou práci omezuje podle
  kapacity rolí, prostředků a zámků sdílených entit.
- Přidán procesní vstup pro probouzení fronty, jedinou instanci nad
  databází, obnovu po restartu a periodický běh z plánovače OS.
- Databáze šablony a Web Testera z řady 2.2 lze migrovat při zachování
  úloh, historie a důkazů. Opakování ukládá důkazy podle čísla pokusu.
- Přesun do archivu je výchozím nastavením vypnutý.

## 2.2.0

- Rozšířen katalog webových scénářů na 24 položek a doplněno devět kontrol
  a scénář MAP-01 pro zjišťování struktury webu.
- Přidán vzorový spouštěč agenta, kontrakt pluginů a vzory uchování stavu
  webového auditu.
- Přidány volitelné jednosměrné notifikace výsledku a načítání místního
  souboru `.env` ve vzorovém spouštěči.

## 2.0.0 (2026-11-25)

- Oddělené platformově nezávislé jádro od runtime adaptérů; společné kontrakty,
  tři verdikty, kanonické evidence a pravidla auditu jsou v
  `templates/CORE_RULES.md`.
- Přidán Python balíček `core/` s validovanými obálkami, WAL SQLite frontou,
  lease/recovery, závislostmi, URL dávkami, verifierem a bezpečnou syntézou.
- Přidáni specialisté pro soubory, účetní výpočty a webové testy v Chromium /
  Firefoxu s recyklací izolovaných BrowserContext.
- Přidány adaptéry pro Codex, Claude, Antigravity a lokální Ollamu. Codex
  používá `AGENTS.md` a `.codex/` jako autoritativní konfiguraci.
- Přidány místní regresní testy kontraktů, kritérií ověřovatele, fronty a
  fallback syntézy.

## 1.6.2 (2026-11-23)

- Koordinátor vybírá jednotlivé připravené položky napříč schválenými vstupy při uvolnění role. Převzetí chrání zámek položky.
- Výchozí priorita je 10. Nižší číslo má přednost a při shodě rozhoduje pořadí přijetí. Nová prioritní položka nepřerušuje rozpracovanou práci.
- Uživatelská oprava zachová původní ID a historii. Rozpočet pokusů se obnoví pouze u opravované položky.
- Přenositelný příklad a místní regrese pokrývají pozdě přijatou prioritu, výběr z 1 000 položek, ochranu proti dvojímu převzetí a využití ověřeného výsledku z uzavřeného vstupu.

## 1.6.1 (2026-11-23)

- Ověřené výstupy z dokončených seznamů lze použít v nové schválené práci.
- Kapacita role se uvolní po předávce. Zpracování dalšího zdroje může běžet souběžně s ověřováním předchozího.
- Dvě místní regrese pokrývají souběh fází a použití kladného verdiktu z jiného seznamu.

## 1.6.0 (2026-11-23)

- Šablona fronty vybírá připravené položky v pořadí schváleného seznamu. Nezávislé role mohou pracovat souběžně podle kapacity prostředí.
- Návazná práce se uvolní po kladném verdiktu původní položky. Dokončené úlohy se při obnově znovu nepřidělují.
- Přenositelný příklad a čtyři místní regresní testy ověřují výběr připravených položek, obsazené role, závislosti a zastavení. Zámky, deník a skutečné spuštění ověřuje cílový projekt.

## 1.5.0 (2026-11-23)

- Pravidla pro zachování předávek, ověření a auditu při výměně modelu.
- Evidence kroků, samostatně konfigurovatelné hlášení a obnova od potvrzeného kroku.
- Předání původních důkazů a opětovné ověření dotčených položek.

## 1.4.0 (2026-11-22)

- Volitelný profil Testera implementace a vzor předání reportu z místní projektové sady.
- Pravidla pro převzetí testovacího modulu, opakované použití důkazů a přenos obecných regresí zpět do šablony.

## 1.3.0 (2026-11-21)

- Volitelný spouštěč a místní kontrola startu bez modelu. Windows používá MXC. Linux a WSL2 používají Bubblewrap.
- Vzor projektové specifikace pokrývá role, čtení přiděleného PDF a přejímku oprávnění v cílovém prostředí.

## 1.2.0 (2026-11-21)

- Jednotný sedmipoložkový report pro ověřování projektových výstupů a vzor lokální regresní kontroly bez modelu.
- Projektové verdikty jsou SPLNĚNO, NESPLNĚNO a NEOVĚŘENO. Chybějící nebo nedostatečný důkaz vede k NEOVĚŘENO.
- Agentní verdikty, audit, formáty reportů runneru a release gate používají dosavadní rozhraní.
- Adaptéry Slack a Teams jsou odložené bez přidělené verze.

## 1.1.0 (2026-11-20)

- Jádro Codex CLI na Linuxu přes SSH. Přejímka prošla 25 z 25 nativních pokusů v 17 scénářích a 18 z 18 lokálních testů.
- Regresní test chrání projektový audit a reporty před únikem obsahu zadání a chybové diagnostiky. Nové scénáře ověřují pokyn k nepovolené akci v podkladu a oddělené výstupy souběžných analytiků.
- Report má `schema_version: 2`. Pole `input` a `expected` byla odebrána ze záznamů scénářů. Vstupy a očekávání jsou ve verzovaných definicích scénářů testovaného commitu. Nové pole `measurements` shrnuje latenci a dostupné počty tokenů. Čtečky závislé na těchto polích mají rozlišovat verzi schématu.
- Report V1.0.0 vyhodnoť bez převodu s baseline z tagu `v1.0.0`. Ulož výstup `git show v1.0.0:testing/baseline.json` do dočasného souboru a předej ho jako `--baseline` příkazu `python3 -m testing.runner gate --report <původní-report> --baseline <historická-baseline>`. [Postup pro uložené reporty](docs/TESTING.md#uložené-reporty-v100)
- Slack a Teams zůstávají odložené.

## 1.0.0 (2026-11-20)

- Vydání pro Codex CLI na linuxovém serveru s obsluhou přes SSH.
- Přejímka doložila konzolový běh s auditem a odmítnutí skutečného zápisu sandboxem Codexu.

- Izolované scénáře pro koordinátora, analytiky, ověřovatele, opravné cykly a bezpečnostní hranice.
- Strojově čitelné reporty, samostatný kandidát baseline a deterministická kontrola vydání.
- Rozpor mezi vlastním verdiktem ověřovatele a stavem koordinátora blokuje vydání.

Při přechodu z výchozího commitu zůstávají existující zadání platná. Testy spouští nový příkaz uvedený v [návodu](docs/TESTING.md). Pro návrat lze použít čistou pracovní kopii výchozího commitu `3af0952`. Reporty a zapisovaný audit jsou pracovní data mimo Git.
