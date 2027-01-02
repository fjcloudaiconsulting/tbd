# Changelog

## [0.319.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.318.1...v0.319.0) (2027-01-02)


### Features

* **agent:** reconcile imported transactions and unbind recurring payments (TBD-670) ([#1339](https://github.com/fjcloudaiconsulting/tbd/issues/1339)) ([a63596e](https://github.com/fjcloudaiconsulting/tbd/commit/a63596e5d6dc4c4c39fae708441ebf8980b1877f))
* **agent:** review app statement uploads by preview ID (TBD-670) ([#1342](https://github.com/fjcloudaiconsulting/tbd/issues/1342)) ([ef44058](https://github.com/fjcloudaiconsulting/tbd/commit/ef44058bdaad4f6bad87e733769efb45b183458e))
* **agent:** the last transaction actions as agent tools (TBD-820) ([#1341](https://github.com/fjcloudaiconsulting/tbd/issues/1341)) ([c13eed5](https://github.com/fjcloudaiconsulting/tbd/commit/c13eed5ba350b1e9bbd18d4c6016e1d536ac25ac))


### Bug Fixes

* **agent:** cap statement confirmation expiry and limit sharing (TBD-670) ([#1346](https://github.com/fjcloudaiconsulting/tbd/issues/1346)) ([d138792](https://github.com/fjcloudaiconsulting/tbd/commit/d138792788713c89ae008e9fd31d5e727715fb78))
* **recurring:** stop a 500 when a series is edited while it generates transactions (TBD-926) ([#1323](https://github.com/fjcloudaiconsulting/tbd/issues/1323)) ([cb9fb76](https://github.com/fjcloudaiconsulting/tbd/commit/cb9fb7674d103f1550457f0bbbe127032b17dc65))

## [0.318.1](https://github.com/fjcloudaiconsulting/tbd/compare/v0.318.0...v0.318.1) (2027-01-01)


### Bug Fixes

* **agent:** show every budget and forecast suggestion before confirmation (TBD-910) ([#1314](https://github.com/fjcloudaiconsulting/tbd/issues/1314)) ([db7f6f7](https://github.com/fjcloudaiconsulting/tbd/commit/db7f6f7617691572902ed82cfa7fbd033f4d5aa4))
* **auth:** check the captcha before the first database read at sign-up (TBD-355) ([#1320](https://github.com/fjcloudaiconsulting/tbd/issues/1320)) ([888866b](https://github.com/fjcloudaiconsulting/tbd/commit/888866b74b657353770751fcab1d70bbbf8a290e))
* **ci:** use a random step output delimiter in the branch protection probe (TBD-480) ([#1330](https://github.com/fjcloudaiconsulting/tbd/issues/1330)) ([9e48bf5](https://github.com/fjcloudaiconsulting/tbd/commit/9e48bf507d273ba1545fa9c64f29e0facafaf215))
* **dashboard:** delete the legacy dashboard and refresh the forecast on every page (TBD-341) ([#1328](https://github.com/fjcloudaiconsulting/tbd/issues/1328)) ([6b25b24](https://github.com/fjcloudaiconsulting/tbd/commit/6b25b249ae90926d5a5739440b1eac206216a1d3))
* **dashboard:** show both sides of pending and the payments an account funds (TBD-944) ([#1326](https://github.com/fjcloudaiconsulting/tbd/issues/1326)) ([7dd9011](https://github.com/fjcloudaiconsulting/tbd/commit/7dd9011bea9b4875c4518c73d4b341327267ff61))
* **frontend:** drop a rejected request on every page load, found by a new browser smoke test (TBD-359) ([#1321](https://github.com/fjcloudaiconsulting/tbd/issues/1321)) ([0755319](https://github.com/fjcloudaiconsulting/tbd/commit/075531914005683b2dd87901b8bda01480b2dbb7))
* **import:** require the idempotency key on import confirm (TBD-752) ([#1327](https://github.com/fjcloudaiconsulting/tbd/issues/1327)) ([de3195d](https://github.com/fjcloudaiconsulting/tbd/commit/de3195d51ad17c63f8666b96b0cc0ace29c4b3d0))
* **orgs:** keep the last owner when two member changes run at once (TBD-916) ([#1309](https://github.com/fjcloudaiconsulting/tbd/issues/1309)) ([9bec572](https://github.com/fjcloudaiconsulting/tbd/commit/9bec5720cc0293c5ff256c817b3127307025d57e))
* **plans:** a moved or card-paid purchase keeps its plan's Budgets (TBD-906) ([#1307](https://github.com/fjcloudaiconsulting/tbd/issues/1307)) ([542a605](https://github.com/fjcloudaiconsulting/tbd/commit/542a6055a9d92914fc71b5eb812e4444acc1597a))
* **plans:** count a salary once when it only just became recurring (TBD-931) ([#1311](https://github.com/fjcloudaiconsulting/tbd/issues/1311)) ([e8864ec](https://github.com/fjcloudaiconsulting/tbd/commit/e8864ec1da547965c7d2c6117534d02df59fb716))
* **plans:** count pending card purchases once in the monthly budget (TBD-913) ([#1313](https://github.com/fjcloudaiconsulting/tbd/issues/1313)) ([804e062](https://github.com/fjcloudaiconsulting/tbd/commit/804e0628181e0ea7358b2d9e80efce8cd01b75f9))
* **plans:** keep a household bill that a switched-off goal is linked to (TBD-921) ([#1322](https://github.com/fjcloudaiconsulting/tbd/issues/1322)) ([83580e2](https://github.com/fjcloudaiconsulting/tbd/commit/83580e2229199e6514fd7f511756ae7442c99f56))
* **recurring:** leave older payments pending when auto-settle is turned on (TBD-512) ([#1308](https://github.com/fjcloudaiconsulting/tbd/issues/1308)) ([f948253](https://github.com/fjcloudaiconsulting/tbd/commit/f948253a21083ea20d305ea9a98bb6a0f11cb71f))
* **recurring:** settle auto-settle payments on their due date (TBD-927) ([#1318](https://github.com/fjcloudaiconsulting/tbd/issues/1318)) ([d380b57](https://github.com/fjcloudaiconsulting/tbd/commit/d380b57b50d50cebf2d9e62e48f1ff38d0f4c2e2))
* **spending:** count card purchases once settled, other accounts on the expense date (TBD-942) ([#1325](https://github.com/fjcloudaiconsulting/tbd/issues/1325)) ([71866bd](https://github.com/fjcloudaiconsulting/tbd/commit/71866bd7cf3ca1ad8beb018288011a8ebdcf10f5))
* **tags:** refuse tags on a manual balance adjustment (TBD-490) ([#1334](https://github.com/fjcloudaiconsulting/tbd/issues/1334)) ([6e8f2a6](https://github.com/fjcloudaiconsulting/tbd/commit/6e8f2a6fae636a379fd3719eee2f5bb86e77f161))

## [0.318.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.317.0...v0.318.0) (2026-12-30)


### Features

* **plans:** answer whether a plan fits, on the Plans screen (TBD-907) ([#1305](https://github.com/fjcloudaiconsulting/tbd/issues/1305)) ([69a9ace](https://github.com/fjcloudaiconsulting/tbd/commit/69a9aceb3e787b5999f928b520a8977df2d1b87e))
* **plans:** work out when a plan's purchases can be paid (TBD-888) ([#1301](https://github.com/fjcloudaiconsulting/tbd/issues/1301)) ([b71cb8f](https://github.com/fjcloudaiconsulting/tbd/commit/b71cb8fe0f42313e6677069b6ca6f5bdd98455dd))


### Bug Fixes

* **admin:** report org_settings under its real table name (TBD-354) ([#1298](https://github.com/fjcloudaiconsulting/tbd/issues/1298)) ([68c124b](https://github.com/fjcloudaiconsulting/tbd/commit/68c124b8ebaf596ad95273a202ef1ec2bdd056c4))
* **billing:** limit the dates of a new billing period (TBD-335) ([#1306](https://github.com/fjcloudaiconsulting/tbd/issues/1306)) ([9404f78](https://github.com/fjcloudaiconsulting/tbd/commit/9404f789b7836139f6f3ed1155cb3f70bd32f7ab))
* **budgets:** count pending card purchases as spent (TBD-860) ([#1296](https://github.com/fjcloudaiconsulting/tbd/issues/1296)) ([21229d4](https://github.com/fjcloudaiconsulting/tbd/commit/21229d40e63f87908340a72209cb4887ea94a80e))
* **budgets:** require a finalized forecast before creating budgets (TBD-901) ([#1299](https://github.com/fjcloudaiconsulting/tbd/issues/1299)) ([efd4b5e](https://github.com/fjcloudaiconsulting/tbd/commit/efd4b5e85fc7d84b4d9ee1257be881602627765c))
* **budgets:** save to the period a budget suggestion offers (TBD-919) ([#1303](https://github.com/fjcloudaiconsulting/tbd/issues/1303)) ([067da24](https://github.com/fjcloudaiconsulting/tbd/commit/067da2492070209c5a3d4a406d3d647877721e50))
* **forecast:** stop projecting a card statement that was already paid (TBD-904) ([#1295](https://github.com/fjcloudaiconsulting/tbd/issues/1295)) ([1005d36](https://github.com/fjcloudaiconsulting/tbd/commit/1005d366355bf1bb4fd6f6dbaf24a559fbf91a33))
* **notifications:** email org admins after the response (TBD-331) ([#1297](https://github.com/fjcloudaiconsulting/tbd/issues/1297)) ([f76a455](https://github.com/fjcloudaiconsulting/tbd/commit/f76a455df391bb56d366078ba695661f255c033f))
* **orgs:** audit member removal and invitation revocation (TBD-375) ([#1302](https://github.com/fjcloudaiconsulting/tbd/issues/1302)) ([e67f626](https://github.com/fjcloudaiconsulting/tbd/commit/e67f62621b2188f5bbfaec3561edef9c00964993))
* **transactions:** edit settlement dates without moving card spending between budgets (TBD-859) ([#1304](https://github.com/fjcloudaiconsulting/tbd/issues/1304)) ([ac67729](https://github.com/fjcloudaiconsulting/tbd/commit/ac677293ff5087945ade9cadbca5d61e515e2f6e))

## [0.317.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.316.0...v0.317.0) (2026-12-29)


### Features

* **agent:** read plan goals and actual progress (TBD-876) ([#1260](https://github.com/fjcloudaiconsulting/tbd/issues/1260)) ([477f5da](https://github.com/fjcloudaiconsulting/tbd/commit/477f5da22698d13f78cb86d10e0302c1b4215b8b))
* **agent:** read the figures a budget or forecast suggestion starts from (TBD-880) ([#1268](https://github.com/fjcloudaiconsulting/tbd/issues/1268)) ([22d9471](https://github.com/fjcloudaiconsulting/tbd/commit/22d947177e8dc756de59b9eead01ab14e3998dfc))
* **ai:** suggest budgets for the open or next period (TBD-882) ([#1269](https://github.com/fjcloudaiconsulting/tbd/issues/1269)) ([f76303c](https://github.com/fjcloudaiconsulting/tbd/commit/f76303c0bbb1dcaafa933835698a4635126f1bf4))
* **ai:** suggest forecast plan items for the open or next period (TBD-884) ([#1270](https://github.com/fjcloudaiconsulting/tbd/issues/1270)) ([744d4b4](https://github.com/fjcloudaiconsulting/tbd/commit/744d4b47ea25b9e202a705a12b25b04e8359ec5e))
* **budgets:** suggest budgets with an optional AI instruction (TBD-883) ([#1271](https://github.com/fjcloudaiconsulting/tbd/issues/1271)) ([54f27a2](https://github.com/fjcloudaiconsulting/tbd/commit/54f27a2886966498e368b0a93bdb6b99ffd8769e))
* **forecast:** suggest plan amounts with an optional AI instruction (TBD-885) ([#1272](https://github.com/fjcloudaiconsulting/tbd/issues/1272)) ([9ba1aac](https://github.com/fjcloudaiconsulting/tbd/commit/9ba1aacddff74bba6fe16d36f4e967c790d21d2a))


### Bug Fixes

* **ai:** apply forecast adjustments only to what is not spent yet (TBD-570) ([#1283](https://github.com/fjcloudaiconsulting/tbd/issues/1283)) ([924798a](https://github.com/fjcloudaiconsulting/tbd/commit/924798adb037ecf3f8adabc426452f158a1f8501))
* **dashboard:** say when a projected payment is past due (TBD-307) ([#1281](https://github.com/fjcloudaiconsulting/tbd/issues/1281)) ([6fce748](https://github.com/fjcloudaiconsulting/tbd/commit/6fce74816a1f191869087adf67a6b485dd4ec17f))
* **dashboard:** tell same-named subcategories apart in the forecast chart and filter badge (TBD-326) ([#1287](https://github.com/fjcloudaiconsulting/tbd/issues/1287)) ([8468fa6](https://github.com/fjcloudaiconsulting/tbd/commit/8468fa6a09fd14d997d582b9bdc503f3c85feb43))
* **forecast-plans:** answer 409 when another save adds the same item (TBD-892) ([#1282](https://github.com/fjcloudaiconsulting/tbd/issues/1282)) ([1a579c1](https://github.com/fjcloudaiconsulting/tbd/commit/1a579c1c4356a35077589644220f25c5513ce523))
* **forecast-plans:** plan a started plan at its budget's amount (TBD-899, TBD-900) ([#1294](https://github.com/fjcloudaiconsulting/tbd/issues/1294)) ([ee2f092](https://github.com/fjcloudaiconsulting/tbd/commit/ee2f0928091cd94873bb0a955a57aea11e19ce9c))
* **frontend:** compute default dates in local time (TBD-314) ([#1286](https://github.com/fjcloudaiconsulting/tbd/issues/1286)) ([51148c1](https://github.com/fjcloudaiconsulting/tbd/commit/51148c12565f479f5fd10da3565c8523a2c0ef90))
* **logging:** keep concrete paths out of logs and make dynamic log fields safe (TBD-848) ([#1285](https://github.com/fjcloudaiconsulting/tbd/issues/1285)) ([5c96172](https://github.com/fjcloudaiconsulting/tbd/commit/5c961722db646d7a698c18fc0641b5c129a90550))
* **org:** remove plans when an organization's data is reset (TBD-902) ([#1293](https://github.com/fjcloudaiconsulting/tbd/issues/1293)) ([bfe28d2](https://github.com/fjcloudaiconsulting/tbd/commit/bfe28d2edc185015d3d4b3a30bf9d3438cea6fcb))

## [0.316.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.315.5...v0.316.0) (2026-12-27)


### Features

* **agent:** batch create and bulk update as agent tools (TBD-671) ([#1252](https://github.com/fjcloudaiconsulting/tbd/issues/1252)) ([3d89210](https://github.com/fjcloudaiconsulting/tbd/commit/3d89210a976594c0c463b07f7d442f43586f4aee))
* **agent:** read the plan projection the Plans screens draw (TBD-875) ([#1261](https://github.com/fjcloudaiconsulting/tbd/issues/1261)) ([0b0dbd3](https://github.com/fjcloudaiconsulting/tbd/commit/0b0dbd39da8125643f930ad7470f459b3ddffbd2))
* **budgets:** bulk-create budgets and guard plan item saves (TBD-881) ([#1274](https://github.com/fjcloudaiconsulting/tbd/issues/1274)) ([5a4093b](https://github.com/fjcloudaiconsulting/tbd/commit/5a4093b61fdc643d908fe68c9b52d145cdadeca3))
* **plans:** compare plans on the new projection and rewrite the plans help (TBD-871) ([#1258](https://github.com/fjcloudaiconsulting/tbd/issues/1258)) ([97e416d](https://github.com/fjcloudaiconsulting/tbd/commit/97e416d57ae8f8ceb3c620734df84751b6f175a3))
* **plans:** create a plan without the legacy scenario fields (TBD-869) ([#1255](https://github.com/fjcloudaiconsulting/tbd/issues/1255)) ([39c8a15](https://github.com/fjcloudaiconsulting/tbd/commit/39c8a152cb2e9c8ebc5ca5bc297209c0c0487c59))
* **plans:** edit shared drafts and confirm lifecycle changes (TBD-603) ([#1257](https://github.com/fjcloudaiconsulting/tbd/issues/1257)) ([df414e4](https://github.com/fjcloudaiconsulting/tbd/commit/df414e458de3e980e595c7e6c229bd988792d952))
* **plans:** projection panel with the yearly consequence and the long view (TBD-870) ([#1256](https://github.com/fjcloudaiconsulting/tbd/issues/1256)) ([e65a861](https://github.com/fjcloudaiconsulting/tbd/commit/e65a86117055fc842936a6adb121886d8f0ab919))


### Bug Fixes

* **auth:** match Google sign-in on Google's stable account id (TBD-778) ([#1262](https://github.com/fjcloudaiconsulting/tbd/issues/1262)) ([3704340](https://github.com/fjcloudaiconsulting/tbd/commit/3704340507728e96738162b404db606294bf335f))
* **deps:** patch es-toolkit and semver in the frontend lockfile (TBD-865) ([#1249](https://github.com/fjcloudaiconsulting/tbd/issues/1249)) ([9035ed8](https://github.com/fjcloudaiconsulting/tbd/commit/9035ed863d007bd2709f7f0b9930dfaa2b1b0da1))
* **import:** settle a pending hand entry when a bank row is matched to it (TBD-861) ([#1265](https://github.com/fjcloudaiconsulting/tbd/issues/1265)) ([5493bbc](https://github.com/fjcloudaiconsulting/tbd/commit/5493bbc875369c0871510408baf84e9c33f7f57b))
* **plans:** count a payment entered by hand once in the lifetime view ([624da34](https://github.com/fjcloudaiconsulting/tbd/commit/624da34d381a507ec6c99add58f9d4fe7a3f7925))
* **plans:** do not call every month planned when some fall short (TBD-874) ([#1259](https://github.com/fjcloudaiconsulting/tbd/issues/1259)) ([fd01ec8](https://github.com/fjcloudaiconsulting/tbd/commit/fd01ec8652f391f5e5220841287b4b2f23e5bf46))
* **plans:** explain when starting a plan creates a budget (TBD-879) ([#1267](https://github.com/fjcloudaiconsulting/tbd/issues/1267)) ([c40ad03](https://github.com/fjcloudaiconsulting/tbd/commit/c40ad034c420b06070318db662e7b1609ea4aa68))
* **plans:** help copy names what starting a shared plan changes (TBD-878) ([#1263](https://github.com/fjcloudaiconsulting/tbd/issues/1263)) ([adb943e](https://github.com/fjcloudaiconsulting/tbd/commit/adb943e0e80fce61983c025de1e4530b9f72686f))
* **plans:** include later one-off payments in the lifetime view ([624da34](https://github.com/fjcloudaiconsulting/tbd/commit/624da34d381a507ec6c99add58f9d4fe7a3f7925))
* **plans:** say the projection counts only recurring items and pending payments (TBD-896) ([#1279](https://github.com/fjcloudaiconsulting/tbd/issues/1279)) ([f2e1a0e](https://github.com/fjcloudaiconsulting/tbd/commit/f2e1a0ecbdf30fa244d83e304194f989d00e31e4))
* **plans:** scope the llms.txt no-touch claim to previews and private simulations (TBD-890) ([#1273](https://github.com/fjcloudaiconsulting/tbd/issues/1273)) ([733681a](https://github.com/fjcloudaiconsulting/tbd/commit/733681ade68db78d096aa22571b138daec0cfc98))
* **plans:** start deferred loans in their first due month ([624da34](https://github.com/fjcloudaiconsulting/tbd/commit/624da34d381a507ec6c99add58f9d4fe7a3f7925))
* **plans:** stop charging a started plan's payments twice in the projection (TBD-886) ([#1266](https://github.com/fjcloudaiconsulting/tbd/issues/1266)) ([022bc76](https://github.com/fjcloudaiconsulting/tbd/commit/022bc7658907e0f094f8c15e0d4cd8cf373a3c90))
* **plans:** stop charging entered loan transfers at payoff ([624da34](https://github.com/fjcloudaiconsulting/tbd/commit/624da34d381a507ec6c99add58f9d4fe7a3f7925))

## [0.315.5](https://github.com/fjcloudaiconsulting/tbd/compare/v0.315.4...v0.315.5) (2026-12-26)


### Bug Fixes

* **accounts:** leave later months out of the pending total (TBD-864) ([#1245](https://github.com/fjcloudaiconsulting/tbd/issues/1245)) ([50abf84](https://github.com/fjcloudaiconsulting/tbd/commit/50abf84e898c65342663ef2f6e1effff7a45b091))
* **brand:** serve a legacy favicon on both hosts (TBD-200) ([#1247](https://github.com/fjcloudaiconsulting/tbd/issues/1247)) ([0c0a40d](https://github.com/fjcloudaiconsulting/tbd/commit/0c0a40dcb44f249edf370a24f30df0df5fea192f))
* **budgets:** stop listing budgets from creating a billing period (TBD-844) ([#1246](https://github.com/fjcloudaiconsulting/tbd/issues/1246)) ([a1cc7db](https://github.com/fjcloudaiconsulting/tbd/commit/a1cc7dbafaaf0c4b185d3aba98529d531cff450d))
* **forecast:** stop dashboard and forecast reads from creating a billing period (TBD-843) ([#1227](https://github.com/fjcloudaiconsulting/tbd/issues/1227)) ([1bf3ae2](https://github.com/fjcloudaiconsulting/tbd/commit/1bf3ae2d323d593d4a50202c2572340b76b0ffa8))
* **reports:** keep offsetting net amounts in bar charts (TBD-857) ([#1239](https://github.com/fjcloudaiconsulting/tbd/issues/1239)) ([28edd72](https://github.com/fjcloudaiconsulting/tbd/commit/28edd729ebcf6a5c2b1c47be175d2d2f01e498c7))
* **reports:** say when a bar break-down leaves groups out (TBD-487) ([#1238](https://github.com/fjcloudaiconsulting/tbd/issues/1238)) ([c5f1d13](https://github.com/fjcloudaiconsulting/tbd/commit/c5f1d13599163308986e0de6e01b745db1eb2ad3))
* **transactions:** settle card purchases on their own date (TBD-858) ([#1242](https://github.com/fjcloudaiconsulting/tbd/issues/1242)) ([774201e](https://github.com/fjcloudaiconsulting/tbd/commit/774201eb746e0ebd0b9d948fe26a30065939e626))

## [0.315.4](https://github.com/fjcloudaiconsulting/tbd/compare/v0.315.3...v0.315.4) (2026-12-23)


### Bug Fixes

* **auth:** record username changes in the audit log (TBD-476) ([#1234](https://github.com/fjcloudaiconsulting/tbd/issues/1234)) ([04424b1](https://github.com/fjcloudaiconsulting/tbd/commit/04424b1a7a56486cf8d70ab9f5e65b6cb166c778))
* **billing:** close a period from a single clock read (TBD-845) ([#1228](https://github.com/fjcloudaiconsulting/tbd/issues/1228)) ([6dd0d56](https://github.com/fjcloudaiconsulting/tbd/commit/6dd0d561f7dff21deb128f7a763d5b5ab5359740))
* **reports:** honour sort on the net worth source (TBD-485) ([#1235](https://github.com/fjcloudaiconsulting/tbd/issues/1235)) ([63c201f](https://github.com/fjcloudaiconsulting/tbd/commit/63c201f959c2b9dc297447bee97df8521860fd01))
* **scheduler:** send job emails after the database session closes (TBD-454) ([#1231](https://github.com/fjcloudaiconsulting/tbd/issues/1231)) ([a427e89](https://github.com/fjcloudaiconsulting/tbd/commit/a427e89fab1c31d20d7f5ccf984de645f1571ef9))

## [0.315.3](https://github.com/fjcloudaiconsulting/tbd/compare/v0.315.2...v0.315.3) (2026-12-21)


### Bug Fixes

* **logs:** remove actor email addresses from router logs (TBD-847) ([#1219](https://github.com/fjcloudaiconsulting/tbd/issues/1219)) ([a9fbc13](https://github.com/fjcloudaiconsulting/tbd/commit/a9fbc13c925cf8217564853a19e6a1b7bdb21e89))
* **logs:** remove recipient addresses from email service logs (TBD-846) ([#1218](https://github.com/fjcloudaiconsulting/tbd/issues/1218)) ([4fa3686](https://github.com/fjcloudaiconsulting/tbd/commit/4fa36867573cc02970bc03d7ad9af2c91d1f332e))

## [0.315.2](https://github.com/fjcloudaiconsulting/tbd/compare/v0.315.1...v0.315.2) (2026-12-19)


### Bug Fixes

* **email:** keep exception text out of batch send reasons (TBD-825) ([#1202](https://github.com/fjcloudaiconsulting/tbd/issues/1202)) ([fcf5bb4](https://github.com/fjcloudaiconsulting/tbd/commit/fcf5bb45310618c7bb652eff315fd43647186292))
* **frontend:** scope promoteWithCount queries to the named render tree (TBD-313) ([#1209](https://github.com/fjcloudaiconsulting/tbd/issues/1209)) ([149eb88](https://github.com/fjcloudaiconsulting/tbd/commit/149eb8801e2f2db8cf3833cbaae970745b94a443))
* **logs:** report the deadlock behind a lost savepoint (TBD-819) ([#1205](https://github.com/fjcloudaiconsulting/tbd/issues/1205)) ([be30565](https://github.com/fjcloudaiconsulting/tbd/commit/be30565e21ea5ce8ec3e5c7786e36ef8ff8b79a6))
* **reconcile:** refuse EDITED/MATCHED self-transitions instead of discarding the payload (TBD-408) ([#1212](https://github.com/fjcloudaiconsulting/tbd/issues/1212)) ([0fe6207](https://github.com/fjcloudaiconsulting/tbd/commit/0fe6207877383e49b34bb327d538f1ddd5d924d4))
* **recurring:** refuse moving a just-promoted row earlier (TBD-806) ([#1204](https://github.com/fjcloudaiconsulting/tbd/issues/1204)) ([20e5459](https://github.com/fjcloudaiconsulting/tbd/commit/20e54590a2f9f39ec596f9e58b9ebac7df517958))
* **seo:** app-host sitemap lists only /register; drop robots host (TBD-596) ([#1201](https://github.com/fjcloudaiconsulting/tbd/issues/1201)) ([9b1ae4d](https://github.com/fjcloudaiconsulting/tbd/commit/9b1ae4dd4085bd9b3615431430c524b933874cc4))

## [0.315.1](https://github.com/fjcloudaiconsulting/tbd/compare/v0.315.0...v0.315.1) (2026-12-08)


### Bug Fixes

* **audit:** scrub exception messages from stored scheduler failure rows (TBD-822) ([#1169](https://github.com/fjcloudaiconsulting/tbd/issues/1169)) ([2d12a28](https://github.com/fjcloudaiconsulting/tbd/commit/2d12a287b168d85c1e7f1f4e700bf558568f9a1d))
* **auth:** register is first-user setup only, with a bootstrap token (TBD-654, INF-05) ([#1095](https://github.com/fjcloudaiconsulting/tbd/issues/1095)) ([9d778b1](https://github.com/fjcloudaiconsulting/tbd/commit/9d778b17bf410fba76f5c7655ad7d2e8e8b1dc12))
* **deps:** npm non-major updates with Vitest compat fix (TBD-837) ([#1195](https://github.com/fjcloudaiconsulting/tbd/issues/1195)) ([593409e](https://github.com/fjcloudaiconsulting/tbd/commit/593409eafeccda09272a618b5460b03fecfeb0d4))
* **deps:** patch cross-spawn and minimatch in the frontend lockfile (TBD-831) ([#1178](https://github.com/fjcloudaiconsulting/tbd/issues/1178)) ([e1925a7](https://github.com/fjcloudaiconsulting/tbd/commit/e1925a79fa33e61fe4c0c5a107e3b77bf5199101))
* **frontend:** page prop types for the webpack build (TBD-832) ([#1191](https://github.com/fjcloudaiconsulting/tbd/issues/1191)) ([400b908](https://github.com/fjcloudaiconsulting/tbd/commit/400b908f384dd5115640817573c6f730e935f927))

## [0.315.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.314.0...v0.315.0) (2026-11-26)


### Features

* **agent:** pair and unpair transactions as agent tools (TBD-820) ([#1172](https://github.com/fjcloudaiconsulting/tbd/issues/1172)) ([345d72b](https://github.com/fjcloudaiconsulting/tbd/commit/345d72bb0e8d4595a1c37651286f6fd1641aad02))
* **agent:** tag routes as agent tools (TBD-820) ([#1166](https://github.com/fjcloudaiconsulting/tbd/issues/1166)) ([9b826c4](https://github.com/fjcloudaiconsulting/tbd/commit/9b826c47b380eb5b1b3341dc2447577be1fb3238))


### Bug Fixes

* **audit:** store an error summary, not the exception message, when org delete or reset fails (TBD-823) ([#1168](https://github.com/fjcloudaiconsulting/tbd/issues/1168)) ([9ae0fec](https://github.com/fjcloudaiconsulting/tbd/commit/9ae0fec6ed75fd85eeeed15f4be7db6a3d081024))
* **deps:** clear the open Dependabot alerts and enable Renovate security PRs (TBD-809) ([#1171](https://github.com/fjcloudaiconsulting/tbd/issues/1171)) ([3acdb00](https://github.com/fjcloudaiconsulting/tbd/commit/3acdb00751125f74426348c6c12779707507d7ab))
* **scheduler:** store the failed job's exception class, not its message (TBD-815) ([#1165](https://github.com/fjcloudaiconsulting/tbd/issues/1165)) ([da96888](https://github.com/fjcloudaiconsulting/tbd/commit/da968882e6f87a99282013e5dc3dd093466c2e68))
* **security:** fail-safe APP_ENV default, refuse dev DB password and test captcha in production (INF-04, INF-05) ([#1096](https://github.com/fjcloudaiconsulting/tbd/issues/1096)) ([a76290b](https://github.com/fjcloudaiconsulting/tbd/commit/a76290b1e68e0502c52c3870fb203f51a3e8c4ba))
* **security:** harden production config, dev compose, org export and apex deploy ([#1007](https://github.com/fjcloudaiconsulting/tbd/issues/1007)) ([f54d37d](https://github.com/fjcloudaiconsulting/tbd/commit/f54d37dadc8c22d6650dd98cf454464121083821))
* **security:** pin reusable workflows, split apex deploy, per-run smoke secrets (INF-06, INF-07) ([#1089](https://github.com/fjcloudaiconsulting/tbd/issues/1089)) ([2155bd5](https://github.com/fjcloudaiconsulting/tbd/commit/2155bd52c4a65e482a503746e61f8c38623d08e3))

## [0.314.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.313.0...v0.314.0) (2026-11-21)


### Features

* **import:** choose and undo the recurring occurrence a bank row settles (TBD-755) ([#1159](https://github.com/fjcloudaiconsulting/tbd/issues/1159)) ([566ace6](https://github.com/fjcloudaiconsulting/tbd/commit/566ace61ac347582fd7dd040036c44a2f5ad97cd))


### Bug Fixes

* **test:** force the bind-vs-generation interleaving in the MySQL fence (TBD-818) ([#1160](https://github.com/fjcloudaiconsulting/tbd/issues/1160)) ([f6902b3](https://github.com/fjcloudaiconsulting/tbd/commit/f6902b3239ee8e8d46f2c157e268dced3ccc29f3))

## [0.313.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.312.1...v0.313.0) (2026-11-21)


### Features

* **agent:** plan goal create and edit on a started plan with confirm=true (TBD-604) ([#1154](https://github.com/fjcloudaiconsulting/tbd/issues/1154)) ([94d6778](https://github.com/fjcloudaiconsulting/tbd/commit/94d6778f889e8465087e3323274045df1dda4cf2))
* **agent:** plans_start starts a draft plan, every step disclosed (TBD-604) ([#1155](https://github.com/fjcloudaiconsulting/tbd/issues/1155)) ([24a1112](https://github.com/fjcloudaiconsulting/tbd/commit/24a11129a5870f109211b854f02ebf02f71436ca))

## [0.312.1](https://github.com/fjcloudaiconsulting/tbd/compare/v0.312.0...v0.312.1) (2026-11-19)


### Bug Fixes

* **deps:** land the open Renovate updates (TBD-812) ([#1152](https://github.com/fjcloudaiconsulting/tbd/issues/1152)) ([2d77831](https://github.com/fjcloudaiconsulting/tbd/commit/2d778319995dfd539375f994763b7898b2248ffb))

## [0.312.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.311.0...v0.312.0) (2026-11-17)


### Features

* **agent:** scenarios_update edits a started plan with confirm=true (TBD-604) ([#1148](https://github.com/fjcloudaiconsulting/tbd/issues/1148)) ([3738f60](https://github.com/fjcloudaiconsulting/tbd/commit/3738f6030126bae6a2ea16d6cba29edcc8b81b3a))

## [0.311.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.310.0...v0.311.0) (2026-11-17)


### Features

* **agent:** plans_finish tool, and scenarios_delete winds down a started plan (TBD-604) ([#1146](https://github.com/fjcloudaiconsulting/tbd/issues/1146)) ([fb52aed](https://github.com/fjcloudaiconsulting/tbd/commit/fb52aedbb61898467a5801bf5d6db966550fb593))

## [0.310.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.309.1...v0.310.0) (2026-11-15)


### Features

* **import:** bind an imported bank row to the recurring occurrence it settles (TBD-755) ([#1139](https://github.com/fjcloudaiconsulting/tbd/issues/1139)) ([55be357](https://github.com/fjcloudaiconsulting/tbd/commit/55be357f12f25398235fbbd0c738012b72058c48))


### Bug Fixes

* **reconcile:** settle a recurring occurrence when a bank row is matched to it (TBD-755) ([#1137](https://github.com/fjcloudaiconsulting/tbd/issues/1137)) ([a80b57d](https://github.com/fjcloudaiconsulting/tbd/commit/a80b57de1c9e732ed1361cf1d1fd11c73f8612ca))

## [0.309.1](https://github.com/fjcloudaiconsulting/tbd/compare/v0.309.0...v0.309.1) (2026-11-11)


### Bug Fixes

* **forecast:** key and guard forecast currencies on the canonical code (TBD-801) ([#1135](https://github.com/fjcloudaiconsulting/tbd/issues/1135)) ([81953ef](https://github.com/fjcloudaiconsulting/tbd/commit/81953ef0b4e62778b916237928f1adaa1fd3dcb6))
* **plans:** harden the lifecycle lock and the Budget rollover, word the past-date refusal for the plan (TBD-803) ([#1136](https://github.com/fjcloudaiconsulting/tbd/issues/1136)) ([6cb5c4e](https://github.com/fjcloudaiconsulting/tbd/commit/6cb5c4e56818f59b5ba146789421c9461684f563))
* **plans:** size plan Budgets to their spend goals and stop the rollover without Plans (TBD-802) ([#1133](https://github.com/fjcloudaiconsulting/tbd/issues/1133)) ([f5b527d](https://github.com/fjcloudaiconsulting/tbd/commit/f5b527d66a0e7a0d2326656730a85223e97d9585))

## [0.309.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.308.0...v0.309.0) (2026-11-08)


### Features

* **plans:** Plans needs the paid plans entitlement as well as its switch (TBD-564) ([#1109](https://github.com/fjcloudaiconsulting/tbd/issues/1109)) ([173c2b7](https://github.com/fjcloudaiconsulting/tbd/commit/173c2b7586b5c3de18d7a743133d469e380ffa9d))


### Bug Fixes

* **a11y:** keep the closed mobile drawer out of the tab order (TBD-536) ([#1119](https://github.com/fjcloudaiconsulting/tbd/issues/1119)) ([bc728f3](https://github.com/fjcloudaiconsulting/tbd/commit/bc728f34e78d31c76f62409817c47e8634e91077))
* **accounts:** lock the org before the one-currency check so concurrent first accounts don't deadlock (TBD-508) ([#1118](https://github.com/fjcloudaiconsulting/tbd/issues/1118)) ([efed703](https://github.com/fjcloudaiconsulting/tbd/commit/efed7036d3aa7769645cbaf45fc50b77ec534020))
* **admin:** dispatch the superadmin-target refusal on its code, not its message (TBD-374) ([#1125](https://github.com/fjcloudaiconsulting/tbd/issues/1125)) ([53f5a8e](https://github.com/fjcloudaiconsulting/tbd/commit/53f5a8eeda8f848a6f6a3c47c1675fcded2c10ab))
* **auth:** clear the SWR cache when the signed-in user leaves or changes (TBD-620) ([#1114](https://github.com/fjcloudaiconsulting/tbd/issues/1114)) ([6323e8a](https://github.com/fjcloudaiconsulting/tbd/commit/6323e8a63b5fcac6a78ec86d6560c11744ac6be2))
* **auth:** keep restoring the session through a backend restart (TBD-625) ([#1113](https://github.com/fjcloudaiconsulting/tbd/issues/1113)) ([5f9f0cc](https://github.com/fjcloudaiconsulting/tbd/commit/5f9f0ccea32efb7cb5de3f716df796ee303ddef9))
* **broadcasts:** refuse to resume a completed broadcast (TBD-348) ([#1122](https://github.com/fjcloudaiconsulting/tbd/issues/1122)) ([4924d77](https://github.com/fjcloudaiconsulting/tbd/commit/4924d776a185efff816bfff89f7b45ed3c1920d6))
* **dashboard:** roll the spending donut up to main categories so it agrees with Budget Progress (TBD-339) ([#1129](https://github.com/fjcloudaiconsulting/tbd/issues/1129)) ([2e635cd](https://github.com/fjcloudaiconsulting/tbd/commit/2e635cde182402645de89000753069d23b3e3161))
* **demo:** seed opening balances that satisfy the balance invariant (TBD-597) ([#1116](https://github.com/fjcloudaiconsulting/tbd/issues/1116)) ([2edfd5a](https://github.com/fjcloudaiconsulting/tbd/commit/2edfd5a23b004b5895f4f290c8bf2c8ba38b70c0))
* **dev:** clear the dev mounts in the local prod rehearsal with !reset (TBD-799) ([#1130](https://github.com/fjcloudaiconsulting/tbd/issues/1130)) ([aa44e2c](https://github.com/fjcloudaiconsulting/tbd/commit/aa44e2ceb7300ef3603271489741e2a2ca939ff4))
* **dev:** mount the checkout at /repo so the full backend suite passes in the dev container (TBD-612) ([#1124](https://github.com/fjcloudaiconsulting/tbd/issues/1124)) ([58b22e7](https://github.com/fjcloudaiconsulting/tbd/commit/58b22e7ca5353adbed134f6cd94e4f32431bf1cb))
* **forecast:** stop a two-month-grace card paying a real payment twice (TBD-797) ([#1128](https://github.com/fjcloudaiconsulting/tbd/issues/1128)) ([62d918b](https://github.com/fjcloudaiconsulting/tbd/commit/62d918bbddbf3f69b7806844e835a4a73e3db01f))
* **plans:** add card-charged plan spend back when its card payment leaves the pool (TBD-793) ([#1115](https://github.com/fjcloudaiconsulting/tbd/issues/1115)) ([85871e9](https://github.com/fjcloudaiconsulting/tbd/commit/85871e90038f407d30d5dada02d0439a8d1558c8))
* **reports:** compare a whole-month window against the whole previous months (TBD-488) ([#1127](https://github.com/fjcloudaiconsulting/tbd/issues/1127)) ([9e321e3](https://github.com/fjcloudaiconsulting/tbd/commit/9e321e310472f79d2050ba232028dfcae2ba5e2a))
* **reports:** fold currency case in the accounts, recurring and net-worth sources (TBD-550) ([#1117](https://github.com/fjcloudaiconsulting/tbd/issues/1117)) ([c39f3f0](https://github.com/fjcloudaiconsulting/tbd/commit/c39f3f0981ae9ed3142b2df67c397d951acf07c3))
* **scripts:** dispose the engine in the CLI's own event loop (TBD-795) ([#1103](https://github.com/fjcloudaiconsulting/tbd/issues/1103)) ([7301657](https://github.com/fjcloudaiconsulting/tbd/commit/73016579f23e93f0399d37599b2c0ac086735976))
* **tests:** stop the 081 currency test leaking an alembic.op stub into the plans migration tests (TBD-796) ([#1123](https://github.com/fjcloudaiconsulting/tbd/issues/1123)) ([2e96955](https://github.com/fjcloudaiconsulting/tbd/commit/2e96955df381392f741f60a1a34fa6519917435a))
* **transactions:** drop the deep-link highlight tint that failed contrast (TBD-511) ([#1111](https://github.com/fjcloudaiconsulting/tbd/issues/1111)) ([c92095d](https://github.com/fjcloudaiconsulting/tbd/commit/c92095dc126dece2d30b70a90e918b7333913d39))
* **transactions:** say a skipped balance adjustment was refused, not gone (TBD-491) ([#1112](https://github.com/fjcloudaiconsulting/tbd/issues/1112)) ([f3815fe](https://github.com/fjcloudaiconsulting/tbd/commit/f3815fe120d4f222665ccaa22472cf896e2cd753))

## [0.308.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.307.0...v0.308.0) (2026-11-07)


### Features

* **plans:** compose goal overlays, per-currency reconciliation and toggles (TBD-562) ([#1098](https://github.com/fjcloudaiconsulting/tbd/issues/1098)) ([b7b69e2](https://github.com/fjcloudaiconsulting/tbd/commit/b7b69e226729ba927c2bfab8dc949bc1a163d93a))
* **plans:** lifetime tier on an age axis, depletion age and required contribution (TBD-563) ([#1101](https://github.com/fjcloudaiconsulting/tbd/issues/1101)) ([f047054](https://github.com/fjcloudaiconsulting/tbd/commit/f04705442689fef875213546a6956f801e3a7e69))

## [0.307.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.306.0...v0.307.0) (2026-11-07)


### Features

* **admin:** recover and detect a missing platform superadmin (TBD-443) ([#1091](https://github.com/fjcloudaiconsulting/tbd/issues/1091)) ([5100686](https://github.com/fjcloudaiconsulting/tbd/commit/5100686e31aa94fdc1b5c3dc9edcad9fa7ccdca0))
* **agent:** agent parity for forecast plans, scenarios, reports and notification preferences (TBD-668, TBD-669, TBD-787) ([#1094](https://github.com/fjcloudaiconsulting/tbd/issues/1094)) ([0faa6d0](https://github.com/fjcloudaiconsulting/tbd/commit/0faa6d0434d03ccaeb621ed854302050962475cb))
* **auth:** email-first sign-up, frontend (TBD-654) ([#1087](https://github.com/fjcloudaiconsulting/tbd/issues/1087)) ([cddbaf0](https://github.com/fjcloudaiconsulting/tbd/commit/cddbaf0f4d24e65e97c30badb6b7a0b605a81a2c))
* **plans:** org-scoped plan and goal draft CRUD (TBD-601) ([#1090](https://github.com/fjcloudaiconsulting/tbd/issues/1090)) ([66e78e1](https://github.com/fjcloudaiconsulting/tbd/commit/66e78e1a90d70c7d6ee89289a877716e19005376))
* **recurring:** recurring transfers into credit cards and loans (TBD-789) ([#1084](https://github.com/fjcloudaiconsulting/tbd/issues/1084)) ([c8233da](https://github.com/fjcloudaiconsulting/tbd/commit/c8233da5de5c11cf4725ef5c55882dccaff07e27))
* **transactions:** move a pending row's expected settlement date (TBD-791) ([#1092](https://github.com/fjcloudaiconsulting/tbd/issues/1092)) ([7f1ac4c](https://github.com/fjcloudaiconsulting/tbd/commit/7f1ac4cb4b0011b30c2d9e9aadc82fa78310f684))


### Bug Fixes

* **recurring:** refuse moving the next due date back onto a spent occurrence (TBD-509) ([#1083](https://github.com/fjcloudaiconsulting/tbd/issues/1083)) ([f452c86](https://github.com/fjcloudaiconsulting/tbd/commit/f452c863714c8c9dfcc45f691924edb606591f26))
* **security:** remove the deprecated GET invitation preview (TBD-751) ([#1093](https://github.com/fjcloudaiconsulting/tbd/issues/1093)) ([d212b20](https://github.com/fjcloudaiconsulting/tbd/commit/d212b20311a26e0833895f388a009fc6d1b1c2b0))
* **transactions:** idempotency key on batch create (TBD-784) ([#1088](https://github.com/fjcloudaiconsulting/tbd/issues/1088)) ([eea6864](https://github.com/fjcloudaiconsulting/tbd/commit/eea686461b2561ebe93fa43f0f27beb740a5dc67))

## [0.306.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.305.0...v0.306.0) (2026-11-03)


### Features

* **db:** make the rate-limit and state-db pool sizes settable from env (TBD-785) ([#1075](https://github.com/fjcloudaiconsulting/tbd/issues/1075)) ([58113e5](https://github.com/fjcloudaiconsulting/tbd/commit/58113e55cd0df02a47dd95ce400bc4aa59df2a1a))
* **plans:** add the plan columns on scenarios and the plan_goals table (TBD-598) ([#1069](https://github.com/fjcloudaiconsulting/tbd/issues/1069)) ([2317cb5](https://github.com/fjcloudaiconsulting/tbd/commit/2317cb51d86326c383aef91ee0505ad40bd62fdc))


### Bug Fixes

* **auth:** run bcrypt hash and verify off the event loop (TBD-782) ([#1070](https://github.com/fjcloudaiconsulting/tbd/issues/1070)) ([8699825](https://github.com/fjcloudaiconsulting/tbd/commit/8699825625f50920392a4cdd489fc29bcdf41c5c))
* **auth:** whole-second session cutoff for deactivations and agent token mints (TBD-583) ([#1068](https://github.com/fjcloudaiconsulting/tbd/issues/1068)) ([6f278f8](https://github.com/fjcloudaiconsulting/tbd/commit/6f278f8699cc9d19e1feded88a2c22d155525991))
* **captcha:** fail closed on a non-object siteverify reply (TBD-783) ([#1071](https://github.com/fjcloudaiconsulting/tbd/issues/1071)) ([1302412](https://github.com/fjcloudaiconsulting/tbd/commit/13024128e270e9cc3396f8c59ae54a8c0bd58bc4))
* **transactions:** clear committed rows after a batch submit (TBD-754) ([#1067](https://github.com/fjcloudaiconsulting/tbd/issues/1067)) ([0a0d33a](https://github.com/fjcloudaiconsulting/tbd/commit/0a0d33a243b0f5ee6d456ed5eef993ba019462a3))

## [0.305.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.304.0...v0.305.0) (2026-11-01)


### Features

* **ai:** browser-only confirm for sensitive agent actions and the money, create, delete and transfer tools (TBD-664) ([#1048](https://github.com/fjcloudaiconsulting/tbd/issues/1048)) ([baaa760](https://github.com/fjcloudaiconsulting/tbd/commit/baaa760a6199149cb1edf702713b489e2f0c81e8))
* **ai:** remove bring-your-own local model (Ollama) support (TBD-584) ([#1035](https://github.com/fjcloudaiconsulting/tbd/issues/1035)) ([0082f45](https://github.com/fjcloudaiconsulting/tbd/commit/0082f45aeb74a932ddcac93f01325843bd7b4752))


### Bug Fixes

* **ai:** key the AI-key fingerprint with an HMAC (TBD-719) ([#1043](https://github.com/fjcloudaiconsulting/tbd/issues/1043)) ([78e82e4](https://github.com/fjcloudaiconsulting/tbd/commit/78e82e4b7ca31fdd986efaaf5f0a6a3df3db3d2a))
* **ai:** map hostile provider bodies to typed errors on every adapter path (TBD-607) ([#1042](https://github.com/fjcloudaiconsulting/tbd/issues/1042)) ([f79250e](https://github.com/fjcloudaiconsulting/tbd/commit/f79250ebc2938b9a59e6300552cf52f89a6f33d9))
* **deps:** update npm non-major ([#1022](https://github.com/fjcloudaiconsulting/tbd/issues/1022)) ([37ecd63](https://github.com/fjcloudaiconsulting/tbd/commit/37ecd63e294bd629f9fe48fd6aefcb6048b7a9fa))
* **import:** count shared merchant-dictionary votes server-side, one per org (TBD-692) ([#1041](https://github.com/fjcloudaiconsulting/tbd/issues/1041)) ([70209de](https://github.com/fjcloudaiconsulting/tbd/commit/70209de35327af20a744f552c532c487f5065fe6))

## [0.304.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.303.1...v0.304.0) (2026-11-01)


### Features

* **ai:** route_tool factory, transactions_get and transactions_update (TBD-664) ([#1037](https://github.com/fjcloudaiconsulting/tbd/issues/1037)) ([f5187bd](https://github.com/fjcloudaiconsulting/tbd/commit/f5187bd0b92195d22a4dab7e0c03a74e5a4aaf58))
* **recurring:** apply an amount or date change to future occurrences (TBD-756) ([#1054](https://github.com/fjcloudaiconsulting/tbd/issues/1054)) ([8aac6ec](https://github.com/fjcloudaiconsulting/tbd/commit/8aac6ec7ed75d5e1fb2ad89fb67c9488d8968e3e))
* **recurring:** edit a whole series from the recurring page (TBD-762) ([#1060](https://github.com/fjcloudaiconsulting/tbd/issues/1060)) ([045822c](https://github.com/fjcloudaiconsulting/tbd/commit/045822cef4e2b9a20f7feee247fb08019c3f841f))
* **recurring:** search the recurring page by name, account, category or amount (TBD-761) ([#1056](https://github.com/fjcloudaiconsulting/tbd/issues/1056)) ([2d1e417](https://github.com/fjcloudaiconsulting/tbd/commit/2d1e4173f5f259b4102feb7aea4c04c86515a0d2))
* **transactions:** batch edit the date and settlement date (TBD-763) ([#1058](https://github.com/fjcloudaiconsulting/tbd/issues/1058)) ([f743ba6](https://github.com/fjcloudaiconsulting/tbd/commit/f743ba6bcec4856aff51ab18b7f192668991b45e))


### Bug Fixes

* **ai:** staged agent actions keep only the fields set, with an honesty fence over agent writes (TBD-664) ([#1001](https://github.com/fjcloudaiconsulting/tbd/issues/1001)) ([36bd73f](https://github.com/fjcloudaiconsulting/tbd/commit/36bd73f1441e8248009c368ea39551e55bc4c4cf))
* **auth:** per-user limits on password re-checks and token-mint step-ups, bound reset tokens (TBD-735) ([#1033](https://github.com/fjcloudaiconsulting/tbd/issues/1033)) ([dbb7c96](https://github.com/fjcloudaiconsulting/tbd/commit/dbb7c967f41f9dca075799aae8ca4c25166c4c86))
* **auth:** stop reading the MFA challenge token from the query string (TBD-654) ([#1034](https://github.com/fjcloudaiconsulting/tbd/issues/1034)) ([d39dd92](https://github.com/fjcloudaiconsulting/tbd/commit/d39dd9287a3e968c3c0950029c51c305ee3abe40))
* **deps:** upgrade react-grid-layout to v2 and drop @types/react-grid-layout (TBD-638) ([#1028](https://github.com/fjcloudaiconsulting/tbd/issues/1028)) ([e682c43](https://github.com/fjcloudaiconsulting/tbd/commit/e682c439cafa03fa30c212cb0e572db50841ccc2))
* **forecast:** count manual pending and mixed categories when auto-populating a plan (TBD-764) ([#1059](https://github.com/fjcloudaiconsulting/tbd/issues/1059)) ([d250674](https://github.com/fjcloudaiconsulting/tbd/commit/d250674f2d69c5c3defcfac2c705a6cfe5f7b060))
* **import:** commit the confirm in chunks and make it idempotent (TBD-737) ([#1039](https://github.com/fjcloudaiconsulting/tbd/issues/1039)) ([8d713d9](https://github.com/fjcloudaiconsulting/tbd/commit/8d713d9444583d1c19e6b3d1f693596eb65c2386))
* **invitations:** lock the org row before invitation rows on create and accept (TBD-727) ([#1036](https://github.com/fjcloudaiconsulting/tbd/issues/1036)) ([1e6358f](https://github.com/fjcloudaiconsulting/tbd/commit/1e6358fbd1e9f158470ecbd30a187da65a689e6c))
* **invitations:** send the invitation preview token in the request body (TBD-738) ([#1038](https://github.com/fjcloudaiconsulting/tbd/issues/1038)) ([9c9603e](https://github.com/fjcloudaiconsulting/tbd/commit/9c9603eb4cd4a152b776ae0f8f0452f27019b91b))
* **recurring:** carry template name, category and account edits to pending occurrences (TBD-760) ([#1055](https://github.com/fjcloudaiconsulting/tbd/issues/1055)) ([aa3922a](https://github.com/fjcloudaiconsulting/tbd/commit/aa3922abf166a91e7352ec534b214b0718de712b))
* **reports:** keep calendar date presets relative after the month rolls over (TBD-759) ([#1057](https://github.com/fjcloudaiconsulting/tbd/issues/1057)) ([3f51eb7](https://github.com/fjcloudaiconsulting/tbd/commit/3f51eb759cf6219848875ba0bce97bee8ba83599))
* **scenarios:** run the simulation off the event loop and rate limit it per user (TBD-726) ([#1032](https://github.com/fjcloudaiconsulting/tbd/issues/1032)) ([4223a93](https://github.com/fjcloudaiconsulting/tbd/commit/4223a9395348d6e08b1378a245378561484395d2))
* **security:** let migrations run with their own database URL (TBD-655) ([#1030](https://github.com/fjcloudaiconsulting/tbd/issues/1030)) ([4ed71c9](https://github.com/fjcloudaiconsulting/tbd/commit/4ed71c908394bd2f084a660b6893c421808e26e4))
* **security:** remove the unused public founder-count endpoint (TBD-661) ([#1040](https://github.com/fjcloudaiconsulting/tbd/issues/1040)) ([d000481](https://github.com/fjcloudaiconsulting/tbd/commit/d0004813e16b9e20e70726e30cedb85309f50700))
* **subscriptions:** use the UTC date for trial and period dates (TBD-749) ([#1029](https://github.com/fjcloudaiconsulting/tbd/issues/1029)) ([bf5d220](https://github.com/fjcloudaiconsulting/tbd/commit/bf5d2207fc81f1b6266bc5677d9b0147ccffd67e))
* **tags:** treat % and _ in the tag-suggestion prefix as literal characters (TBD-718) ([#1027](https://github.com/fjcloudaiconsulting/tbd/issues/1027)) ([cc2092f](https://github.com/fjcloudaiconsulting/tbd/commit/cc2092f48a30edaa068e5cfb017690c23a2ba3ca))


### Performance Improvements

* **import:** batch the preview detectors into set-based queries (TBD-736) ([#1031](https://github.com/fjcloudaiconsulting/tbd/issues/1031)) ([4a7a6d9](https://github.com/fjcloudaiconsulting/tbd/commit/4a7a6d95d6acef7d7da267b0df6047993b6c4f54))

## [0.303.1](https://github.com/fjcloudaiconsulting/tbd/compare/v0.303.0...v0.303.1) (2026-10-24)


### Bug Fixes

* **auth:** opt-in email MFA fallback with a reset lock, and bound audit growth (BE-03, BE-10) ([#1019](https://github.com/fjcloudaiconsulting/tbd/issues/1019)) ([a131686](https://github.com/fjcloudaiconsulting/tbd/commit/a131686a2d8724ceea079e2ab3e2b316b2690c2f))
* **deps:** update dependency react-resizable to v4 ([#941](https://github.com/fjcloudaiconsulting/tbd/issues/941)) ([effc909](https://github.com/fjcloudaiconsulting/tbd/commit/effc9098a32f630d6e1770a6793523d58a214474))
* **infra:** public-only post-deploy smoke and FORWARDED_ALLOW_IPS for the proxy trust list (INF-09, INF-01, INF-02) ([#1021](https://github.com/fjcloudaiconsulting/tbd/issues/1021)) ([1fe8ada](https://github.com/fjcloudaiconsulting/tbd/commit/1fe8adaf1cf21804f2c72b7d39800857c6efa7ac))
* **security:** billing entitlements, default org names, email addresses and the tag dictionary (BE-05, DB-03, DB-01, BE-18) ([#1020](https://github.com/fjcloudaiconsulting/tbd/issues/1020)) ([9c6f814](https://github.com/fjcloudaiconsulting/tbd/commit/9c6f8148c955aa31b6b9c9865528ad8800416d6c))
* **security:** bound AI provider responses and the CSP sink, tighten admin and webhook edges ([#1008](https://github.com/fjcloudaiconsulting/tbd/issues/1008)) ([7f47868](https://github.com/fjcloudaiconsulting/tbd/commit/7f4786814504caa13df734ceedaad5a0713d567d))
* **security:** bound request inputs across imports, reports, loans, plans and search ([#1006](https://github.com/fjcloudaiconsulting/tbd/issues/1006)) ([2f36594](https://github.com/fjcloudaiconsulting/tbd/commit/2f36594975d9777bf56f1800d84f774b7e078142))
* **security:** harden CSV export, one-time token URLs and apex CSP, add security.txt ([#1004](https://github.com/fjcloudaiconsulting/tbd/issues/1004)) ([47b8e9f](https://github.com/fjcloudaiconsulting/tbd/commit/47b8e9f0e175399e940fac893b96926d83d0ba57))
* **security:** harden sign-in limits, session revocation, MFA changes and Google SSO ([#1009](https://github.com/fjcloudaiconsulting/tbd/issues/1009)) ([8b9c95a](https://github.com/fjcloudaiconsulting/tbd/commit/8b9c95a3ece9d89277928d26104ea88e1bb69c43))
* **security:** tighten tenant billing, invitation, account and settings logic ([#1005](https://github.com/fjcloudaiconsulting/tbd/issues/1005)) ([772ab8e](https://github.com/fjcloudaiconsulting/tbd/commit/772ab8e3973fbc6ca2e9b307ab6719b407e24319))

## [0.303.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.302.0...v0.303.0) (2026-10-23)


### Features

* **ai:** connect OpenRouter from AI providers in one click (TBD-632) ([#993](https://github.com/fjcloudaiconsulting/tbd/issues/993)) ([0139776](https://github.com/fjcloudaiconsulting/tbd/commit/0139776ceb1279a8e2ba5b8220b29d46914df2a8))
* **ai:** connect OpenRouter with OAuth PKCE (TBD-632) ([#989](https://github.com/fjcloudaiconsulting/tbd/issues/989)) ([fac62b3](https://github.com/fjcloudaiconsulting/tbd/commit/fac62b3b99972c79da450803f261e49c78bc97bf))
* **ai:** list the models a saved key can use, refuse routing to unlisted models (TBD-608) ([#984](https://github.com/fjcloudaiconsulting/tbd/issues/984)) ([1df16e4](https://github.com/fjcloudaiconsulting/tbd/commit/1df16e4fdc90a9889b5edffe954974fadc74fe06))
* **ai:** pick the routing model from the key's model list (TBD-608) ([#987](https://github.com/fjcloudaiconsulting/tbd/issues/987)) ([81a40c9](https://github.com/fjcloudaiconsulting/tbd/commit/81a40c9712ae56a6e6f746270db4f4c8cc1d5a06))


### Bug Fixes

* **auth:** Google sign-in discards the password of an unverified account (TBD-651) ([#994](https://github.com/fjcloudaiconsulting/tbd/issues/994)) ([5b203bc](https://github.com/fjcloudaiconsulting/tbd/commit/5b203bcea7705831cd732a7a7402982ef4a98c93))
* **deps:** bump Pillow to 13.0.0 and certifi to 2026.10.19 (TBD-652) ([#995](https://github.com/fjcloudaiconsulting/tbd/issues/995)) ([bfe2abf](https://github.com/fjcloudaiconsulting/tbd/commit/bfe2abfdfa5e4eb5bc5c8b3b79b1680d5530aea1))

## [0.302.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.301.0...v0.302.0) (2026-10-21)


### Features

* **ai:** platform AI money-safety alarms: daily OpenRouter reconciliation, spend spikes, estimated-cost flag (TBD-633) ([#979](https://github.com/fjcloudaiconsulting/tbd/issues/979)) ([46b5e3a](https://github.com/fjcloudaiconsulting/tbd/commit/46b5e3a0edada6f80325003a8cb47ebafcf94fe2))


### Bug Fixes

* **observability:** every backend process reports a liveness metric, and the MCP server sends OTel (TBD-649) ([#982](https://github.com/fjcloudaiconsulting/tbd/issues/982)) ([2846c0c](https://github.com/fjcloudaiconsulting/tbd/commit/2846c0cdb13c41338e3cb92b4feec9eb6fec4743))

## [0.301.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.300.0...v0.301.0) (2026-10-19)


### Features

* **ai:** platform AI goes OpenRouter only, driven by the model catalog (TBD-586) ([#975](https://github.com/fjcloudaiconsulting/tbd/issues/975)) ([9cdaae5](https://github.com/fjcloudaiconsulting/tbd/commit/9cdaae5e3cc5b27a2e2c2b8a386a39a96952f976))

## [0.300.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.299.1...v0.300.0) (2026-10-19)


### Features

* **frontend:** show the running release in the app footer (TBD-646) ([#972](https://github.com/fjcloudaiconsulting/tbd/issues/972)) ([b6bc947](https://github.com/fjcloudaiconsulting/tbd/commit/b6bc9472a04b983d0c13376230f569a6c2196cab))
* **reports:** dragging a widget rearranges the others, as on the dashboard (TBD-647) ([#973](https://github.com/fjcloudaiconsulting/tbd/issues/973)) ([1fc6b7e](https://github.com/fjcloudaiconsulting/tbd/commit/1fc6b7e805561dc39bd210e5016d0bc929fadb80))

## [0.299.1](https://github.com/fjcloudaiconsulting/tbd/compare/v0.299.0...v0.299.1) (2026-10-18)


### Bug Fixes

* **deps:** revert react-grid-layout to v1; v2 made dashboard drag stick (TBD-644) ([#970](https://github.com/fjcloudaiconsulting/tbd/issues/970)) ([f4e9dc9](https://github.com/fjcloudaiconsulting/tbd/commit/f4e9dc9188d96539a42d9d8b3c06108a8f178094))

## [0.299.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.298.0...v0.299.0) (2026-10-18)


### Features

* **ai:** meter AI spend in micro-USD and settle on the provider's reported cost (TBD-630) ([#965](https://github.com/fjcloudaiconsulting/tbd/issues/965)) ([9676f04](https://github.com/fjcloudaiconsulting/tbd/commit/9676f045cd44ef4b6192b650ebeac0a73ff41c26))


### Bug Fixes

* **deps:** update dependency react-grid-layout to v2 ([#940](https://github.com/fjcloudaiconsulting/tbd/issues/940)) ([ca47216](https://github.com/fjcloudaiconsulting/tbd/commit/ca472165959170c9dccbdef2dfdb2616ff5e9190))

## [0.298.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.297.0...v0.298.0) (2026-10-18)


### Features

* **agent:** delete agent proposals 48 hours after they are staged (TBD-640) ([#956](https://github.com/fjcloudaiconsulting/tbd/issues/956)) ([2ed220f](https://github.com/fjcloudaiconsulting/tbd/commit/2ed220f4e0c3631d49d63120e3c2e55db274e153))
* **ai:** daily OpenRouter model catalog for platform AI, landing dark (TBD-631) ([#949](https://github.com/fjcloudaiconsulting/tbd/issues/949)) ([5015fa3](https://github.com/fjcloudaiconsulting/tbd/commit/5015fa32c814eef72ac5a4b17c5848b7c4308395))
* **ai:** one AI on/off switch per org for own-key AI, platform AI and connected apps (TBD-627) ([#950](https://github.com/fjcloudaiconsulting/tbd/issues/950)) ([1cf9c4c](https://github.com/fjcloudaiconsulting/tbd/commit/1cf9c4c96dfb78e99133be9d705336f2b0f69efb))
* **ai:** publish AI Terms and say where AI data goes (TBD-592) ([#957](https://github.com/fjcloudaiconsulting/tbd/issues/957)) ([6bd2948](https://github.com/fjcloudaiconsulting/tbd/commit/6bd29489d68dbdb53f7bec1fbf6cbb9412fb0039))
* **ai:** strip IBANs, card numbers, emails and phone numbers before anything reaches an AI (TBD-628) ([#953](https://github.com/fjcloudaiconsulting/tbd/issues/953)) ([88d7057](https://github.com/fjcloudaiconsulting/tbd/commit/88d70577a2d2c7820ba1ee2e27fb74b372c7b3f3))
* **oauth:** accept client ID metadata documents so Claude can connect without registering (TBD-634) ([#955](https://github.com/fjcloudaiconsulting/tbd/issues/955)) ([a3675f6](https://github.com/fjcloudaiconsulting/tbd/commit/a3675f679e20840f406a943ce22c270d3c7f4f3c))
* **settings:** org admins list and revoke members' agent tokens (TBD-619) ([#942](https://github.com/fjcloudaiconsulting/tbd/issues/942)) ([f7d5924](https://github.com/fjcloudaiconsulting/tbd/commit/f7d5924df49f582c1a9194462ce4a3938ed60c45))


### Bug Fixes

* **ai:** require an interactive session for AI provider writes (TBD-626) ([#945](https://github.com/fjcloudaiconsulting/tbd/issues/945)) ([d28b5bc](https://github.com/fjcloudaiconsulting/tbd/commit/d28b5bc3e33adf16784929bea605da4c54a5480a))
* **ai:** show every Anthropic model and stop offering claude-sonnet-4-7 (TBD-629) ([#948](https://github.com/fjcloudaiconsulting/tbd/issues/948)) ([51a8eb8](https://github.com/fjcloudaiconsulting/tbd/commit/51a8eb8aa5c764645a35f1c4d31f68379ff30bde))
* **auth:** never render a page as the shared cookie's identity on the server (TBD-624) ([#946](https://github.com/fjcloudaiconsulting/tbd/issues/946)) ([52af5f3](https://github.com/fjcloudaiconsulting/tbd/commit/52af5f3fe922ca225075f9f72ebdad83a4cb0407))
* **auth:** pin each tab's identity so a refresh cannot swap it to another user (TBD-623) ([#944](https://github.com/fjcloudaiconsulting/tbd/issues/944)) ([c156c44](https://github.com/fjcloudaiconsulting/tbd/commit/c156c4479e632e8c2de8de143341fa9dc8721973))
* **auth:** truncate passwords to bcrypt's 72 bytes so bcrypt 5 cannot 500 (TBD-635) ([#951](https://github.com/fjcloudaiconsulting/tbd/issues/951)) ([fe61092](https://github.com/fjcloudaiconsulting/tbd/commit/fe61092c022c4c123e76251463ee67248499eb6d))
* **broadcast:** refuse resuming a draft and keep resumes under the retry cap (TBD-637) ([#954](https://github.com/fjcloudaiconsulting/tbd/issues/954)) ([cb19c69](https://github.com/fjcloudaiconsulting/tbd/commit/cb19c6907cc7df589d7f4f13766e34ed4abf33ff))
* **deps:** repair the frontend lockfile after [#908](https://github.com/fjcloudaiconsulting/tbd/issues/908) and [#930](https://github.com/fjcloudaiconsulting/tbd/issues/930) (TBD-641) ([#963](https://github.com/fjcloudaiconsulting/tbd/issues/963)) ([e7bd218](https://github.com/fjcloudaiconsulting/tbd/commit/e7bd218d775cff4f8560674b127e160c9103a0ba))
* **deps:** update npm non-major ([#908](https://github.com/fjcloudaiconsulting/tbd/issues/908)) ([5597fd3](https://github.com/fjcloudaiconsulting/tbd/commit/5597fd3f49f0a4ab4d7944fe3a2efb9c7367122f))

## [0.297.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.296.1...v0.297.0) (2026-10-15)


### Features

* **ai:** hard input limits on assistant chat per message, turn and tool result (TBD-613) ([#923](https://github.com/fjcloudaiconsulting/tbd/issues/923)) ([44e9c87](https://github.com/fjcloudaiconsulting/tbd/commit/44e9c87483cabff80c3eb7c2da1af90d344d1190))


### Bug Fixes

* **ai:** price the current Claude, OpenAI and Gemini models instead of the fallback rate (TBD-618) ([#907](https://github.com/fjcloudaiconsulting/tbd/issues/907)) ([360e070](https://github.com/fjcloudaiconsulting/tbd/commit/360e0703fa8a120e45e33b928af51dadbaa8bc72))
* **legal:** name Hetzner as host, AWS for backups and Grafana Labs for monitoring (INFRA-105) ([#927](https://github.com/fjcloudaiconsulting/tbd/issues/927)) ([76655fa](https://github.com/fjcloudaiconsulting/tbd/commit/76655fa15f0eb383e9af789c73d4c9d7e8afb9c4))

## [0.296.1](https://github.com/fjcloudaiconsulting/tbd/compare/v0.296.0...v0.296.1) (2026-10-13)


### Bug Fixes

* **ai:** show Agent access only to orgs entitled to ai.agent (TBD-622) ([#921](https://github.com/fjcloudaiconsulting/tbd/issues/921)) ([e95c942](https://github.com/fjcloudaiconsulting/tbd/commit/e95c942da3a34790c943b22e39f621fc4fe01413))

## [0.296.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.295.0...v0.296.0) (2026-10-12)


### Features

* **ai:** assistant chat, agent access and review screens (TBD-581) ([#906](https://github.com/fjcloudaiconsulting/tbd/issues/906)) ([d6d551f](https://github.com/fjcloudaiconsulting/tbd/commit/d6d551f6a47bfbd1880cb306475c4c00201159b9))
* **oauth:** keep the OAuth server off unless MCP_OAUTH_ENABLED is set (TBD-587) ([#905](https://github.com/fjcloudaiconsulting/tbd/issues/905)) ([8890ead](https://github.com/fjcloudaiconsulting/tbd/commit/8890ead44b6a5d39ddd997ac2fb66cffb4886a5b))

## [0.295.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.294.0...v0.295.0) (2026-10-09)


### Features

* **oauth:** MCP OAuth 2.1 authorization server (TBD-587) ([#898](https://github.com/fjcloudaiconsulting/tbd/issues/898)) ([6771f9e](https://github.com/fjcloudaiconsulting/tbd/commit/6771f9ee7672124c8f33ded1dbccca18b8f16a5b))
* **telemetry:** own allowlisted spans and native HTTP metrics (INFRA-105) ([#897](https://github.com/fjcloudaiconsulting/tbd/issues/897)) ([4289b8d](https://github.com/fjcloudaiconsulting/tbd/commit/4289b8d92ed20e02ba5b5268a9a10facc0fe5c46))


### Bug Fixes

* **telemetry:** give the OAuth client purge its own job span (TBD-587) ([#903](https://github.com/fjcloudaiconsulting/tbd/issues/903)) ([2ba94cc](https://github.com/fjcloudaiconsulting/tbd/commit/2ba94cce0799ba098044abd41a4049241d2974cb))

## [0.294.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.293.1...v0.294.0) (2026-10-09)


### Features

* **agent:** revert an executed agent write (TBD-589) ([#887](https://github.com/fjcloudaiconsulting/tbd/issues/887)) ([dfd127b](https://github.com/fjcloudaiconsulting/tbd/commit/dfd127b2ca72a5d3db93098225528b8051d51f2d))
* **ai:** platform AI control plane, shipped dark (TBD-586) ([#894](https://github.com/fjcloudaiconsulting/tbd/issues/894)) ([28d27ec](https://github.com/fjcloudaiconsulting/tbd/commit/28d27ecc627e65f2e68a984c975a2553d791504f))
* **ai:** platform AI dispatch kernel, shipped dark (TBD-586) ([#889](https://github.com/fjcloudaiconsulting/tbd/issues/889)) ([03d92e7](https://github.com/fjcloudaiconsulting/tbd/commit/03d92e74b4fdbc5ef2c50b6667844a2562ab4521))


### Bug Fixes

* **db:** release the request DB session before background tasks run (INFRA-128) ([#896](https://github.com/fjcloudaiconsulting/tbd/issues/896)) ([0043858](https://github.com/fjcloudaiconsulting/tbd/commit/0043858b71abfdf896c5178ec9a592c195819d70))
* **deps:** update npm non-major ([#886](https://github.com/fjcloudaiconsulting/tbd/issues/886)) ([5370fb8](https://github.com/fjcloudaiconsulting/tbd/commit/5370fb8746a6477bd6b9e0c4e9e2b178af7b95fd))
* **migrations:** converge prod and fresh schemas on timestamp defaults and the categories org_id index (INFRA-129) ([#893](https://github.com/fjcloudaiconsulting/tbd/issues/893)) ([89113f8](https://github.com/fjcloudaiconsulting/tbd/commit/89113f8eebc2c3ccaac8c35ca6a0d4813511542b))

## [0.293.1](https://github.com/fjcloudaiconsulting/tbd/compare/v0.293.0...v0.293.1) (2026-10-07)


### Bug Fixes

* **auth:** probe the session store before the MFA code check (INFRA-132) ([#882](https://github.com/fjcloudaiconsulting/tbd/issues/882)) ([b110e82](https://github.com/fjcloudaiconsulting/tbd/commit/b110e8231c4738401612b1f7c3fc6d57076beda1))

## [0.293.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.292.2...v0.293.0) (2026-10-05)


### Features

* **rate-limit:** rate limits move to MySQL (INFRA-121) ([#875](https://github.com/fjcloudaiconsulting/tbd/issues/875)) ([9a4da98](https://github.com/fjcloudaiconsulting/tbd/commit/9a4da98951e55580b0ced4ef6ed4809c91f84bda))

## [0.292.2](https://github.com/fjcloudaiconsulting/tbd/compare/v0.292.1...v0.292.2) (2026-10-05)


### Bug Fixes

* **legal:** privacy and terms name AWS Frankfurt as the host (INFRA-112) ([#873](https://github.com/fjcloudaiconsulting/tbd/issues/873)) ([cf1e79d](https://github.com/fjcloudaiconsulting/tbd/commit/cf1e79d89a9858fbaa1d4eddec99e87316ab1e0c))

## [0.292.1](https://github.com/fjcloudaiconsulting/tbd/compare/v0.292.0...v0.292.1) (2026-10-05)


### Bug Fixes

* **migrations:** fresh MySQL 8.4 upgrade past 050 with SQLAlchemy &gt;= 2.0.42 (INFRA-109) ([#869](https://github.com/fjcloudaiconsulting/tbd/issues/869)) ([d165abd](https://github.com/fjcloudaiconsulting/tbd/commit/d165abd2dfb7bdb3385ab6f4d87e2f556e7e648c))

## [0.292.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.291.2...v0.292.0) (2026-10-05)


### Features

* **apex:** deploy the apex static export to a Cloudflare Worker preview (INFRA-60) ([#837](https://github.com/fjcloudaiconsulting/tbd/issues/837)) ([f31ed47](https://github.com/fjcloudaiconsulting/tbd/commit/f31ed47e4adb26fa928de3d284c098b1551f9ecb))

## [0.291.2](https://github.com/fjcloudaiconsulting/tbd/compare/v0.291.1...v0.291.2) (2026-10-05)


### Bug Fixes

* **backend:** security update for FastAPI and starlette (INFRA-124) ([#859](https://github.com/fjcloudaiconsulting/tbd/issues/859)) ([81fdc31](https://github.com/fjcloudaiconsulting/tbd/commit/81fdc31ce65a2a14bfc554d65cfc0d0faa9595f6))
* **frontend:** security update for next 16.3.8 (INFRA-124) ([#858](https://github.com/fjcloudaiconsulting/tbd/issues/858)) ([883e307](https://github.com/fjcloudaiconsulting/tbd/commit/883e3075231285bcc5ef0ad2b95ed50464f7b0d7))

## [0.291.1](https://github.com/fjcloudaiconsulting/tbd/compare/v0.291.0...v0.291.1) (2026-10-04)


### Bug Fixes

* **ci:** await only the push run on main for a release commit (INFRA-96) ([#830](https://github.com/fjcloudaiconsulting/tbd/issues/830)) ([e256f89](https://github.com/fjcloudaiconsulting/tbd/commit/e256f897eeaf82bae26a508c348417244f7a193d))
* **logging:** keep query strings out of access logs (INFRA-110) ([#836](https://github.com/fjcloudaiconsulting/tbd/issues/836)) ([aeb20e2](https://github.com/fjcloudaiconsulting/tbd/commit/aeb20e2a2ea8f91e90669ce285ff66172c0ad14b))
* **scripts:** keep credentials out of curl argv (INFRA-95) ([#831](https://github.com/fjcloudaiconsulting/tbd/issues/831)) ([6ff2807](https://github.com/fjcloudaiconsulting/tbd/commit/6ff2807259db5daac9a66b114a2d6fcf734392e9))

## [0.291.0](https://github.com/fjcloudaiconsulting/tbd/compare/v0.290.0...v0.291.0) (2026-10-04)


### Features

* **ci:** release with release-please and the shared workflows (INFRA-42) ([#823](https://github.com/fjcloudaiconsulting/tbd/issues/823)) ([ef439f0](https://github.com/fjcloudaiconsulting/tbd/commit/ef439f0374de47f85b2b661eb7a3740b8419ec6e))


### Bug Fixes

* **backend:** client IP behind Cloudflare and a migration lock (INFRA-83) ([#824](https://github.com/fjcloudaiconsulting/tbd/issues/824)) ([1a4080a](https://github.com/fjcloudaiconsulting/tbd/commit/1a4080a5dbe8c5d8af2b5910b626f8f6adccf665))

## [0.290.0](https://github.com/fjcloudaiconsulting/tbd/releases/tag/v0.290.0) (2026-10-03)

Releases up to and including v0.290.0 were cut by semantic-release. Their notes are on the
[GitHub Releases page](https://github.com/fjcloudaiconsulting/tbd/releases). release-please writes every later entry above this one.
