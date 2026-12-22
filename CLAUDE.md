# monitor-data-gov-gr

Internal Flask + SQLAlchemy + vanilla-JS CRM/monitoring dashboard for
`monitor.data.gov.gr` (the Greek government open-data portal). Tracks
organization communications/cases, portal member & file-contact data,
dataset/catalog quality checks (HVD/DCAT-AP/GeoDCAT-AP), traffic analytics,
and a Mail Parser pipeline that auto-ingests inbound emails into Cases and
Communications.

This file is committed to the repo (unlike Claude Code's local
per-machine conversation history/auto-memory) specifically so it travels
across machines/clones. Keep it updated as durable project facts change;
don't let it go stale.

## Where we stopped (handoff, 2026-11-20) -- delete a bullet when it is done, the whole section when empty

Everything is pushed and deployed (checks, quota guard, org-scope toggle, services in org analytics, manual update). **Running on the VM after the 2026-11-20 deploy:**
the DCAT-AP full re-run (`_DCAT_CHECK_VERSION` 5, hours, resumable), the HVD re-check (6) and the data-service re-checks -- the Quality tabs show "last run".

- **SendGrid (the account is shared with the data.gov.gr portal's own mail; cap 1,000/month; the audience is ~2,400 portal members, 2-3 mailings in a peak month).**
  Asked Mr. Μελετίου for ~10,000/month, a separate sending key/subuser for the CRM and a READ-ONLY usage key (`user.credits.read`, `stats.read`, `stats.global.read`).
  His reply (2026-11-20): "some problem with the number" + DNS records for `monitor.data.gov.gr`. **DNS done** on the BIND servers (`n0.opengov.gr`/`n1.opengov.gr`, zone `data.gov.gr`,
  serial 2026112004; `em9482.monitor`, `s1/s2._domainkey.monitor` CNAMEs -> `u40809394.wl145.sendgrid.net`, `_dmarc.monitor` TXT) and verified with `dig @n0/@n1`.
  **Waiting for him to press Verify in SendGrid.** Then: set `SENDGRID_FROM_EMAIL` on the VM to an address at that domain (NOT before it is verified), test-send to yourself,
  check `dkim=pass`, and look at where replies to a no-reply address go. The 1,000/month cap itself is NOT solved by the DNS records -- still ask: raise it? a separate subuser/limit?
  Until then set `EMAIL_MONTHLY_LIMIT=1000` and `EMAIL_MONTHLY_RESERVE=500` in the VM `.env` (the guard is deployed but OFF without them). The current key is mail-send only (403 on
  `/v3/user/credits` and `/v3/stats`), so reading real usage needs the new key; then add `SENDGRID_USAGE_API_KEY` and read usage instead of a manual reserve.
- **HVD EU-tool calibration DONE (2026-12-09)** against the tool's own data (`data.europa.eu/hvdetl-output/dashboard/data/{compliance,datasets}_country_gr.json`, catalogue `data-gov-gr`, 1,233 datasets / 855 APIs): our `hvd_eu_tool.evaluate` matches exactly on
  distributions without accessURL (328), without licence (198), bulk/API without an open licence (45/36), and on the 8 datasets without an HVD-tagged distribution; the 7 "no English title/description" are data services (we count 14 because we also see
  the untagged-service exports); the 19 "no HVD category" are datasets with an EMPTY `hvd_category` in CKAN (outside our HVD scope -- owners to tag or the contractor to export); 39 datasets the EU counts (Region of Crete geoportal, `apdkritis`) are NOT in our CKAN at all
  (explains most of 150 vs 178 "bulk without downloadURL"). The run result now stores `failed: [{name, error}]` and the three Quality tabs list the skipped datasets under the count.
- **HVD tab UI (2026-12-09):** default is the EU-style matrix (one row per dataset, one column per EU-tool check, grouped Dataset/Distribution/API, header click = filter, `_renderHvdMatrix`, `localStorage hvd_ui`); the spec-based result is now a 5-column "Spec (3.0.1)" group of the SAME matrix (`HVD_SPEC_COLS`) -- now rendered compactly: one status pill per group (Spec/Dataset/Distribution/API) per row, click a row for the failing checks, per-check filters in the collapsible checks panel; the old cards/issue-table code (`_hvdUi === 'spec'`) is unused and can be deleted. Manual not yet updated for it.
- **DCAT-AP and GeoDCAT-AP tabs (2026-12-09)** use the same compact style as HVD: pills per row, click a row for its findings (lazy-loaded), a checks panel with per-property filters. Result rows carry `props` (the violation property IRIs, from `_slim_row`; only rows written by a run after this change have it -- the panel says so until then); `qMsg()` in app.js translates the stored English messages for the Greek view (`QUALITY_MSG_EL` / `QUALITY_LABEL_EL`, guarded by `tests/test_quality_message_translation.py`). The old All/By-organization switch and card grids are gone from these two tabs; `_dcatRowHtml`/`_geodcatRowHtml` and friends are now unused and can be deleted. Manual not yet updated.
- **For org users (2026-12-09):** `POST /api/quality/<hvd|dcat|geodcat>-check/recheck {name}` = the "Check again" button in every expanded row (one dataset validated in a spawn process, per-dataset cache + stored result patched, `_patch_check_blob`; scoped users only for their own orgs, listed via `_list_packages` with the check's `scope_fq`). Findings caused by the portal's export (granular category, endpointDescription, legal-citation IRI; DCAT props format/byteSize/mediaType/applicableLegislation/identifier/language/checksum) are tagged "portal" in grey (`HVD_PORTAL_EU`, `PORTAL_PROP_LOCAL` in app.js -- keep in step with the contractor list) and a "You can fix" box counts the rest. `_load_check_result_for_user` strips `failed`, `violation_properties`, `datasets_with_violations` for scoped users. NOT yet verified in a browser as an org-scoped user; the RDF export may be cached by the portal, so a fix might not show instantly. Each non-portal finding carries a one-line "how to fix" (`how.<id>` / `how.prop_<property>` in app.js, en+el, guarded by a test; wording is generic -- it names the metadata, not portal buttons -- and has not been reviewed against the live portal's form labels).
- **"Check my datasets" for org users (2026-12-09):** `/api/quality/<hvd|dcat|geodcat>-check/mine` (GET latest job / POST `{force}`), model `ScopedCheckJob`, `_run_scoped_check_job` (sequential `_recheck_one`, heartbeat, blob patched every 20). Limits: default = changed/unchecked only, max 300; force = 100 least-recently-checked, once an hour per org; one job per org, max 2 system-wide, none while the full run of that check runs. UI: split button in each Quality tab header (`{kind}MineWrap`, `startMineRun`, polling every 3 s). NOT verified in a browser as an org-scoped user.
- **After the DCAT-AP re-run finishes:** expect the pass rate to drop (law cited as text, `dct:identifier` as IRI, language/mediaType as text); compare the MQA tab's per-property table with the
  EU's (should be close now); read the top GeoDCAT-AP rows of `tools/violation_report.sql` (run on the VM) -- that list is what the contractor must fix.
- **Contractor list (Απόστολος, portal export):** `dct:format` as an EU file-type IRI, `dcat:byteSize` as `xsd:decimal`, `dcat:mediaType` as an IANA IRI, `applicableLegislation` as an ELI IRI,
  `spdx:Checksum` with `spdx:algorithm`, data services exported as `dcat:DataService` with `dcat:endpointURL`, the 469 HVD datasets with no linked data service. After a portal fix bump the
  matching `*_CHECK_VERSION` (the checks reuse a result until `metadata_modified` changes). Matomo owner: raise `datatable_archiving_maximum_rows_*` and re-archive.
- **Data-availability decisions per organization (2026-12-10):** `_attach_decisions` (called by `_do_refresh_orgs`) puts `decisions` (portal packages of type `decision`, exact link through the package's organization) and `diavgeia` (Diavgeia open-data API, `search.json` by subject "Διάθεσης Δεδομένων", types Α.2 / 2.4.7.1, a text filter on the subject; the API caps the issue-date range at ~6 months per query so `_diavgeia_data_decisions` walks 180-day windows from 2021; refreshed at most daily) on each org; shown as a "Data decision" column in Organizations and a section in the org detail. Diavgeia organizations are matched to CKAN ones by normalized title only (`_group_diavgeia_by_org`); the ones that do not match are in `_diavgeia_cache["unmatched"]` (in memory, not shown anywhere yet -- an admin list to map them by hand is the obvious next step). **Hybrid (2026-12-10), changed the same day to a button:** the card no longer searches on open; its "Refresh" button POSTs `/api/organizations/<slug>/diavgeia-refresh` (`_refresh_org_diavgeia`): that one org is queried on Diavgeia (`org=<id>`, 4 windows in parallel, ~5 s), stored on the org (`diavgeia`, `diavgeia_checked`; a manual refresh at most every 5 min per org); the org's Diavgeia id (`diavgeia_id`) is stored by the background refresh from Diavgeia's organization register (`organizations.json`, 5.4k bodies, ~20 s, daily) so web workers never load the register; a per-org result newer than the bulk walk survives the 30-min org refresh. The card shows 5 rows per source and "show N more". Display only, decisions are NOT quality-checked. NOT yet seen against the live Diavgeia/portal; check the match rate after the first refresh on the VM. `tests/test_org_decisions.py`.
- **Decisions tab (2026-12-10, tab key `decisions`, also for org-scoped users, own orgs only):** `decisions_overview.py` (pure: header-stem column recognition -- the portal CSVs use transliterated Greek headers that vary per organization --, `parse_listing`, title matching) + `_build_decisions_overview` in app.py (all `type:decision` packages, each CSV resource through `datastore_search`, each organization's published dataset titles; ~70 s, 6 threads, read-only; cached in Redis as `_decisions_cache`, rebuilt every 6 h by the worker and by the superadmin Refresh). A listed dataset is **published** when its normalized title equals one of the organization's datasets (each dataset matched once), **probable** when the title is >= 0.88 similar (shown, NOT counted), else **missing**. First real run: 163 decisions, 122 with CSVs, ~6,700 datasets listed, ~1,700 found published. Only CSVs with a title column plus licence/format/frequency/HVD/description count as listings; an action plan or a staff table is ignored; a table with a reason column and no licence/format is "withheld". A listing table is only read through the datastore (a CSV not loaded into it is skipped). **Only OPEN datasets are compared (user, 2026-12-10):** a decision lists open and non-open datasets; `classify_openness` reads the licence/availability wording (`license` + `availability` roles, e.g. 'Kathestos Diatheses', 'ANOIKTE DIAThESE') -> open / non_open ('ΜΗ ΑΝΟΙΚΤΗ ΔΙΑΘΕΣΗ', 'κατόπιν αιτήσεως' (beats a CC mention), 'ειδικοί όροι', 'δεν διατίθεται', 'ΟΧΙ', Diavgeia) / unknown (no wording, ~800 rows). `listed` = open ones only; `non_open` and `unknown` are counted apart and are in no percentage. On the first 163 decisions ~25% of rows were non-open, which the earlier 'not found' wrongly included. The openness is heuristic free text: spot-check a decision before quoting a number. Excel per organization: `GET /api/decisions/export?org=<slug>[&status=missing,probable]` (one workbook: Summary, Datasets, Withheld) or without `org` a ZIP with one per organization in scope (`decisions_overview.build_workbook`). A title listed twice in a table is ONE dataset (copies share the first one's verdict, `duplicate`). **URL matching was checked and is useless (2026-12-10):** of 144 tables only 15 have URLs and none points at a portal dataset (the organization's own site, Diavgeia, PDFs); matching a title against ALL portal datasets (other organizations) gave 242 hits that are generic titles of unrelated bodies ("Κατανάλωση νερού"), i.e. false positives -- do not add either. Not done: Excel export, a coverage trend over time. This is the deferred "published vs should-be-published" benchmark's raw material. `tests/test_decisions_tab.py`.
- **HVD category vocabulary on the portal (read 2026-12-16; the team maintains it BY HAND in the vocabulary admin):** `vocabularyadmin_vocabulary_show?id=High-value dataset categories` (public read) = 71 tags: the 6 top + 65 second-level EU concepts, each with its EU IRI in `value_uri` and a numbered Greek label (`1.` ... `6.2`); all IRIs/parents match the EU scheme. **The EU scheme has a THIRD level: 25 concepts under 6.1 Inland waterways (6.1.x), 96 in all** (the scheme document `data.europa.eu/bna/asd487ae75` lists them via `skos:inScheme`); the portal vocabulary does not have them yet. `tools/hvd_third_level_inland_waterways.csv` + `tools/hvd_vocab_add_tags.py` (preview by default; `--apply` is for the portal's OWN admin with a sysadmin token in `CKAN_TOKEN`, never run by Claude; it posts the vocabulary-admin web form `/ckan-admin/vocabulary-management/tag/new`, there is no API action for tag metadata) add them; `--staging --copy-production` makes https://staging.data.gov.gr (read 2026-12-16: only the 6 tops + the weather-station leaf, unnumbered, no order) an exact copy of production's live vocabulary + the 25 (creates 89, updates 7, never deletes). `tests/test_hvd_vocab_add_tags.py`. Until a dataset carries a 6.1.x tag, a dataset tagged only 6.1 fails the 3.0.1 'most precise category' rule (it has narrower concepts) -- the check already handles this. The tag numbers 6.1.1-6.1.25 are OURS (alphabetical by English label), the EU does not number the third level. The tags `6.1`/`6.2` have no `order_index` yet; the tag ORDER is 6 MOBILITY 69, 6.1 = 70, 6.1.1-6.1.25 = 71-95 (the CSV), **6.2 = 96** (the third level sits between 6.1 and 6.2); `ORDER_FIXES` in the script sets 6.1/6.2 itself, also in the staging copy. **All 77 EMY station datasets + the `emy-station-183-datastore-api` service carry BOTH parent 3 and leaf 3.3 ON PURPOSE (user, 2026-12-16; checked 2026-12-16: 77 of 77 in the index, spot-checked in `package_show`)** -- the EU tool accepts it (the 12 fixed on 15 Dec show on the EU HVD portal), the official 3.0.1 `cv` shape still flags the parent: a known, accepted deviation, do not ask again to remove it. Both portals' vocabularies now have all 96 tags, identical (production completed 2026-12-16; `ORDER_FIXES` 6.1=70, 6.2=96).
- **Private datasets per organization (2026-12-21):** `package_count` stays PUBLIC only (organization_list, no token). `_fetch_private_counts` (one `package_search`, rows=0, `include_private`, `fq capacity:private AND type:dataset`, facet on organization, portal token) fills `private_count` on each org in `_do_refresh_orgs` (a failed/tokenless call keeps the old numbers, null = unknown, shown as a dash); shown as a "Private" column in Organizations and under the count in the org detail. Display only, private datasets are NOT in lists, quality checks or analytics. Seen live 2026-12-21: 4,611 private datasets in all, 4,424 of them ELSTAT's (the token can read them; the refresh needs a few minutes before the numbers show). The count is a link: `GET /api/organizations/<slug>/private-datasets` (`q`, `start`, `rows` <= 100; own organizations only for scoped users, slug validated because it is quoted into the fq, 503 without a token) feeds the `orgPrivateModal` list (title, resources, changed, link to the portal dataset page, which needs a portal sign-in). `tests/test_org_private_counts.py`.
- **Manual (`static/manual.html`):** department name fixed 2026-12-15 to the footer wording "Τμήμα Προτύπων και Τεχνολογικών Εφαρμογών Δεδομένων" (header and the audience sentence). **Brought up to date 2026-12-21 (whole manual):** Organizations (Private column + click-through list, decision column, org detail), sign-in access policy + the "role not allowed" message, Αναλύσεις/Γεωχωρικές/Χρονικές, Quality (HVD matrix, compact DCAT/GeoDCAT, "portal" findings, Check again / check my datasets for org users), new sections 14 Decisions tab and 15 Admin panel (sign-in access, Mass Email incl. quota/Reply-To/delivery tracking/org_block, Contacts to Review + contacts sync, Mail Parser, org classifications). The "Manual not yet updated" notes above are therefore stale. Second pass the same day: top bar (API/Admin/user menu/theme; Reset Stats removed), Live Visitors on Overview, Communications (split workspace, Filters dropdown, row kebab menu, Auto-captured emails + Pending Approval, superadmin case tools), Contacts (Μέλη Πύλης / Επαφές Αρχείου scopes), Traffic (custom date range, Matomo lower bounds, org-admin scope), Datasets (harvested + geo filters, per-dataset analytics window). Health and the appendices were checked and left as they were. Nothing in the manual was checked in a browser; the Greek labels come from the TRANSLATIONS/i18n tables. Keep it in step when a tab changes.
- **Traffic bots (found 2026-12-22, Traffic tab shows every figure twice, total + real side by side, `_HUMANS_SEGMENT`, `?humans=1`; first a switch, replaced 2026-12-22 at the user's request):** Matomo counts almost no human visits. From the VM (`tools/matomo_bot_check.py`, `matomo_segment_test.py`, `matomo_daily.py`, `matomo_spike_profile.py`, `matomo_signature_check.py`, all read-only): Headless Chrome + Python urllib are ~2/3 of a week's visits, and ONE scraper (GNU/Linux + Chrome 159 + 1920x1080, 100% 'new', 96% faked search-engine referrers, US-heavy) is ~90% of everything: 47k of 52.9k visits on 5 Nov, 474k of 481k on the 12 Dec flood (the 30-day total of 2.97M is that flood: 20 Nov - 13 Dec, up to 481k a day; ~10k a day after 5 Dec). Without them there are ~800-2,100 visits a day. The `userAgent` segment is NOT supported by this Matomo (5.4.0); `browserName`, `operatingSystemCode`, `resolution` are. The Traffic tab (cards with %, a 2nd chart line on its own axis, a Real column in the top lists, org-scoped lists too) loads the totals first, then the real figures with up to two retries (Matomo archives the segment on first use; `_matomo_get` waits 50 s for it); not on Overview's today/live or the per-dataset windows. Real list rows outside Matomo's top rows of the filtered report show a dash. 'One action + 0 seconds' is NOT used (it also drops real one-page readers). If the scraper changes its fingerprint, re-run `tools/matomo_signature_check.py`. Matomo's owner could exclude it at tracking time (site setting excluded user agents / IPs) -- not done, his decision.
- **Watch:** the worker's own RSS (~45 MB/day creep seen 2026-11-09, not a problem yet); `--max-requests` for gunicorn only if web workers exceed ~250 MB.
- **Decisions already taken (do not re-litigate):** CKAN "decision" packages are NOT checked; follow the official specs (DCAT-AP / HVD / GeoDCAT-AP) over a tool's reading of them; the pool reaper's old
  "stragglers" were a waitpid race, now fixed (a future `outlived` log line is real).
- **Not done / ideas:** HVD "most precise category" is only a spec recommendation (no check); INSPIRE has no HVD requirement; org-admin scoping of Contacts/Communications is blocked by the fuzzy
  HRMS-title matching; trend/peer charts in Org Analytics are still datasets only.

## Architecture

- `app.py` — the whole backend: one large Flask app, every route and most
  business logic. No blueprints; grep for route paths/function names.
- `models.py` — SQLAlchemy models.
- `static/app.js` — the main dashboard's frontend. Large vanilla-JS file,
  no build step, no framework.
- `templates/index.html` — the main dashboard template.
- `templates/admin_users.html` — a **separate, standalone** admin panel
  page (its own inline `<script>`, not app.js) for superadmin-only tools:
  user management, Mail Parser config/Parsed-Emails log, mass email.
- Shared JS modules, loaded via plain `<script>` tags on both `index.html`
  and `admin_users.html` (no bundler) to avoid two independently-drifting
  copies of the same logic:
  - `static/i18n_shared.js` — shared i18n helper.
  - `static/org_search.js` — org-name typeahead + best-effort org guessing
    from free text (`_guessOrgFromText`).
  - `static/contact_extract.js` — signature/name/phone/position extraction
    from email bodies (`_extractName`, `_extractPhone`, `_extractPosition`,
    `_guessNameFromEmail`, `_findSenderMessage`).
- `api_docs_data.py` — powers an in-app API reference page. **Update this
  when a route's path/params/behavior changes** (existence-drift alone is
  fine to skip; behavior changes are not).
- `deploy/README.md` — VM/deployment architecture; check here before
  guessing at prod infrastructure.

## Local development

- `venv/` (gitignored) holds the Python environment; `pip install -r
  requirements.txt` after cloning fresh.
- No `DATABASE_URL` env var set → falls back to a local SQLite file at
  `instance/dashboard.db` (also gitignored). Production uses Postgres via
  `DATABASE_URL`.
- **`app.py` binds its real SQLAlchemy engine at import time** — a startup
  migration block (`if _is_main_process(): with app.app_context(): ...
  ALTER TABLE ...`) runs immediately on `import app`. Setting
  `app.config["SQLALCHEMY_DATABASE_URI"]` *after* import has no effect.
  This matters for any ad-hoc verification script, not just tests (see
  Testing below).

## Testing

- `tests/` — pytest suite, currently covering the mail-ingestion matching
  engine and the Contacts-to-Review backend. **Grow this alongside new
  work**: when a backend fix/feature is worth hand-verifying, write it as
  a real test here instead of a throwaway script.
- `tests/conftest.py` sets `DATABASE_URL` to an isolated temp file
  **before** `import app` (the only way to actually isolate it, per the
  import-time engine binding above). The schema is built **once per run**
  (session fixture) and every table is emptied (`DELETE`) before each test --
  dropping/recreating ~32 tables per test used to cost ~1.4s each and was almost
  the whole suite's runtime (the suite went from ~3.5 min to ~10s). Row ids still
  restart at 1 per test (SQLite reuses rowids in an emptied table); the sqlite
  PRAGMAs in conftest (`synchronous=OFF`, `journal_mode=MEMORY`) apply to the
  test process only.
- **Never point a verification script at the real `instance/dashboard.db`.**
  Always use an isolated DB (either the test suite's own fixture, or a
  fresh temp file with `DATABASE_URL` set before importing `app`).
- SQLite does **not** enforce foreign-key constraints by default, and this
  app never turns that on (`PRAGMA foreign_keys=ON`) — a test can falsely
  pass even with a dangling FK left behind. When testing FK-related
  behavior specifically, register `@event.listens_for(Engine, "connect")`
  to enable the pragma on the test connection, or the test isn't checking
  what it claims to.
- Run everything: `venv/Scripts/python.exe -m pytest tests/ -v` (or just
  `pytest` from the repo root once the venv is active).
- VS Code: `.vscode/settings.json` enables pytest test discovery via the
  Testing panel — no hardcoded interpreter path, so it works on any
  machine with its own `venv/`.

## Deployment / CI

- `.github/workflows/deploy.yml`, triggered on push to `main`.
- Runs on a **self-hosted** GitHub Actions runner — the production Azure
  VM itself pulls, installs deps, and restarts its own services. This is
  free on GitHub's side regardless of repo visibility (unlike a
  GitHub-hosted runner, which would bill against this private repo's
  Actions minutes).
- A `test` job runs `pytest tests/` first; `deploy` has `needs: test`, so
  a failing test blocks the deploy from ever reaching prod.
- The `test` job runs in its own scratch `git worktree` of the pushed commit
  (not the live dir after a `git pull`, which would let the still-running
  old code serve new templates for the whole test run), git/pip go through
  one `flock`, deploys are serialized by a `concurrency` group, and a
  `/health` smoke test follows the restart (pattern from loader.data.gov.gr).
  `pytest -n 2` was deliberately NOT adopted: xdist workers failed to start on
  the dev machine (non-ASCII OneDrive path) so it was never verified;
  `conftest.py` is already per-worker-DB safe if you try it on the VM.
- No staging environment — pushing to `main` deploys straight to
  production. A request landing during a deploy's brief gunicorn restart
  can surface as a transient frontend error (stray spinner, a JSON.parse
  failure) — not necessarily a real bug; check `gh run list` for timing
  correlation before chasing it as one.

## Login with the data.gov.gr Keycloak (shipped 2026-10-21)

`keycloak_auth.py` (OIDC authorization-code + PKCE, ported from
loader.data.gov.gr's `oidc_login.py`/`ckan_access.py`); routes
`/login/keycloak` + `/auth/callback` in app.py; a "Sign in with data.gov.gr"
button on `login.html`. **Off until `KEYCLOAK_ISSUER`, `KEYCLOAK_CLIENT_ID`,
`KEYCLOAK_CLIENT_SECRET` and `CKAN_SYSADMIN_API_TOKEN` are all set** (see
`config.py`); email/password and passkeys are untouched alongside it.
- Keycloak only says who the person is. Access is decided by CKAN: only a
  CKAN **sysadmin** or an **org admin** (`organization_list_for_user`
  with `permission=admin`) gets in; fails closed if CKAN is unreachable.
  The CKAN user is `user_<Keycloak sub>`, never matched by name.
- **Who may sign in is a superadmin setting (2026-12-15): admin panel > "Sign-in access"** (`/api/admin/signin-policy`, `AppSetting` key `signin_policy`, `_signin_policy()`). It is a list of PORTAL ROLES (CKAN capacities: `central_admin`, `admin`, `editor`, `dgo`, `member`, plus any other capacity the portal-members cache shows), default `admin` + `dgo`; sysadmins always may. NOT CRM Contacts types (an earlier version used them; "Data Steward" etc. are not portal roles and Contacts email/HRMS matching is fuzzy). `admin` is asked of CKAN live (`organization_list_for_user`, permission admin); the other roles come from the portal-members cache (`_signin_role_orgs`, the organization_show data that reports each member's role -- so a change of someone's portal role applies after the cache refreshes, up to 2 h, and at their next sign-in); an empty cache fails closed ("still loading") and starts a fetch. The person sees only the organizations where they hold an allowed role (a pending membership does not count). Refusal reasons are specific. `keycloak_auth.check_ckan_access(sub, policy)`, `tests/test_keycloak_login.py`. NOT yet tried with a real DGO: check that the cache's `username` equals `user_<Keycloak sub>` for them. Each role in the panel has a "View members (N)" link: a modal like the Mass Email Recipients one (search, first 500 shown, Email/Name/Organization/Account) from `/api/admin/signin-policy/members?role=` (same cache, no portal request).
- New CRM user: sysadmin -> `is_admin`+`is_superadmin`; org admin -> an
  org-scoped user (see "Org-scoped users" below). Existing user with the same email is **linked** (`User.ckan_sub`)
  and keeps their roles untouched -- but only if Keycloak says
  `email_verified`. Roles are not re-derived from CKAN on later logins.
- The one-time state/nonce/verifier live in the Flask session (`kc_tx`);
  logout also ends the Keycloak session when the login came from it.
- Keycloak client `monitor-data-gov-gr` (realm `data`, confidential, standard
  flow only, redirect URI `<PUBLIC_BASE_URL>/auth/callback`) is registered and
  the login was verified working end to end in production on 2026-10-21.
  Automated tests use a faked Keycloak/CKAN (`tests/test_keycloak_login.py`).

## Matomo limits that shape the Traffic tab (found 2026-11-02 with `tools/matomo_diag.py`)

- **A flat `Actions.getPageUrls` over a date range returns HTTP 500** (`Allowed memory size of 536870912 bytes exhausted` --
  Matomo's PHP limit; the Matomo UI loads the same range only because it shows folders, not the flat table). One DAY's flat report
  works (~1 s), so `_matomo_dataset_page_visits` sums per-day reports (`_dataset_page_visits_for_day`, past days cached a week,
  range capped at 120 days -> 400). Fixes the admin and org-admin "Top dataset pages" cards. Do not go back to one range query.
- **Matomo only keeps the top rows of each report and folds the rest into an "Others" row** (top ~500 pages/files, ~1000 event
  names, 100 per folder subtable). So page views of a quiet dataset, and most per-file downloads, simply are not in Matomo: on
  2026-11-02, 5,348 of 7,335 download hits were in "Others". Org-admin page-visit and download numbers are therefore lower
  bounds (the Traffic card says so). API calls ARE attributable (the event name is the API URL): 3,428 for `emy-2026`.
  Real fix: raise Matomo's `memory_limit` and `datatable_archiving_maximum_rows_*` in `config.ini.php` and re-archive (needs the
  Matomo owner). Alternative in the app: CKAN `tracking_summary` (per-dataset views/downloads, exact) -- already read by
  `/api/datasets/<name>`; not yet used for lists (needs one `package_show` per dataset, or a live check that `package_search` returns it).
- Download links on the portal use the dataset **uuid** (`/dataset/<uuid>/resource/<id>/download/...`), not its name.

## Quality checks are resumable; VM memory incident (2026-11-02)

`_do_run_check` (HVD / DCAT-AP / GeoDCAT-AP) now flushes each batch of freshly validated datasets to the per-dataset cache
every `_CHECK_CHECKPOINT_EVERY` (200) results via `_persist_checked_rows`, instead of once after the whole run. The next run
already skips any dataset whose cached result has the current check version and unchanged `metadata_modified`, so a run
killed part-way (deploy, reboot, the unit's `MemoryMax`) resumes instead of restarting from zero -- *provided someone starts
it again* (the nightly loop treats a check as due 24 h after it LAST FINISHED -- `_check_last_finished_epoch`, the stored result's timestamp --
not 24 h after process start, so deploys no longer push the nightly checks back; a killed run writes no result and is simply overdue at the
next loop pass. Clicking Run resumes it at once).
`tests/test_quality_checkpoint.py` kills a run mid-way and asserts what survived; it fails if checkpointing is disabled.
The VM froze ~2.5 h on 2026-11-01 from a steady ~1.5 GB/day memory growth (16 GB, no swap); `MemoryMax` was added to both units
and the evidence is in `deploy/README.md`. **The leak was identified on 2026-11-04 (see "Found 2026-11-04" below)**; `~/memlog.txt` on the VM (10-min samples) is how
was started to find it; the nightly checks only begin ~24 h after the worker boots.
  Leads found since (2026-11-02): PostgreSQL's rise is page cache (cgroup `file`), not a leak; nothing grows while idle; two web workers sit at
  370-615 MB after heavy tasks (never recycled, no `--max-requests`); and **Redis held 194 MB in 66 keys** because `_SharedQueryCache`
  (the Matomo response cache) was one never-expiring hash plus an unbounded in-process dict -- fixed (one `SET ... EX` key per entry,
  bounded local fallback, big raw reports uncached; `tests/test_matomo_cache.py`). That is NOT yet shown to explain the 1.5 GB/day
  growth seen on the VM: keep reading `~/memlog.txt`, and check `redis-cli --bigkeys` / `memory.stat` (anon vs file) again after a day.
  **Leading explanation (found 2026-11-02 from real row sizes): the DCAT-AP whole-run result was a 141 MB JSON.** Since the shape fix every
  dataset carries its violation `details` (6.3 KB avg x 23,568 rows); the stored result was parsed in full by a web worker on every view of the
  tab and shipped whole to the browser, and rebuilt in the background worker every night -- the memory that ratcheted workers on the VM
  (growth began right after the 22/10 fix). Now `_slim_row`: stored dcat/geodcat rows have no `details` (`has_details` instead), the per-dataset
  cache rows keep them, the UI fetches a row's list on expand (`/api/quality/<type>-check/details`), per-property totals for the EU comparison are
  precomputed (`violation_properties`), and the Excel export reads details from the cache rows. Existing blobs: `tools/slim_check_blobs.py`.
  `MALLOC_ARENA_MAX=2` is set on both units as a second brake. Verify after a day: web workers stay near 150-250 MB, `~/memlog.txt` flat.
  **Found 2026-11-04 from the VM -- the nightly checks could never finish (root cause: `background_worker.py`).** `~/memlog.txt` was flat at ~2,225 MB
  until a +865 MB step at 08:21 UTC; the worker's cgroup (`anon` 1.95 GB) held, beside its own process, **15 idle `multiprocessing.spawn` children** (0 CPU s,
  state S, ~110 MB each; 5 were 20 h old). `f338587` (checks due 24 h after they LAST FINISHED) made the worker start its overdue checks ~9 min after every boot,
  and each spawned validation worker hung: `spawn` re-executes the parent's main script as `__mp_main__` in every child, and `background_worker.py` ended in a
  bare `while True: signal.pause()`, so every child slept there forever and never took a task -- the run never finished, its pool was never torn down, and
  3 checks x 5 workers x 110 MB piled up (the ~1.5 GB/day). Web-triggered runs (gunicorn is the main script) were unaffected, which is why a hand-started run
  always worked. Fixed: the loop is under `if __name__ == "__main__":` (`tests/test_background_worker_entrypoint.py` pins it and reproduces the mechanism
  with a real spawn pool; the unguarded script times out, the guarded one returns). **Any new module-level side effect in the entry scripts must be guarded
  the same way.** Also added as a safety net: `_reap_pool_processes` terminates (then kills) any of a finished run's workers still alive `_POOL_REAP_GRACE` s
  after it (`tests/test_quality_pool_reaping.py`), logging `outlived their run` when it had to. Verify after the deploy: ~9 min after boot the worker's
  `cgroup.procs` shows 15 children WITH growing `cputimes`, and 1 process once the runs end; a deploy clears the stuck ones at once.
  **Verified on the VM 2026-11-09 (5 days after the deploy):** AnonPages flat at ~2,325-2,365 MB (2,322 -> 2,332 over 46 h; +30-80 MB blips during the ~11:07-11:21 UTC
  daily check window that fall back within the hour) versus +1.5 GB/day before; `cgroup.procs` = the worker + the resource tracker only; all three checks complete daily
  (the Quality tabs show "last run" ~1 h old); system memory 21%. **The `outlived` warning fires on every run (1-3 of a pool's 5 workers still alive 60 s after it)**,
  so the reaper is doing real work. **Why (2026-11-09): late-booting workers, not a leak.** `tools/pool_probe.py` on the VM (Python 3.12.3) shows the pool shuts down
  cleanly (0 workers alive 5 s after a normal run, 40 s after a cancelled one); but a spawn worker first re-imports the whole app, and with 3 checks starting at once
  (15 processes importing) some are still booting when a small run (a few dozen changed datasets) has already finished -- reproduced locally with workers that boot in
  3 s vs 70 s: run over after 4 s, 2 workers alive at +60 s, gone by +90 s. They would exit by themselves after booting; the reaper just cuts it short. Mitigation:
  `_pool_workers` starts one worker per `_CHECK_DATASETS_PER_WORKER` (15) datasets, max the configured concurrency, so a 40-dataset run spawns 3, not 5. Not verified on the VM:
  **Refuted 2026-11-11:** a spawned worker's `import app` takes 0.65 s on the VM (8 cores), so slow boot cannot explain stragglers alive 60 s after a run, and the smaller pools
  did not stop them (11 Nov: still 3 + 2). **Cause still unknown.** `_reap_pool_processes` now logs each straggler's `/proc` state + CPU and sends it SIGUSR1 first -- every spawned worker
  registers `faulthandler` for it (top of app.py) -- so the next `journalctl -u monitor-data-gov-gr-worker | grep -A25 straggler` shows the Python stack it was stuck in. The worker's own
  RSS went 704 MB (30 min after boot) -> 936 MB (5 days): ~45 MB/day, to be watched, not yet a problem.
  **RESOLVED 2026-11-20 -- the "stragglers" were a FALSE ALARM (a race in the reaper), not stuck workers.** The improved diagnostic's VM log (8 nightly runs) showed, for every
  "straggler": `alive=True exitcode=None`, `/proc/<pid>` already gone, `could not signal it (No such process)`, `exitcode after terminate = 0` -- and in one line `alive=True
  exitcode=0` and `alive=False exitcode=0`. Exit code 0 = the worker had exited CLEANLY on its own. `Process.join()`/`is_alive()` poll `waitpid`, and the pool's manager thread is
  blocked in `waitpid` on the same child: when it exits the threads race, one collects the status, the other gets ECHILD and multiprocessing reads that as "still running". So
  every `outlived their run` warning since the reaper was added was spurious (the 2026-11-04 leak itself was real and is fixed by the `__main__` guard). `_worker_exited(p, timeout)`
  now waits on the process's SENTINEL (no waitpid race); only a worker whose sentinel does not fire within `_POOL_REAP_GRACE` is a straggler, so a future `outlived` line means a REAL
  one (with its state/stack logged). `tests/test_quality_pool_reaping.py` reproduces the symptom (a process that exited but `is_alive()` says True) and checks real spawned processes.
  The `tools/pool_probe.py` result (0 workers alive 5 s after a normal run) and `ps` showing no spawn children after a run were consistent with this all along.

## The DCAT-AP check validated nothing until 2026-10-22 (found via the MQA comparison)

The vendored SEMIC `dcat-ap.shapes.ttl` / `dcat-ap-mdr-vocabularies.shapes.ttl` name each node shape after its
class (`dcat:Dataset`, ...) and get their target from the DCAT ontology's `a rdfs:Class` (SHACL implicit class
target) -- the ontology isn't vendored, so **no shape had a target**: every dataset "conformed", even one with no
title, while data.europa.eu (same rules) flagged 158,700 violations on 21,966 datasets. Found because the MQA
tab's comparison showed ours = 0. Fix: `_DCAT_SHAPES_GRAPH` now states `sh:targetClass` for
Catalog/CatalogRecord/Dataset/Distribution, and `_DCAT_CHECK_VERSION` was bumped to 3 so every cached
"conforms" result is recomputed (a full re-run, ~22.9k RDF fetches). The HVD and GeoDCAT-AP shapes already had
explicit targets and were fine. `tests/test_dcat_shapes_targets.py` holds the control that was missing (an empty
dataset must be flagged; a literal `dct:format` and a non-decimal `dcat:byteSize` must be flagged) and asserts
every shape set has targets -- **when re-vendoring shapes, a check that can never fail is worse than none**.
Expect the DCAT-AP tab and org-analytics DCAT pass rates to drop sharply after the re-run: that is the truth,
not a regression. The EU's top issues are dct:format as a literal (IRI expected) and dcat:byteSize not
xsd:decimal -- likely fixable once at the portal's DCAT export.

**GeoDCAT-AP control (2026-11-12):** the check shows 0 of ~12,162 conforming, so it was tested for the DCAT-AP "can never fail" bug --
it isn't: `tests/test_geodcat_positive_control.py` shows an empty dataset is flagged (title/description) and a title+description one
conforms. The 0% was the portal's RDF plus no layering: a real dataset (`epicheirisiako-programma-2019-2023`) failed on class-membership
findings (the export never types its skos:Concept / vcard:Email / dcat:DataService nodes), which hid the real gaps -- `dct:format` as text
and `spdx:Checksum` without `spdx:algorithm`. **`_GEODCAT_CHECK_VERSION` 2 (2026-11-12): GeoDCAT-AP now uses `_classify_dcat_results`
too** (`_geodcat_result_for_graph`): only structural findings count, class-membership ones are advisories (`tests/test_geodcat_layering.py`).
Verified on ONE dataset only; after the full re-run expect a real pass rate, and check the top GeoDCAT rows of `tools/violation_report.sql`.

**Package types: datasets vs data services (2026-11-12).** The portal's `type` facet reads dataset 22,952, data-service 127, **decision 110** =
23,189 unfiltered. The header counts `type:dataset`; `_list_all_datasets` had no `fq` and pushed all 237 non-datasets through the dataset shapes
and into the pass rate. Now all three listers go through `_list_packages(extra_fq)`, which queries each of `_CHECKED_PACKAGE_TYPES`
(dataset, data-service) with its own `fq` and tags rows `pkg_type` -- `package_search` does NOT return `type` via `fl`, so the tag comes from the
query. **Decisions are not checked -- a decision by the user (2026-11-12), not an oversight** (not real datasets, though their export IS a
dcat:Dataset with distributions and all 110 carried an HVD category: the HVD tab's checked count fell 1,278 -> 1,168 when the type split
dropped them; if the EU turns out to harvest them as datasets, add "decision" to `_CHECKED_PACKAGE_TYPES` and a third line in `_byTypeLineHtml`). Every result row carries `pkg_type`
(also a column on the 3 per-dataset caches; `unlisted` = no longer in the listing, NULL = not stamped yet = dataset), `summary.by_type` gives a
separate pass rate per type, and `_rollup_check_by_org` (org analytics) counts datasets only.
**The export does not say a service is a service:** `/dataset/<name>.rdf` redirects to `/dataset_series/<name>.rdf` for services and decisions, and a
service's graph is a plain `dcat:Dataset` (no `dcat:DataService`, no endpoint; checked on `attica-region-traffic-data`). `_export_root_kind(graph)`
says what the export is; a graph rooted in a `dcat:DataService` is validated with `_DCAT_SERVICE_SHAPES_GRAPH` (DCAT-AP 3 mandatory title +
endpointURL -- the vendored SEMIC file has no DataService shape; the nested `dcat:accessService` services of a dataset are NOT held to it) and
GeoDCAT-AP's own DataService shape; a CKAN data-service exported as `dcat:Dataset` is **non-compliant** (`_typed_augment_row`, `type_mismatch`,
idempotent). So expect the 127 services to read 0% until the portal exports `dcat:DataService` (item for the contractor); no code change is needed then.
No check-version bump: a cached data-service row without `exported_as` is simply re-checked (`_do_run_check`), datasets keep their cache.
`tests/test_package_types.py`, `tests/test_quality_listers.py`. All three Quality tabs show the per-type line, a "Data services" filter card and an
Excel Type column; HVD rows get no type verdict (they don't record `exported_as`, hence `records_export_kind` on dcat/geodcat only -- without it every
HVD-tagged service was re-fetched on every run, seen as "1,179 of 1,278 from cache" on 2026-11-12). Not done: separate org-analytics pass rate for
services -- **done 2026-11-12**: `OrgSnapshot` has `{hvd,dcat,geodcat}_services_{checked,conforms}` (migration adds them; older rows read 0), `_rollup_check_by_org(model, pkg_type)`
splits by type, the scorecard's `snapshot.services` feeds an extra line on each Org Analytics card (`tests/test_org_services_analytics.py`); the trend/peer charts are still datasets only. **Principle (user, 2026-11-12): comply with the official specs (DCAT-AP, DCAT-AP HVD, GeoDCAT-AP), not with a tool's reading of them; where the EU's reporting
tool and the spec disagree follow the spec.** Audit of the HVD check against the spec and the EU's HVD Reporting Tool (data.europa.eu/apps/hvd-reporting-tool):
**licences done (`_HVD_CHECK_VERSION` 5, `tests/test_hvd_license.py`)** -- `_license_status` reads only `dct:license` on distributions (bulk downloads, i.e. with a
`downloadURL`) and data services (own licence, else the distribution's via `dcat:accessService`), never the dataset's; open = the EU authority URIs CC_BY_4_0 / CC0
or a licence mapped to them (skos:exactMatch, owl:sameAs, skos:broadMatch, skos:narrowMatch -- the spec's list; **closeMatch ("not recommended") and rdfs:seeAlso are
deliberately NOT accepted although the EU reporting tool accepts them**); other CC versions / BY-SA / NC / ODC-By are NOT open; a MISSING licence is only "recommended"
(distribution) / optional (service) and no longer flags a dataset, a stated non-open one does.
**Checked against the DCAT-AP HVD 3.0.0 spec itself (semiceu.github.io/DCAT-AP/releases/3.0.0-hvd/, 2026-11-12) -- what is and is NOT required:** the spec states NO language
requirement for title/description (the "English title and description" came from the EU tool's page: NOT implemented); the most precise `hvdCategory` is only recommended
(the category itself is mandatory from the controlled vocabulary: already checked); a bulk download ("should be encoded as a Distribution", `downloadURL` "preferred") is a
strong recommendation, so `no_bulk_download` (`_HVD_CHECK_VERSION` 6) is REPORTED (warning detail, card, icon, filter, export) but does NOT flag a dataset
(`tests/test_hvd_bulk_download.py`); INSPIRE: no requirement. Mandatory per spec and already enforced by the shapes: Dataset applicableLegislation + hvdCategory + an associated
Data Service; Distribution accessURL + applicableLegislation; Data Service applicableLegislation, contactPoint, documentation (foaf:page), endpointURL, hvdCategory.
Rule of thumb: before adding an HVD check, find it in the spec's property tables -- a tool's list is not a requirement.

**HVD check migrated to the official DCAT-AP HVD 3.0.1 shapes (2026-12-09, `_HVD_CHECK_VERSION` 7) -- supersedes the 3.0.0 points above where they differ.** The EU's HVD reporting tool
(data.europa.eu/apps/hvd-reporting-tool) cites 3.0.1 ("mandatory since DCAT-AP HVD 3.0.1"), a SEMIC Recommendation published 2026-10-30 that the repo's Releases page does not list (latest
HVD release there is 3.0.0); the files are on the **`gh-pages` branch** of SEMICeu/DCAT-AP, `releases/3.0.1-hvd/html/hvd-SHACL-{base,ranges,usagenotes,cv}.ttl` -- vendored unchanged in
`shacl/hvd-3.0.1/` (`semiceu.github.io` was unreachable from the dev PC; `gh api ... ?ref=gh-pages` works). `_HVD_SHAPES_GRAPH` merges the four. What 3.0.1 changed (and the check now enforces):
`hvdCategory` MUST be the MOST PRECISE concept (the `cv` shape, needs the category hierarchy merged by `_augment_with_vocab`; the EU reports 1,227 datasets + 853 APIs without it);
Data Service `endpointDescription`, `contactPoint` and a language-tagged `title` are mandatory (all three real portal datasets sampled lacked endpointDescription and a language tag on the API
title); a Distribution has EXACTLY ONE of `dcat:accessService` / `dcat:downloadURL` (the portal's export puts BOTH on one distribution -- a violation the EU tool does not even list);
an English title/description and a contact point's email/URL are WARNINGS; licence mappings are `exactMatch` / `narrowMatch` / `owl:sameAs` only (broadMatch, closeMatch, seeAlso removed).
Implementation notes: `conforms = not violations` (pyshacl's own flag fails a dataset for a Warning too); property shapes are blank nodes or named `...#dcat:DatasetShape/API`, so
`_hvd_shape_owner` finds the owning node shape through `sh:property` (a suffix test on the shape IRI no longer works; pyshacl may skolemize blank-node shapes); `no_api_access` is the MinCount on
the Dataset's compound (blank-node) path; results about the EU's own licence document (which we merge in) are dropped (`_EU_LICENCE_AUTHORITY`) -- it has two `skos:exactMatch` and the new
LicenseDocument shape objects to that. **Correction:** a distribution/API with NEITHER `dct:license` NOR `dct:rights` is a `legalInformation` VIOLATION in the shapes (it always was), so it DOES fail
the dataset -- only our own `license_missing` card is informational. The "no bulk download" Warning in the shapes means "no distribution at all"; our own `no_bulk_download` (no `downloadURL`
anywhere) stays graph-based and non-failing. `tests/test_hvd_301.py` has the positive control (a complete compliant dataset: zero violations) and one negative control per rule.
The pass rate drops after the re-run; that is the truth (the EU lists 16 findings for Greece). The first real run (2026-12-09, 1,214 datasets): **0 compliant** -- every dataset with an API has the
export-wide defects (no endpointDescription, a distribution that is both download and API) and nearly all lack the most precise category; it moves only when the portal's export changes.
**Second view: the EU tool's OWN definitions (`hvd_eu_tool.py`, `_HVD_CHECK_VERSION` 8).** The EU tool (data.europa.eu/apps/hvd-reporting-tool) is its own implementation of the rules and differs from the spec: it
requires an English title/description (datasets AND APIs), counts only `dct:license` (not `dct:rights`), accepts six licence-mapping predicates (3.0.1 kept three), treats "no HVD-tagged API" as acceptable with a bulk
download, and counts distributions / APIs / datasets as its unit. `evaluate(graph)` applies its 21 findings (16 issues + 5 "passing checks", quoted from its Findings tab 2026-12-08; "HVD-tagged" = cites the HVD
regulation in applicableLegislation, an API also by hvdCategory; granular = nothing has the concept as skos:broader) -> `row["eu_findings"]`, summed in `summary.eu_tool` (`_hvd_summary_extra`, also for scoped users),
shown in a collapsible three-column panel in the HVD tab (click = filter `eu_<id>`), and an "EU tool findings" Excel column. The module is self-contained (runs in spawned pool workers). NOT yet calibrated against the
tool's "View affected datasets" lists -- do that for one or two findings before trusting a number. `tests/test_hvd_eu_tool.py`. UI note: a dataset's findings are a full-width row UNDER its summary row (they were an
8%-wide last column that wrapped one word per line once the 3.0.1 messages got longer).

## DCAT-AP compliance = the EU's structural layer (2026-11-02, `_DCAT_CHECK_VERSION` 4)

`tools/violation_report.sql` (read-only, run on the VM) showed 23,001 of 23,568 datasets non-conforming and **0** flagged `vocabulary_issue`:
the MDR vocabulary shapes are blank nodes, so the old `"mdrcv" in shape IRI` test never matched. Now every node of the vocabulary file is
marked (`_VOCAB_SHAPE_MARK`) and `_dcat_finding_category` sorts each finding: **structural** (counts), **vocabulary**, **type** (class/nested
shape -- needs the ontologies the EU validates with), **blank_node** (nodeKind IRI vs the EU's BlankNodeOrIRI). A dataset conforms when it has
no structural violation (`_dcat_result_for_graph`); the rest are `severity: warning` details carrying their `category`. Rationale: the EU's own
report counts dct:format as plain text (82,556) and dcat:byteSize not xsd:decimal (74,203) and NOT our publisher (22,389) / spatial (21,952) /
vocabulary findings; SEMIC's validator separates core, vocabulary and background-knowledge layers. Decided with the user: "as compliant as
possible with the EU rules and checks". `tests/test_dcat_eu_alignment.py`. After the next run compare the MQA tab's per-property table: ours
should now sit close to the EU's. GeoDCAT-AP and HVD are NOT changed (GeoDCAT is not an EU-scored check).

**Four more EU node-kind rules (2026-11-12, `_DCAT_CHECK_VERSION` 5 = a full re-run).** Sampling data.europa.eu's own violation list for our catalogue
(`/api/mqa/cache/catalogues/data-gov-gr/violations?limit=&offset=`; 30,000 of 161,554 rows, spread across offsets) showed rules the vendored SEMIC file does not
state: `dcatap:applicableLegislation` NodeKind[IRI] (text like "ν.4270/2014"; ~1,900 findings -- the biggest gap), `dct:identifier` NodeKind[Literal] (an IRI where text
belongs), `dct:language` on distributions and `dcat:mediaType` NodeKind[BlankNodeOrIRI] (text "el" / "cif/ xml"). They are added next to the target statements in
app.py (`_DCAT_SHAPES_GRAPH`, so also in `_DCAT_SERVICE_SHAPES_GRAPH`), all structural; `tests/test_dcat_eu_node_kinds.py` uses the EU's real values. The classifier also
changed: only a BLANK NODE that breaks a node-kind rule is the advisory `blank_node` case (it used to be any non-literal, which would have hidden an IRI-for-literal).
The EU reported none of accessURL / type / description in the sample, which is what we flag beyond it. Expect the DCAT-AP pass rate to drop a little after the re-run
(mostly the legislation-as-text datasets); the MQA tab's per-property table should show ours closer to the EU's.

**Vocabulary lookups keep facts, not documents (2026-11-02).** During the first full v4 run each of the 5 validation subprocesses grew
~11 MB/min (190 -> 248 MB in 4.5 min; web service 1.87 -> 2.14 GB, heading for its 5 GB `MemoryMax`): `_get_vocab_graph` cached every
dereferenced vocabulary document WHOLE (concept schemes: file types, languages, countries, corporate bodies) while the DCAT-AP check reads
only the triples about one node. `_merge_vocab_node_facts` now uses `_get_vocab_node_facts`: a bounded LRU (`_VOCAB_FACTS_MAX`) of just
those triples, failures remembered too (`tests/test_vocab_facts_cache.py`; 20 documents: +303 MB before, +35 MB after). `_get_vocab_graph`
(whole documents) remains for HVD only, which touches a handful of URLs. When a run is slow or memory looks odd, compare two `ps` readings
of the `multiprocessing.spawn` children a few minutes apart -- they should stay flat.

**What the portal must fix** (the CKAN DCAT export, not this repo): `dct:format` as an EU file-type IRI (plain text on 21,284 datasets: `<dct:format>JSON</dct:format>`
seen in the RDF), `dcat:byteSize` as `xsd:decimal` (19,397), `dcat:mediaType` as an IANA IRI; HVD: ELI IRI in `dcatap:applicableLegislation` (282),
contact point (231), API access URL (122), `dcatap:hvdCategory` (65). The check reuses a dataset's cached result until CKAN's `metadata_modified`
changes, which an export change does not touch: after the portal fix, bump `_DCAT_CHECK_VERSION` to force a full re-check.

## Detail views are modals, not slide-overs (2026-10-22)

The organization, organization-contacts, dataset and dataset-analytics detail views were 440px
`offcanvas-end` slide-overs; they are now Bootstrap **modals** (`modal-xl`/`modal-lg`, centered, scrollable),
like the user panel always was. Organization, dataset and dataset-analytics use a two-column body
(`row g-4` > `col-lg-7` + `col-lg-5`; the right column's first heading gets its top margin removed by a CSS
rule in index.html). Same element ids as before, so the loaders/renderers are unchanged. Open/close with
`new bootstrap.Modal(...)` -- constructing an Offcanvas on a `.modal` fails quietly, so
`tests/test_org_detail_modal.py` guards markup vs. script (there is no browser test). Stacking one over
another (org -> dataset -> analytics) is handled by `_bringOverlayToFront`/the `show.bs.modal` listener.
**New detail views should be modals too** (consistency was an explicit request); never reintroduce an offcanvas.

## MQA tab: history + EU-vs-our DCAT-AP comparison (shipped 2026-10-22)

data.europa.eu moved its MQA API to metricsVersion 2.x: an overall score (`{value, max}`, ~5.85/7.5), entity
counts, and per-metric coverage (weight + dimension) -- **no per-dimension scores any more**, which made the
page show "NaN / 0". `_normalize_mqa()` (app.py) reshapes it (idempotent; also repairs an already-cached raw row
on read): the official overall score, plus per-dimension *weighted metric coverage* computed here and labelled
as such on the page. `MqaSnapshot` keeps a dated history (one row per distinct published score;
`/api/quality/mqa/history`, chart on the tab). Their history API only goes back to Sep 2026 under v2.
- **Violations comparison**: their `GET .../catalogues/data-gov-gr/violations` lists every DCAT-AP SHACL
  violation (~158.7k rows, ~70 MB). `_fetch_mqa_violation_summary()` pulls it in a background thread (on a
  newly published score, or the admin button) and keeps only per-property counts + a count per dataset
  (`MqaViolationSummary`, latest 5 kept); `/api/quality/mqa/comparison` lines it up with
  `_our_dcat_violations()` (our DCAT-AP check, violations only, grouped by property IRI).
- **Their API paging is slow and erratic at depth** (found by running it for real, not from the mocked tests):
  `offset` works, `page`/`skip`/`start` are ignored, a 20k-row page deep in the list timed out at 180 s and
  discarded the whole pull. So: 5000-row pages, 240 s timeout, 4 attempts, and a page that still fails is
  skipped and the summary marked `complete: false` (the page shows a "partial" note). A full real pull took
  ~5.5 min. Row count can exceed `count` slightly (the list shifts while paging).
- **Real result (2026-10-22)**: 158,700 violations on 21,966 datasets, all severity Violation: `dct:format`
  not an IRI (82,556), `dcat:byteSize` not xsd:decimal (74,203), applicableLegislation (1,890), then a long tail
  (identifier 80, language 21, mediaType 17). Note the score's own `counts.datasets` (5,391 on 2026-10-18, up from
  3,780 in Sep) is far below the ~22k datasets the violation list references -- they are computed at different
  stages, so don't present "N of counts.datasets" anywhere. An early 5,000-row sample suggested a very
  different split (54/38/8%) because rows are grouped by dataset -- only trust the full pull.
- Dataset-level comparison is NOT done: their `reference` is a data.europa.eu uuid and ours is the CKAN `name`;
  whether the uuid equals the CKAN package id was never verified (would need one read of the live portal).

## Org-scoped users: org admins see only their own organizations (shipped 2026-10-21)

A CKAN org admin who signs in through Keycloak becomes an **org-scoped** user
(`User.org_scoped`, `User.ckan_orgs` = JSON list of CKAN org slugs, refreshed from
CKAN at every Keycloak login). They see Organizations, Org Analytics, Datasets,
Quality, Traffic, Insights and Geo Insights -- for their own orgs only -- and nothing else (no Overview,
Comms, Contacts, Health, MQA, admin panel; the
header's portal-wide totals and "Check Now" are not rendered for them). Insights = their own datasets' growth over
time + a small summary (`/api/stats/dataset-growth`, scoped via `_scoped_dataset_growth`); Geo Insights = one point per
geospatial dataset of theirs (`_scoped_geo_locations`, click opens the dataset). Temporal Insights is still an empty
"coming soon" placeholder. The sidebar tab list AND the tab-route check for them use the fixed `_ORG_SCOPED_TABS`,
never the stored `allowed_tabs` (so users created before a tab existed get it too).
- **Enforced server-side, deny-by-default**: `require_login` calls
  `_org_scope_route_ok`, a method+regex allowlist (`_ORG_SCOPE_ALLOWED`); any
  route not on it is a 403 for a scoped user, *independent of `allowed_tabs`*
  (a superadmin granting extra tabs doesn't widen it). **A new `/api/...` route
  is therefore invisible to scoped users until it is added to that list** --
  and if you add it, it must filter by `_session_org_scope()` itself.
- Per-route filtering: org-analytics (slug must be in scope; peer/portal
  benchmarks are averages and percentile only, never another org's name),
  `datasets/search` (scope injected as `fq`; `format`/`type` containing `"` are
  refused because they are interpolated in quotes and could OR the scope away),
  `datasets/<name>` (404 if another org's), `datasets/formats`,
  `organizations` list/detail, quality results + Excel export
  (`_load_check_result_for_user`: datasets filtered by `org_slug`, summary
  recomputed from the org's own cache rows; a row with no `org_slug` is never shown),
  Matomo `top-datasets` (their datasets' own pages, from `_matomo_dataset_page_visits`) and `dataset-stats`/`dataset-analytics` (dataset's CKAN org looked up first). Matomo `top-downloads` is scoped too (2026-11-02):
  `_scoped_top_downloads` matches the WHOLE portal download report (`_matomo_all_downloads`) against their
  datasets' resource URLs (`_scope_resource_index`, scheme/trailing-slash insensitive) or
  `/dataset/<theirs>/resource/` portal links; unattributable files are dropped. Not yet verified against the
  real portal -- check a real org admin's list after deploy. **API calls are scoped too**: the Matomo event NAME is the full API URL
  (`.../package_show?id=<dataset>`, `.../datastore_search?resource_id=<uuid>`), so `_scoped_api_calls` keeps only calls
  whose `?id=`/`?resource_id=` is one of their datasets/dataset uuids/resource uuids (`_scope_resource_index` "ids"). Searches
  and other orgs' calls can't be attributed and are dropped; the response never carries raw URLs (they hold other
  people's search terms). Portal-wide Matomo summary/searches are not available to them.
- The scope is cached in the session as `session["org_scope"]` by **every** place
  that fills the session from a user (password login, passkey, set-password,
  Keycloak callback, and API-token auth -- a scoped user's token is scoped too).
  A session missing the key is resolved from the DB (fails closed). A CKAN
  membership change applies at the user's next Keycloak sign-in.
- Users **created** by the Keycloak login are scoped (non-sysadmin); an existing CRM
  user linked by email keeps their roles and is *not* scoped automatically. **Admin
  toggle (2026-11-12):** a superadmin can limit any non-admin user to hand-picked
  organizations, or lift the limit, from the user table's building button
  (`POST /api/users/<id>/scope`, `admin_users.html` `scopeModal`, `tests/test_admin_org_scope.py`).
  `User.scope_manual` marks a hand-picked list: the Keycloak login then does NOT overwrite
  `ckan_orgs` from CKAN. Never for a superadmin, an admin or oneself (400). Like tab access
  it is cached in the session, so it applies at the user's NEXT sign-in. Their Organizations tab never
  reads/writes the browser-wide `orgs_cache_v2` localStorage list.
- Frontend: `window.__ORG_SCOPED__` (`ORG_SCOPED` in app.js) skips Overview/Live
  Visitors/MQA loading, hides the check-run buttons and the portal-wide traffic
  panels, and opens Org Analytics on the user's first org. Tests:
  `tests/test_org_scope.py`.

## Mass email by audience (shipped 2026-11-03)

The admin panel's Mass Email tab has two modes: the original "pick dashboard users" checkbox list (synchronous, `user_ids`) and **By criteria**.
By criteria resolves recipients from up to three pools -- the Contacts directory (`OrgContact`), the portal's member accounts (the cached CKAN
fetch behind Contacts > Portal Members, `_pm_cache`) and dashboard users -- through `_resolve_mass_email_audience(pools, criteria)`, deduplicated by
address. Criteria are ANDed: organizations (CKAN slugs), role (`_MASS_EMAIL_ROLES`, mapped from contact types / portal capacity / dashboard flags),
organization category (`OrgClassification`) and data-quality status (latest `OrgSnapshot`; pass rates are fractions 0..1). **Contacts carry HRMS
labels, not CKAN slugs, so they are matched to an organization by normalized title (`_norm_org_text`); one that can't be matched is NEVER selected by an
organization-level criterion and is counted in the preview (`no_matching_org`)** -- same fuzzy-match limit that keeps org-scoped contacts/communications
unbuilt. The flow: preview (`/api/admin/mass-email/audience`) -> optional test to the admin only (`/test`) -> send (`/api/admin/mass-email` with `audience`).
A send makes a `MassEmailJob` + one `MassEmailRecipient` row each (the previewed list is stored, not re-resolved), runs in a daemon thread
(`_run_mass_email_job`), records every result, and heartbeats; a job whose heartbeat is stale was killed (deploy) and can be resumed -- only `pending`
recipients are sent. Merge fields `{{name}}`, `{{first_name}}`, `{{organization}}`, `{{x|fallback}}` (`_render_mass_email`). `log_comms` writes one
case-less `Communication` per organization reached (source `mass-email`, Outbound, Email). Limits: 5,000 recipients per send, one running send at a
time, refused (503) when SMTP isn't configured. **`admin_users.html` is a Jinja template: a literal `{{name}}` in it must be written
`{{ '{{' }}name{{ '}}' }}`** or it renders as nothing. POSTs use the `d=<base64>` form (the WAF blocks raw HTML bodies). Tests: `tests/test_mass_email_audience.py`.

**Quota is now a superadmin setting (2026-12-16):** a card at the top of the Mass Email tab (`/api/admin/mass-email/quota`, `AppSetting` key `email_quota`, `_quota_settings()`) sets the monthly limit and reserve and shows sent/left/reset; it beats the `.env` values (fallback only; a saved 0 = no cap); no restart needed. **The monitor no longer shares its SendGrid quota with the portal (user, 2026-12-16), so the reserve can be 0** -- the portal-mail caveat below is historical. `tests/test_email_quota.py`.

**Sender domain verified, Reply-To (2026-12-17).** `monitor.data.gov.gr` is verified in SendGrid and a test mail showed `spf=pass`, `dkim=pass`, `dmarc=pass` (Outlook headers). The Reply-To address (header on every mail `send_email` sends) is a superadmin setting in the Mass Email tab's top card (`/api/admin/mass-email/reply-to`, `AppSetting` key `email_reply_to`, `_reply_to_setting()`); a saved value (even empty = none) beats the `EMAIL_REPLY_TO` `.env` fallback; no restart. `tests/test_email_reply_to.py`.

**Delivery tracking / bounces (2026-12-17).** `MassEmailRecipient.status` only means "SendGrid accepted it". `send_email(..., unique_args={"rid": r.id})` adds an `X-SMTPAPI` header; SendGrid's **Event Webhook** posts delivered / deferred / bounce / dropped / spamreport events (with `rid`) to `POST /api/email-sync/sendgrid-events/<SENDGRID_EVENT_SECRET>` (`sendgrid_events_webhook`, `_apply_sendgrid_events`; secret path like the inbound webhook, 404 when unset) and the outcome is stored on `delivery`/`delivery_detail`/`delivery_at` (a later event never downgrades: deferred < delivered < bounce/dropped < spamreport). The job card / Send History eye view shows delivered / bounced / spam counts and a bounce list with reasons. **To turn it on (not done yet):** set `SENDGRID_EVENT_SECRET` (long random) in the VM `.env`, restart, copy the URL shown in the Mass Email top card into SendGrid > Settings > Mail Settings > Event Webhook (tick Delivered, Deferred, Bounced, Dropped, Spam Reports; do NOT enable the signature option, we do not verify it), and check the WAF lets SendGrid's POST through (as it did for Inbound Parse). Only mails sent AFTER this deploy carry the `rid`. `tests/test_sendgrid_events.py`.

**Contacts sync from the team's To_DO list (2026-12-17).** `tools/build_contacts_sync.py` turns the workbook (sheets ΔΙΑΧΕΙΡΙΣΤΕΣ STAGING = portal admins/editors, ΥΧΔ = DGOs) into one cleaned file, one row per e-mail (Κεντρικός / Αν. Κεντρικός Διαχειριστής -> `Κεντρικός Διαχειριστής Οργανισμού`, Διαχειριστής -> Org Administrator, Συντάκτης -> Org Editor, ΥΧΔ / Αναπληρωτής ΥΧΔ -> Data Governance Officer; Αναρτητής / Σημείο Επαφής / Επιχειρησιακός -> no type; cells it cannot read go to a "To fix" sheet, nothing is guessed). `POST /api/contacts/sync` (superadmin; `contacts_sync.py`, pure rules) = PREVIEW unless `apply=1`: adds missing people by e-mail, fills EMPTY fields and adds missing types/organizations of existing ones, NEVER overwrites a different value (a conflict list instead). UI: card at the top of Contacts to Review in the admin panel; scripted: `tools/contacts_sync_cli.py` (Bearer token from `MONITOR_API_TOKEN`, writes the preview to Excel). The existing `/api/contacts/import` only adds and expects another column order. Tests `tests/test_contacts_sync.py`. **Applied on production 2026-12-17: 799 added, 194 updated** (58 conflicts and 1 ambiguous e-mail, `g.panagopoulou@statistics.gr` on 4 contacts, left for hand edit; the file lists one person twice under `@2dype` and a typo `@2hdype`).

**Monthly quota guard (2026-11-12).** The SendGrid account is capped at 1,000 emails a MONTH and the audience (all portal org users) is large and
growing, with 2-3 mailings in a peak month. `EMAIL_MONTHLY_LIMIT` (0 = off, the default) and `EMAIL_MONTHLY_RESERVE` in `.env`. **The same SendGrid account also sends the data.gov.gr
portal's own mail (activation, system messages)**, which this guard cannot see: the reserve must cover the portal's real monthly volume (SendGrid Stats)
plus a margin, otherwise a mailing can exhaust the cap and block portal activations. Better long term: a separate SendGrid API key/subuser or provider
for CRM mass mail, or reading SendGrid's own usage (Stats API, needs a key with the stats scope) instead of a manual reserve; `_email_quota()` counts this calendar month's sent `MassEmailRecipient` rows + the older pick-users `MassEmailLog` successes;
a send, a resume or a pick-users send that does not fit is refused with 409 BEFORE anything is created or sent (`_quota_refusal`), and the preview shows
"X of Y left (resets D)" in red when the audience is too big. `tests/test_email_quota.py`. SMTP is generic (`SMTP_SERVER`), so another provider is only
config; the inbound Mail Parser stays on SendGrid's Inbound Parse.

**Full list + merge fields (2026-11-03):** the preview's "View the full list" posts the same audience with `full: true` and gets every recipient (email, name, organizations, roles, pools) for a client-side, accent-insensitive search modal. Merge fields are inserted with buttons, and the "if no name / no organization, write" fallbacks are inputs: `_meBakeFallbacks` turns `{{name}}` into `{{name|<fallback>}}` in the subject/message at send time (criteria mode only), so the backend and the stored job need no extra field. Never write a literal `{{x|y}}` in `admin_users.html` (even in a JS comment): Jinja reads it as a filter.

**Per-organization text (2026-12-16).** `{{org_block}}` (merge field) + `audience.org_blocks` = `{org slug: plain text}`, uploaded in the Mass Email tab as a JSON file: ONE send, each organization's people get their own text (a dataset list, faults, proposals). `_resolve_audience_with_blocks` narrows the audience to the organizations that HAVE text, sets each recipient's `block_html` (stored on `MassEmailRecipient.block_html`; several organizations -> all their texts under `<h4>` titles), `_block_text_to_html` escapes everything (a "- " line is a bullet; no markup from the file survives); a message with `{{org_block}}` and no file (or the reverse) is refused (400); the preview lists file organizations nobody could be found for. Quota guard, test-send, resume and logging are the ordinary ones. `tests/test_mass_email_org_blocks.py`. Built for the HVD owner notices (faults + proposed granular category); first real use: pilot on 3 organizations, test-send to yourself first.

**Roles come from CKAN (2026-11-03):** a portal member's role is `_capacity_role(capacity)` -- the CKAN capacity as reported, so a role the portal adds later appears in the Role filter by itself (`org_<capacity>`, labelled with CKAN's own word via `role_labels`; a capacity that equals a built-in role id joins it). Only the contact-directory roles (`_CONTACT_TYPE_ROLE`) are still a fixed list.

**Org categories come from CKAN's `publishertype` (2026-11-03).** Each CKAN organization carries a top-level `publishertype` (an ADMS publisher-type IRI, e.g. `.../publishertype/NationalAuthority`) -- returned by `organization_show` but NOT by `organization_list` (checked live). `_refresh_org_publishertypes` reads it for every org (one GET each, 6 in parallel, at most daily, background loop only) into `_org_publishertype`, `_do_classify_orgs` stores it in `OrgClassification.publisher_type` and `_classify_org(title, publisher_type)` maps it: Local->municipality, Regional->region, Academia->university, Company->company, NationalAuthority->ministry / decentralized_admin by title else the new `national_authority`, other types->other; no type -> the old title keywords. Categories are now ministry, municipality, region, decentralized_admin, national_authority, university, company, other. Manual overrides still win. This supersedes the HRMS-payload question above for categorisation.

## Conventions

- i18n: every user-facing string needs both an `en` and `el` entry, kept
  in sync (both `static/app.js`'s `TRANSLATIONS` object and
  `admin_users.html`'s own separate i18n dicts, since that page is
  standalone).
- When multiple unrelated changes are mid-flight in the same file, check
  `git diff` before `git add <file>` — staging by filename stages the
  *whole* file, not just your intended hunk.
- Superadmin gates (`_require_superadmin()`) are purely additive on top of
  routes with no other restriction — never build a superadmin-only path
  that accidentally excludes superadmins from something a regular user can
  already do. Superadmin must always be a strict superset.
- Auto commit+push to `main` is authorized for this repo (no need to ask
  before each push) until the user says otherwise.
- Don't originate test/verification traffic at the actual production
  infrastructure without asking first.
- **Never change the data.gov.gr portal itself** (its CKAN data, vocabularies, or its repos/branches/PRs: `OpenDataGR/ckanext-*`, `open-data-*`) -- it is the contractor's; only read it and SUGGEST changes to him (user, 2026-12-10). The two one-dataset write tests on `emy-station-183` (leaf HVD category; a stray data-service record) were approved once and are not a precedent; `tools/hvd_leaf_test.py` and `tools/hvd_service_test.py` stay as evidence tools, do not use `--apply` again.

## Mail-ingestion pipeline redesign (completed 2026-08-17)

Goal: automate the inbound-email → Case/Communication pipeline end to end,
**except contact creation**, which stays the one human checkpoint (via a
new superadmin-only review queue), because a bad contact pollutes a
persistent, reused directory (mailing lists, exports) in a way a bad case
match doesn't. All 7 planned sections have shipped; kept here as a
reference for the reasoning behind the current shape of this subsystem,
not as a pending-work tracker.

Key decisions implemented:
- `_resolve_case_for_contacts` (app.py): no more sender-history
  tie-breaker for attaching to an existing case — if no Open case's
  subject matches, a new case is always opened. Subject matching is
  substring containment (not exact equality). `multiple_open_cases`
  auto-resolves (prefer a subject-matched candidate with prior contact
  history, then the most-recently-active one) instead of asking a human.
- `Case` is now **multi-org**: `Case.org_codes` (JSON list of
  `{code, label}`, mirrors `OrgContact.org_codes` exactly, same
  parse-with-fallback pattern). An email/thread always attaches to
  **exactly one** case, however many orgs or messages it touches — never
  splits into several. `Communication.org_name`/`org_title` stay
  single-value per entry, always derived from the actual contacts being
  credited on that entry (`_create_email_communication`), **never** from
  the case's own primary org (a case's primary org can now differ from a
  given Communication's own org).
- `_finish_unmatched_resolution` (app.py): resolving an unmatched
  participant (approve-as-new or merge-into-existing, via
  `/api/unmatched-contacts/<id>/create|resolve`) now automatically
  resolves/opens a case and logs a Communication for them — the human
  step is *only* identifying the contact; everything downstream is
  automatic. Deliberately does NOT just re-run the ordinary email-based
  matcher (which fails when merging into a contact registered under a
  different email than the one the participant actually sent from).
- **Contacts to Review** page shipped: `admin_users.html`'s
  `panel-contact-review` tab (superadmin-only) — a flat table of every
  pending `UnmatchedEmailContact` (via `GET /api/unmatched-contacts`),
  with a resolve modal (`contactReviewModal`) offering "Register as new"
  (calls `/create` directly, one request) or "Merge into existing" (a new
  contact search-and-pick widget, feeds `/resolve`).
- **Deprecated old inline flows removed**: `admin_users.html`'s old
  per-email "Unregistered participants" register-contact block +
  `unmatchedContactCreateModal`, and the main dashboard's inline "Also
  register this sender as a contact" fields in `openInboundAttachModal`
  (plus `saveInboundAttach`'s `new_contact`/`unmatched_id` payload and
  `inbound_email_attach`'s handling of it in app.py). The **Contacts to
  Review** queue is now the sole place a sender gets turned into a
  contact.
- **Superadmin case-correction tools shipped**: `PATCH /api/cases/<id>`
  now also accepts `org_codes`/`org_name`/`org_title` (superadmin-gated;
  `subject`/`deadline` stay open to everyone). New
  `POST /api/communications/<id>/reassign-case` (move one entry off the
  wrong case; refuses the Initial Contact entry) and
  `POST /api/cases/<id>/merge` (fold one case entirely into another,
  demoting the source's Initial Contact to a regular entry, unioning
  `org_codes`). Frontend: "Edit organizations"/"Merge into another case"
  buttons on the Comm modal's case-info box, plus a "Reassign to another
  case" link by the status field — all gated on the main dashboard's new
  `window.__IS_SUPERADMIN__` flag (`is_superadmin` wasn't previously
  passed to `index.html` at all; only `admin_users.html` had it). When
  moving a `Communication` between cases in code, always assign via the
  relationship (`comm.case = target`), never the raw `comm.case_id`
  column — `Case.communications` carries `cascade="all,
  delete-orphan"`, which tracks membership off the in-memory collection,
  so a raw FK write left stale in a loaded `case.communications`
  collection gets cascade-deleted out from under you the moment the old
  case is deleted.

If you need to change this area further, note that the design went
through many iterations and reversals during the original discussion
(e.g. several "open to everyone" permission decisions were later reversed
to superadmin-only) that aren't all re-derivable from the code alone — a
quick recap of intent from the user before diving in is the safest move
for anything non-trivial here.

## Communications tab: split-workspace layout (shipped 2026-08-25, revised through 2026-08-26)

**The split-workspace list-left/detail-right layout applies to Cases and
By-Org** (`col-lg-4`/`col-lg-8` — widened from an initial
`col-lg-7`/`col-lg-5` per user feedback that the detail panel should be
the dominant column, stacking below 992px like every other 2-column area
in the app). Timeline/All don't get it — they're plain browse/scan views
over individual entries, not a "read one thing's detail" view — so
`setCommsView(mode)` sets `#commsListCol`/`#commsDetailCol`'s width/
visibility per mode: `mode === 'cases'` or `mode === 'grouped'` keeps the
split (`col-lg-4` + visible panel), Timeline/All get `#commsListCol` at
full `col-12` and `#commsDetailCol` hidden (`d-none`), and clicking a row
in those 2 opens the ordinary Add/Edit modal (`openCommModal`) instead.
Cases and By-Org show different things in the same panel — a case's
thread vs. an org's communications (which, unlike a case, can span
several cases) — so `_renderCommsDetailPanel()` is just a small
dispatcher on `_commsViewMode` that calls `_renderCommsCaseDetailPanel()`
or `_renderCommsOrgDetailPanel()`. `setCommsView` clears whichever
selection doesn't belong to the mode being switched to and re-renders the
panel immediately, so there's no stale selection/content left visible
behind a mode switch.

- Selection state is two plain module vars, `_commsSelectedCaseId`/
  `_commsSelectedOrgTitle` (in-memory only, not persisted, only one set at
  a time) — same shape as the Live Visitors list↔map selection
  (`_selectLiveVisit`). `_selectCommsCase(caseId)`/`_selectCommsOrg(orgTitle)`,
  called only from a Cases-view card's or By-Org row's own `onclick`, are
  the two entry points. Highlight is a pure CSS-class toggle
  (`.comms-row-selected`) reapplied at the end of `_renderCommsCaseGroups`/
  `_renderCommsOrgGroups` — resolved via the `data-case-id` attribute for
  cases, but via a plain `dataset.org` comparison (not a
  `[data-org="..."]` selector string) for orgs, since an org title
  containing a `"` would otherwise break the selector.
- By-Org's own left-column rows dropped their inline expand-in-place
  entirely (same move Cases view made first) — clicking an org selects it
  into the panel instead, which shows every communication for that org
  (`_commsListRowHtml` rows, `showCaseBadge: true` since one org can span
  more than one case) with an "Add" button in the header
  (`openCommModal(null, org, orgCode)`, replacing the old per-row "+"
  button). An org has no status/deadline/close-reopen concept the way a
  case does, so its header only names it and its entry count — no
  case-tools dropdown, no Close/Reopen, no Add Follow-up (those 3 buttons
  are explicitly hidden by `_renderCommsOrgDetailHeader`, and the case
  header explicitly hides the org's own Add button in turn).
- **None of the left column's row templates are `<table>`s any more.**
  The original implementation kept each view's pre-existing fixed-pixel
  `<table>` (e.g. a 190px status column, sized for the old full-width
  card) and only added the detail panel alongside it — at the narrower
  `col-lg-4` width that produced actually-broken rendering (a column
  header like "Σημειώσεις" wrapping one character per line because its
  column had been squeezed to near-zero). Cases view was rebuilt first
  (compact `.comms-case-item` divs, no table). By-Org and the flat "All"
  view were rebuilt the same way once the same breakage showed up there
  too: `_commsListRowHtml(c, {showOrg, showCaseBadge, reveal})` is the
  one shared compact one-line row (date · org (flat view only) · subject
  · status pill · kebab actions menu — medium/direction/notes were
  dropped from this row entirely). It's used by `_renderCommsFlat`
  (rows open the ordinary Add/Edit modal on click, no panel there) and,
  separately, by `_renderCommsOrgDetailPanel` for the selected org's
  entries inside the detail panel (rows there also open the Add/Edit
  modal — there's no further nested selection once you're already inside
  the panel). The flat view's old clickable `<th>` column sort UI became
  `_commsSortMenuHtml()`, a small dropdown driving the same
  `_commsSortCol`/`_commsSortDir`/`sortComms()` state — there's no header
  row left to click. Timeline's own `.comm-timeline-item` divs were
  already flex-based, not a table, so they were never affected by this
  and are untouched. The Cases-view detail panel's own row template
  (`_commsDetailRowHtml`) is separate again from `_commsListRowHtml` —
  the panel already names the case's org/subject once in its own header,
  so its rows lead with contact name instead of repeating the subject on
  every line.
- Every row's edit/reassign/delete/follow-up actions collapsed from 2-4
  separate icon buttons into one round kebab-menu button
  (`_commsRowActionsMenuHtml(c, {followup})`, a Bootstrap dropdown) —
  shared by every row template (including the detail panel's own row) —
  once the narrower left column made that many icon buttons stop
  fitting without wrapping. Reassign is superadmin-gated inside that
  same menu, not a separate icon.
- `_renderCommsCaseDetailPanel`/`_renderCommsDetailHeader` (app.js) reuse
  `_fetchCommsCaseRows`/`_commsFetchCaseDetail` verbatim for data — no
  separate detail-panel data path. The header shows the case's
  status/no-response/auto-captured state as separate pill badges
  (`Case.to_dict` already computes `is_stale`/`has_auto_entry` — no
  backend change needed) rather than one run-on text line, with the org
  name/subject/opened-deadline info stacked below. Its action buttons:
  a superadmin-only "case tools" dropdown (Edit-orgs + Merge, folded
  into one button the same way row actions are), Close/Reopen
  (`#commsDetailToggleBtn`), and Add Follow-up. `openCaseOrgEditModal`/
  `openCaseMergeModal`/`openCaseReassignModal` each take an optional
  id-override parameter so they can be triggered from the panel (which
  has no `#commModal`/`#commCaseInfo` DOM to read a case id off of) as
  well as from their original modal-internal buttons.
- Fixed a latent bug this surfaced: `_confirmCaseTarget`'s reassign
  branch called `_commModal.hide()` unconditionally; reassigning without
  ever opening `#commModal` in that session (now a normal path via the
  row kebab menu or the panel) would throw. It's now guarded
  (`if (_commModal)`).
- The filter-facet panel (3 tabbed dimensions, unchanged logic) moved
  behind a "Filters" dropdown button, reusing the same
  `data-bs-auto-close="outside"` pattern as the Contacts tab's role
  picker. Its filter-card icons (and every other filter panel that
  reuses the shared `_renderFilterCardsGrid` — Catalog type, Contacts,
  File-contacts) are a small solid-color circle (white icon on the
  card's own accent color, via the existing `CARD_BORDER_COLOR` map)
  instead of a bare colored glyph.
- `_commsRefreshInPlace()` (SSE/save/close/reopen/merge/reassign all
  funnel through it) also refreshes the selected detail panel now
  (`_commsRefreshSelectedDetail`), independent of which left-view mode
  is active — the selected case can differ from whatever the left
  column happens to be displaying.
- **Button shape:** a fully-rounded "pill" button style (`border-radius:
  999px`) was tried on the main header and the Comms toolbar/detail-panel
  buttons, then explicitly reverted the same session — the user prefers
  Bootstrap's default rectangular (~6px corner) button style everywhere.
  Don't reintroduce a blanket pill-button rule; see
  `feedback_no_pill_shaped_buttons` in local memory for the fuller history
  if this comes up again.

## Organization Analytics (Phases 0–2 shipped 2026-09-16; Phase 3 open)

Per-org performance analytics: dataset count + HVD/DCAT-AP/GeoDCAT-AP pass
rates for a given org, benchmarked against its peer-group category average,
the portal-wide average/percentile, and its own history over time. A 4th
benchmark — "datasets published vs. datasets that could/should be
published" (a coverage/plurality ratio) — was deliberately deferred by the
user pending their own definition of what "should be published" means; the
schema leaves room for it (a future nullable column) but nothing computes
it yet. This was greenfield: no `Organization` model, no per-org quality
rollup, and no org-categorization concept existed anywhere before this.

Key decisions/shape:
- **No dedicated `Organization` model.** Orgs are still live CKAN data
  (`OrgsCache`). Peer-group categorization instead lives in a new
  `OrgClassification` table (models.py), keyed by CKAN org slug.
  `app._classify_org()` guesses a category (`ministry` / `municipality` /
  `region` / `decentralized_admin` / `university` / `other`) from the org's
  Greek-language title via ordered keyword matching — **not** from an HRMS
  type field, because `public_orgs()` (app.py) has only ever extracted
  `code`+`preferredLabel` from HRMS's response and the actual shape of that
  payload (whether it exposes a usable type/category field) was never
  confirmed (network-blocked from the dev sandbox at the time). If revisiting
  this, check the live HRMS payload first — it may simplify or replace the
  heuristic. `heuristic_category` is stored separately from the effective
  `category` so re-running the classifier (`app._do_classify_orgs()`, on the
  same cadence as `_do_refresh_orgs()`, i.e. every 30 min + once at startup)
  never clobbers a superadmin's manual override (`is_override`); only
  `heuristic_category` gets refreshed on an overridden row.
- **Org info on `package_search` results (two bugs, the second found 2026-10-22)**:
  `_list_hvd_datasets`/`_list_all_datasets`/`_list_geo_datasets` first read a nonexistent
  `organization_card` key (so `org_title`, and HVD's `publisher_mismatch`, was silently
  empty). Phase 0 "fixed" it to read `organization` as an object -- but those queries
  restrict fields with `fl`, and then CKAN returns `organization` as a bare **slug string**,
  so every check run crashed with `'str' object has no attribute 'get'` (invisible for a
  month because the checks only run when stale, and it left every org-analytics pass rate
  empty). Now `_package_org()` handles both shapes, resolving the title from the orgs
  cache via `_org_title_by_slug()`; `tests/test_quality_listers.py`. Lesson: a mocked
  response can't tell you a field's shape -- the dev sandbox couldn't reach CKAN, so this
  was never seen against the real API until it failed in production.
  A **second** bug sat behind it (found the same day): `_do_run_check` committed the
  org_slug backfill and then kept using the now-expired cached ORM rows after the
  backfill's `app.app_context()` had closed -> "Instance <...CheckCache> is not bound to a
  Session". It now copies what it needs into plain tuples (`cached_snap`) inside the
  session. `_do_run_check` swallows every exception into the check's `error` status, so a
  test must assert `_get_check_status(...)["error"] is None` -- the older backfill test
  only looked at a side effect and passed while the run crashed
  (`tests/test_quality_run_end_to_end.py` covers it, incl. in a plain thread like prod).
- **Per-dataset quality-check rows now carry `org_slug`**: a nullable,
  indexed column added to `HvdDatasetCheckCache`/`DcatApDatasetCheckCache`/
  `GeoDcatDatasetCheckCache`. `_do_run_check()` backfills it for **every**
  dataset in the current run's list each time it runs — including
  cache-reused rows, not just newly re-checked ones — since
  `list_datasets()` already returns org info at zero extra CKAN-call cost.
  This matters: the old cache-hit path never touched a dataset's DB row at
  all when reusing it as-is, so without this an org rename/transfer would
  never be reflected without a full re-check.
- **`OrgSnapshot`** (models.py) is an append-only time series — one row per
  org per background-loop run, mirroring `PortalSnapshot`'s shape rather
  than a singleton cache, since the point is a queryable trend history.
  Built daily by `app._do_build_org_snapshots()` (rolls up the 3 quality
  caches grouped by `org_slug`, joined with `OrgsCache` dataset counts and
  `OrgClassification` categories) — wired into `_background_loop()` at
  startup + every `_ORG_SNAPSHOT_INTERVAL` (24h). `app._latest_org_snapshots()`
  returns every row sharing the most recent `computed_at` (one full batch),
  not each org's own latest row independently — avoids mixing a crashed
  partial run with a later complete one.
- **Routes**: `/api/org-analytics/categories` (peer-group leaderboard),
  `/<org_slug>/scorecard` (snapshot + portal avg + percentile),
  `/<org_slug>/peer-comparison` (vs. same-category orgs), `/<org_slug>/trend`
  (full history), plus superadmin-gated `/classifications` (list) and
  `POST`/`DELETE .../classifications/<org_slug>/override`. All gated behind
  a new `"org-analytics"` tab (`ALL_TABS`, `_TAB_ROUTE_RULES` in app.py).
  `organization_detail()` also gained a `quality_summary` block (category +
  latest snapshot), gated on `"quality"` tab access the same way
  `comms_summary` is gated on `"comms"` access.
- **Frontend**: a new sidebar tab (`#tab-org-analytics`) — org picker
  (reuses `org_search.js`'s shared typeahead), scorecard cards, a Chart.js
  grouped-bar comparison chart and per-check trend line chart, and a
  peer-group leaderboard table. The existing org detail panel
  (`openOrgPanel`/`renderOrgPanel`) gained a compact "Data Quality" section
  reading `quality_summary`, linking into the new tab via
  `openOrgAnalyticsFor()`.
- **The classification override table lives in the standalone admin panel
  (`admin_users.html`'s "Org Classifications" panel), not the main
  dashboard** — it was first built inline on the Organization Analytics
  tab, gated only by hiding it client-side from non-superadmins, but that
  doesn't match this app's convention (superadmin maintenance tooling —
  Mail Parser config, Contacts to Review — lives in `admin_users.html`, not
  the main dashboard) and was moved there the same session. Since that page
  is standalone (loads neither `app.js` nor its `TRANSLATIONS`), the
  category labels/column headers are duplicated into `admin_users.html`'s
  own i18n dict under an `admin.org_class_*` prefix rather than reusing
  `app.js`'s `org_analytics.*` keys.
- **`admin_users.html`'s `TAB_DEFS` list is hardcoded, not driven by the
  server's `ALL_TABS`** — easy to miss when adding a new tab. Missing an
  entry there means a superadmin can never actually grant a tab-restricted
  user access to it, even though the tab itself works fine for
  unrestricted users. Added an entry for `org-analytics` here; check this
  list too whenever a future tab is added.

Still open: the coverage/plurality benchmark (deferred, needs the user's
own definition of "expected" datasets per org first), and confirming the
live HRMS payload shape (see above).
