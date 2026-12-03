# CashFlow Agent Notes

## Project Overview

CashFlow is a Flutter family cashback assistant. It manages cards, cashback categories, monthly plans, bank confirmation, partner offers, MCC rules, and personal subscription renewals. The app keeps account-scoped local caches and synchronizes with a backend API over HTTP.

Main user flows:

- View active cashback categories, sorted by cashback percent.
- Build a manual monthly selection plan and confirm selections imported from banks.
- Review and classify personal partner offers.
- «Платежи»: track subscription renewals, recurring payments anchored to a due day and
  one-off payments; mark them paid; schedule local reminders on Android.
- «Ещё → Промокоды и баллы»: paste an SMS/messenger text, parse it into a promo
  code / offer or a points balance with an expiry date, remind before it burns.
- Manage banks, users, and cards from settings screens.
- Import and publish MCC rule revisions from administrative screens.

## Tech Stack

- Flutter / Dart.
- Dart SDK constraint: `^3.6.2`.
- State management: `provider` with a single `DataProvider` registered in `main.dart`.
- HTTP client: `http`.
- Local persistence: `shared_preferences` for small collections; IndexedDB (web)
  and atomic application-support files (native) for MCC snapshots and the
  partner-offer cache.
- UI: Material widgets, mostly direct `Scaffold`, `AppBar`, `ListView`, `GridView`, forms, dialogs.
- Lints: `flutter_lints` via `analysis_options.yaml`.
- Platforms present: Android, iOS, web, Windows, Linux, macOS.

## Important Files

- `lib/main.dart` initializes Flutter, restores authentication, and registers `DataProvider`.
- `lib/providers/data_provider.dart` owns application state, backend calls, local cache, and mutations.
- `DataProvider` remains a compatible facade; `lib/services/reference_data_store.dart`,
  `api_client.dart`, `mcc_cache_store.dart`, and `import_coordinator.dart` own the extracted
  reference collections, authenticated transport, bounded MCC cache, and import stages.
- `lib/services/monthly_plan_projection.dart` and `card_context.dart` contain pure plan
  calculations and card/bank/owner presentation. `lib/utils/cashback_period.dart` and
  `lib/services/business_clock.dart` define calendar periods and Moscow business dates.
- `../docs/refactoring-handoff.md` records which original refactoring items are
  complete or partial and where to continue. Do not infer completion from extracted
  files alone; DataProvider and backend separation remain partial.
- `lib/models/` contains plain model classes with `fromJson` factories and static `toJson` methods.
- `lib/screens/home_screen.dart` defines the five-destination adaptive shell: Benefit, Plan, Offers, Payments («Платежи»), and More.
- «Платежи» has two modes, «Календарь» (default) and «Список»; the last mode and
  whether the month card is collapsed are kept in SharedPreferences
  (`payments.viewMode`, `payments.calendarCollapsed`). The calendar
  (`payments_calendar_view.dart`) is a month heat map of day sums with per-kind
  totals plus «Ближайшие 7 дней»; its occurrences, sums and reminder-state labels
  come from `lib/services/payment_calendar.dart` (anchored schedules for unpaid
  dates, records for paid ones; sums use one currency, RUB when present).
- `lib/screens/payments_hub_screen.dart` is one list grouped into Подписки /
  Регулярные / Разовые (`buildPaymentsOverview`); every current item shows its next
  due date and a reminder button that edits `reminder_days` in place. «Добавить»
  asks which kind; the archive toggle shows archived and paid items. Expanded
  width puts the details beside the list. `planned_payments_screen.dart` holds
  payment details and the editor.
  Due-date math is `lib/services/payment_schedule.dart` (mirrors
  `backend/payment_schedule.py`); dates use the Moscow business day.
- `lib/services/reminder_notification_service.dart` schedules reminders for every
  `ReminderKind` (own id block and `"<kind>:<id>"` payload; bare legacy ids mean a
  subscription). `reminder_sources.dart` maps entities to specs. Add a new kind
  there instead of a new service. Blocks: 1 subscriptions, 2 payments,
  3 promo codes (`"promo:<id>"`; a tap opens «Промокоды и баллы» over «Ещё»).
  Payment reminders have buttons (`ReminderKind.actions`) and a due-dated payload
  `"payment:<id>@YYYY-MM-DD"`. «Напомнить позже» re-posts the shown text after
  `reminderSnoozeDelay` (1 h) into the last slot (`ReminderKind.snoozeSlot`) from the
  background isolate (`onReminderNotificationBackgroundResponse`); synchronization
  keeps that copy while the same due date is still open. «Сделано» opens the app and
  `DataProvider.completePaymentFromReminder` marks that occurrence paid (stale
  notifications change nothing). Android needs the plugin's `ActionBroadcastReceiver`
  in the manifest.
- `lib/screens/promos_screen.dart` holds the promo list, details and editor
  (`PromoEditScreen(initialText:)` is the entry point for a future share intent).
  `lib/models/promo_model.dart` derives active/expired/used/archived from the
  Moscow business day. Parsing is server-side (`backend/promo_parser.py`);
  `lib/services/promo_text_fallback.dart` is the offline date/code fallback.
  An item created without network is cached with `pending` and a `client_id`
  and uploaded idempotently by `fetchPromos()`.
- `lib/screens/cashback_screen.dart` shows searchable active cashback categories and benefit states.
- Card balances (ZenMoney via the server): `models/card_balance_model.dart`,
  `services/card_balance_api.dart`, `DataProvider.fetchCardBalances()` /
  `cardBalanceView(cardId)` (account-scoped cache `cardBalances`; a cached copy is
  flagged until the server answers). Render only through
  `screens/widgets/card_balance_label.dart`, which always pairs the amount with its
  `fetched_at` freshness and mutes data older than 6 h, cached or not updating.
  `cardBalanceView` returns null when the integration is off or the card is
  unmapped — show nothing then. Mapping and the admin token live in
  `screens/settings/card_balances_settings_screen.dart`.
- `lib/screens/monthly_cashback_screen.dart` handles monthly category selection and bulk category entry.
  A card header in «По банкам» opens `CardCashbackScreen(initialMonth:)` for the plan's month.
- `lib/screens/plan_confirmation_screen.dart` («Подтверждение в банках») has two explicit
  stages per card: 1) open the owner's browser profile with the plan checklist
  (`launchCashbackImport`), 2) «Проверить выбор» imports the downloaded JSON through
  `screens/widgets/cashback_json_import.dart` (`importCashbackJsonFile(userId:)`; the
  plain `importCashbackJson` picks the owner from `CashbackImportSession`) and shows
  what the bank confirmed. A bank selection outside the plan is accepted, never
  reported as an error: the server import adds it to the plan, the screen labels it
  «Выбрано в банке», and «Принять выбор банка» drops planned categories the bank did
  not confirm. The extension side-panel checklist uses the same neutral wording.
- `lib/screens/partner_offers_screen.dart` shows the account-scoped partner offer catalogue;
  filtering, sorting and the category breakdown live in `lib/services/partner_offer_catalog.dart`.
- `lib/screens/cards_screen.dart` («Карты и категории», opened from More) and
  `card_cashback_screen.dart` show what is selected per card (`services/card_cashback_overview.dart`).
  Benefit offer details pass `offerMonth(category, today)` as `initialMonth`.
- `lib/screens/subscriptions_screen.dart` holds subscription details (renewal payments,
  archive) and the editor.
- `lib/screens/more_screen.dart` contains refresh, import, date, administration, session, and logout actions.
- `lib/screens/settings/` contains CRUD screens for banks, users, and cards.
- `lib/utils/category_info.dart` maps category names to Material icons and colors.
- `test/widget_test.dart` contains a current smoke test that starts `MyApp` with `DataProvider`.

## Data Flow

`DataProvider` is the central source of truth.

- On startup, `main.dart` creates `DataProvider`, calls `initialize()`, then registers it before `runApp`.
- `DataProvider.initialize()` restores the saved bearer and verified identity, then loads
  account-scoped caches without waiting for network validation. It validates `auth/me`
  and refreshes data in the background. Transport failure preserves the local session;
  a server 401 clears it. A bearer without a saved identity still needs online validation.
- Everything before `runApp` delays the first frame (the native splash stays up), so
  keep network and large reads out of `initialize()`. The MCC cache is read after the
  first rasterized frame (`afterFirstFrame`); see
  `../docs/incident-2026-10-15-slow-android-start.md`.
- All HTTP goes through `TimeoutClient` (15 s to response headers, 30 s for the body);
  a timeout is a transport failure and keeps a verified session.
- `AppLog` records startup stages and every request (method, path without query,
  status, duration) with wall time and ms since process start. Never log tokens,
  bodies or personal data. On Android the file is readable from release builds:
  `adb pull /sdcard/Android/data/com.example.cash_app/files/logs/cashflow.log`.
  Logcat on the user's phone keeps only ~20 minutes.
- Secure session fields are written sequentially: concurrent first writes can race the
  web storage encryption-key creation and make the next startup unable to decrypt them.
- `fetchAllData()` loads banks, users, cards, active cashback, cashback categories, partner offers, and subscriptions from the backend.
- Fetched data is cached to `SharedPreferences`.
- UI screens read state through `Provider.of<DataProvider>(context)` or `Consumer<DataProvider>`.
- Mutating methods call the backend first, update in-memory lists, then call `notifyListeners()`.

Cached collections use API URL/account-scoped keys (`data:v1:<url>:<user>:<name>`).
A signed-in `loadLocalData()` deletes the old unscoped keys (`banks`, `users`, `cards`,
`cashbackCategories`, `activeCashbackCategories`, `subscriptions`,
`partnerOffers:<id>`). On Windows each preference write rewrites the whole
`shared_preferences.json`, so keep large or dead entries out of it.
- The partner-offer catalogue (~1.3 MB) is not in SharedPreferences:
  `lib/services/partner_offer_cache_store.dart` keeps it under the same scoped key
  (`data:v1:<url>:<user>:partnerOffers`) in application-support `partner-offers-v1/`
  (native, `FileMccStorage` generations) or the IndexedDB database
  `cashflow-partner-offers-v1` (web), via `createNamedStorage` in
  `mcc_cache_storage.dart`. An old preference copy is moved on first read and
  deleted only after the dedicated write succeeded. Startup reads it after the first
  frame and login reads it in the background; a finished download wins over it.
  Tests inject `PartnerOfferCacheStore(storage: MemoryMccStorage())`.
- `MccRepository` returns cached MCC results immediately and revalidates in the background.
  Complete snapshots and dated individual-answer overlays are separate, scoped by API URL,
  account and date. A successful single-code request must never replace the complete base.
- `MccCacheStore` migrates legacy SharedPreferences data only after a successful dedicated
  storage write. It keeps a latest-snapshot pointer, up to three dates per scope, and a
  32 MiB logical-record budget; native recovery generations add physical disk overhead.
- Schema 3 stores normalized revisions, a server-computed sparse MCC index/defaults,
  and separate offer bindings. The reader retains compatibility with schemas 1 and 2.

## Backend Contract

The app uses a REST API base URL supplied at build time:

```text
--dart-define=CASHFLOW_API_URL=https://host:port
```

Without a build-time override, the app uses the production API:

```dart
https://cash-flow-app.duckdns.org:8443
```

All `/api` requests except login carry a bearer token. The token is stored with
`flutter_secure_storage`, never in `SharedPreferences`.

Known endpoints:

- `GET /api/banks`
- `POST /api/banks`
- `PUT /api/banks/{id}`
- `DELETE /api/banks/{id}`
- `GET /api/users`
- `POST /api/users`
- `PUT /api/users/{id}`
- `DELETE /api/users/{id}`
- `GET /api/cards`
- `POST /api/cards`
- `PUT /api/cards/{id}`
- `DELETE /api/cards/{id}`
- `GET /api/cashback`
- `POST /api/cashback`
- `PUT /api/cashback/{id}` for category selection updates
- `GET /api/active_cashback`
- `POST /api/cashback/import`
- `GET /api/partner-offers`
- `GET /api/partner-offers/{id}`
- `PUT /api/partner-offers/{id}/preference`
- `POST /api/partner-offers/import`
- `GET /api/subscriptions`
- `POST /api/subscriptions`
- `PUT /api/subscriptions/{id}`
- `POST /api/subscriptions/{id}/archive`
- `POST /api/subscriptions/{id}/restore`
- `POST /api/subscriptions/{id}/payments`
- `GET /api/payments?status=active|archived|completed|all&kind=`
- `POST /api/payments`, `GET|PUT|DELETE /api/payments/{id}`
- `POST /api/payments/{id}/archive`, `POST /api/payments/{id}/restore`
- `POST /api/payments/{id}/records` (mark the current due date paid; recurring
  payments advance to the next anchored date), `DELETE /api/payments/{id}/records/{record_id}`
  (undo the latest record only)
- `GET /api/payments/upcoming?until=` (unpaid due dates incl. overdue, for forecasts)
- Payments accept an optional `mcc_code` (four digits or null). Every open payment
  with a code answers with `card_suggestion` (`status` best/no_bonus/no_rules, `as_of`
  = due date or today when overdue, `best` and up to two `alternatives` with card,
  category and percent), resolved server-side with the bank-rules logic. Render it only
  through `screens/widgets/payment_card_suggestion_view.dart`.
- `GET /api/promos?status=active|used|expired|archived|all`, `POST /api/promos`
  (optional `client_id` makes retries idempotent: 200 with the existing item),
  `GET|PUT|DELETE /api/promos/{id}`, `POST /api/promos/{id}/use|unuse|archive|restore`
- `POST /api/promos/parse` (`{text}` → pre-filled fields incl. `expires_at`,
  `expiry_phrase`, `expires_at_confidence`; stores nothing)
- `GET /api/card-balances` (integration status and, per mapped card, `balance`,
  `credit_limit`, `available`, `currency`, `fetched_at`; the server first refreshes a
  ZenMoney snapshot older than 15 min), `POST /api/card-balances/refresh` (editor+,
  throttled), `GET /api/card-balances/mapping` and `PUT|DELETE
  /api/card-balances/mapping/{card_id}` (editor+; `{"account_id": null}` = no account,
  DELETE = automatic again), `GET /api/admin/zenmoney`, `PUT|DELETE
  /api/admin/zenmoney/token` (admin; the token is write-only)
- `GET /api/mcc` (code and title of every reference MCC; loaded once into
  `DataProvider.mccCatalog` for search)
- `GET /api/mcc/offline-snapshot?schema=3&as_of=` (authenticated catalogue, normalized
  revisions, server-computed index, offer bindings and separate content versions;
  supports private ETag/304; downloaded in the background for offline search)
- `GET /api/mcc/offline-manifest?as_of=` (rule/binding/content versions)
- `GET /api/mcc/{code}`
- `GET /api/mcc/{code}/bank-rules?as_of=` (per bank: category, exclusion kind, status and
  `offer_ids` of offers in that period whose bank category earns the code; the Benefit
  screen intersects them with active offers)
- `GET /api/cashback/{id}/mcc-rules` (published bank category behind an offer, matched
  by normalized name, with titled included/excluded codes and program exclusions; 404
  when the bank has no rules for it)
- `GET /api/canonical-categories` (cached as `canonicalCategories`; cashback offers carry
  `canonical_keys`, and the plan groups offers by these unified categories)
- `PUT /api/canonical-categories/{key}` (editor+; replaces only `aliases`, the search
  synonyms edited in More → «Категории и синонимы»; the database copy is authoritative,
  `backend/data/canonical_categories.json` only seeds it)
- `GET /api/canonical-categories/{key}/bank-categories?as_of=`
- `GET /api/admin/mcc-rule-revisions`
- `POST /api/admin/mcc-rule-snapshots`
- `POST /api/admin/mcc-rule-snapshots/preview` (read-only normalized document and full
  diff; preview hashes can accompany draft creation to reject an outdated comparison)
- `POST /api/admin/mcc-rule-revisions/{id}/publish`
- `POST /api/auth/login`
- `GET /api/auth/me`
- `POST /api/auth/logout`

Expected status codes:

- Create: `201`.
- Update: `200`.
- Delete: `204`.

JSON uses snake_case field names such as `payment_system`, `last_four_digits`, `cashback_percent`, `start_date`, `end_date`, and `is_selected`.

## Models And Assumptions

- `BankModel.id`, `BankModel.name`, and `BankModel.description` are nullable in Dart, but most UI code assumes `id` and `name` are present.
- `BankModel.bankKey` is the stable integration identity; `iconKey` and display name
  are independent. Prefer bankKey for import/export; alias matching supports older APIs.
- `CardModel` fields are nullable; list screens should render fallbacks rather than force unwrap card metadata.
- `UserModel.id` and `UserModel.name` are required.
- `CashbackCategoryModel` fields are required.
- Dates are serialized with `DateTime.toIso8601String()` and parsed with `DateTime.parse`.
- `DataProvider.getCardById()` returns a fallback `CardModel` when a referenced card is missing.
- `DataProvider.getCardName()` returns `Unknown card` when matching bank/user data is unavailable.

When changing backend contracts or model nullability, update the model, provider, and dependent UI together.

## UI Conventions

- The app uses a shared `CashFlowTheme` plus Material widgets.
- The authenticated shell uses an `IndexedStack`; nested routes use `Navigator.push` with `MaterialPageRoute`.
- Forms are implemented as stateful screens with `TextEditingController`s.
- Settings lists use `RefreshIndicator` and fetch all data on pull-to-refresh.
- Current product UI is primarily Russian; older settings and technical strings may still be English.
- Layouts use compact `<600`, medium `600–839`, and expanded `>=840` width policies.
- Some older Russian strings/comments may appear corrupted as mojibake in untouched source files.
- Keep UI changes modest and consistent unless explicitly asked for a redesign.

## Known Issues And Sharp Edges

- Treat corrupted Russian strings/comments as an explicit encoding/data-cleanup task, not as incidental formatting. Do not rewrite large files just to fix unrelated mojibake unless asked.
- Some settings/edit screens still force unwrap nullable IDs or names from `BankModel`, `CardModel`, and `UserModel`.
- `maxCashbackCategories` is shown and edited locally in `MonthlyCashbackScreen`, but changes are intentionally not persisted to the backend yet.
- Automatic MCC import returns `501 automatic_source_not_configured`. Import review
  shows an immediate local preview and uses authoritative server normalization/diff
  before draft creation; older APIs without preview retain the local fallback.
- Offline MCC results show snapshot collection time and rule date. A prior day's
  snapshot can explain bank rules but must not supply current offer IDs. The full
  offline experience requires one successful snapshot download from the updated API.
  Binding mutations invalidate stored offer links across restart until refreshed.
  Web data survives reload in IndexedDB, but a cold website launch without network
  requires a separately cached application shell; current `web/cache_reset.js` removes
  service workers and CacheStorage. Search works offline in an already loaded web app.
- Reminder notifications (subscriptions and payments) are intentionally Android-only;
  other platforms store the data without scheduling. Exact alarms are used only when
  `SCHEDULE_EXACT_ALARM` is granted; otherwise reminders are inexact.
- The purchase-search UI is ahead of the backend domain model: operations, normalized merchants, MCC observations, and a universal recommendation endpoint do not exist yet.
- `flutter analyze` and `flutter test` require Flutter/Dart to be available in PATH; the current sandbox shell may not have them configured.
- Git may report dubious ownership in the sandbox for `D:/Projects/CashFlow`; avoid changing git config unless the user approves.

## Flutter Commands

Run Flutter and Dart commands through the repository helper so the agent uses the same SDK path as VS Code. The helper reads `dart.flutterSdkPath` from VS Code settings JSON and adds that SDK's `bin` directories to the current process environment. It intentionally does not guess SDK locations from `PATH`, `FLUTTER_ROOT`, or common install folders; if VS Code is not configured, Flutter commands should fail until the SDK path is configured.

Use these from the `app/` directory:

```powershell
.\scripts\setup_vscode_flutter_env.ps1 -Run "flutter pub get"
.\scripts\setup_vscode_flutter_env.ps1 -Run "flutter analyze"
.\scripts\setup_vscode_flutter_env.ps1 -Run "flutter test"
.\scripts\setup_vscode_flutter_env.ps1 -Run "dart format lib test"
```

To run several commands in the same PowerShell session, dot-source the helper first:

```powershell
. .\scripts\setup_vscode_flutter_env.ps1
flutter pub get
flutter analyze
flutter test
dart format lib test
```

For web runs, use the same helper:

```powershell
.\scripts\setup_vscode_flutter_env.ps1 -Run "flutter run -d chrome"
```

For one-off troubleshooting only, an explicit SDK path may be passed:

```powershell
.\scripts\setup_vscode_flutter_env.ps1 -FlutterSdkPath C:\path\to\flutter -Run "flutter --version"
```

The backend must be reachable at the configured `CASHFLOW_API_URL` for refresh and mutation flows.

Offline browser regression tests use a synthetic local API and a release web build.
From the repository root run `scripts/test-offline-browser.ps1`; see
`tests/browser/README.md` for the 2-second cached-search contract, process restart,
30-second hanging responses, CI evidence and reuse in other projects. This suite
does not prove a PWA can boot without access to its application files or validate
native Android storage and startup timing.

The Android counterpart is `scripts/test-offline-android.ps1` from the repository
root; see `tests/android/README.md`. It uses the dedicated package
`com.example.cash_app.offlineqa`, enabled by the Flutter define
`CASHFLOW_OFFLINE_QA_METRICS=true`. The same define selects package isolation in
Gradle; always verify the actual APK package before installing. Its first cached
rasterized frame reports Android fully-drawn timing through a QA-only channel.
The ordinary package is never cleared by the runner. The saved Argent flow uses
stable semantics identifiers for login and Benefit search and resets only QA data.

Android Back regression coverage is documented in `../tests/android/BACK.md`.
From the repository root, `scripts/test-android-back.ps1 -Passes 2` builds the
isolated QA APK and runs 23 real-IME checks twice. These emulator checks are
manual and are not connected to GitHub Actions. Widget regressions in
`test/keyboard_first_back_test.dart` and `test/mcc_search_test.dart` run with
the normal `flutter test` in Frontend CI and the release quality checks.
For editable routes, `screens/widgets/keyboard_first_back.dart` provides the
shared keyboard-first arrow; internal PopScope handlers must also dismiss a
visible IME before changing navigation state. Keep `maybePop` so route guards
remain effective after the keyboard closes.

## Working Guidelines For Agents

- Prefer `rg` / `rg --files` for searches.
- Keep changes scoped to the requested feature or bug.
- Follow the existing `provider` pattern unless a larger architecture change is explicitly requested.
- Preserve `DataProvider` as the public facade. Put domain implementation in the
  appropriate service/store; continue extracting one domain at a time according to
  `../docs/refactoring-handoff.md`, retaining session, cache and mutation guards.
- Keep model JSON keys aligned with the backend snake_case API.
- Avoid broad formatting-only edits, especially in files with existing encoding issues.
- Preserve user edits in a dirty worktree.
- Add or update tests when changing behavior; `test/widget_test.dart` is a smoke test for the current app shell.
- If backend behavior is unclear, ask before inventing an endpoint or changing payload shape.

## Open Questions

- What source supplies operations and actual MCC observations for merchant recommendations?
- How should merchant aliases and multiple observed MCC codes be normalized?
- Which category states participate in the best-payment calculation?
- How should family-space membership and per-card access relate to application accounts?
- Should subscription notifications be extended beyond Android?
- Should remaining corrupted Russian strings/comments be repaired as a separate cleanup task?
- Should changes to the local maximum in the monthly plan be persisted? The card's
  `max_cashback_categories` field and update endpoint already exist; the plan UI
  does not currently persist this local override. Define its ownership before wiring it.
- Should Web support cold startup offline, and how should PWA updates recover from
  an outdated shell? IndexedDB persistence alone does not cache the application shell.
- Release targets are Web and Android APK; decide whether iOS and desktop become supported acceptance targets rather than generated project scaffolding only.
