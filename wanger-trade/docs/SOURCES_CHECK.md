# Sources check — 2026-12-23

Checked live from the development container with the bot's own fetcher (robots.txt first, honest
User-Agent) by `python -m wanger_trade sources test --all`. No address was guessed: each comes from
the publisher's own page, except `mihanblockchain` (not linked on its home page; the feed names itself
as this address). `reliability_score` and `priority` are **proposals for the owner to confirm**.

## Active

| Source | owner_group | Reliability | Priority | Items | Terms |
|---|---|---|---|---|---|
| [Federal Reserve](https://www.federalreserve.gov/feeds/press_monetary.xml) (`fed-monetary`) | federal-reserve | 100 | 100 | 15 items (15 dated), newest 2026-12-09 22:30 | public domain; cite the Board as the source |
| [Federal Reserve — Speeches](https://www.federalreserve.gov/feeds/speeches.xml) (`fed-speeches`) | federal-reserve | 100 | 80 | 15 items (15 dated), newest 2026-12-18 19:30 | public domain; cite the Board as the source |
| [European Central Bank](https://www.ecb.europa.eu/rss/press.html) (`ecb-press`) | ecb | 100 | 95 | 15 items (15 dated), newest 2026-12-21 14:30 | reuse allowed when accurate and the ECB is cited |
| [European Central Bank — Statistics](https://www.ecb.europa.eu/rss/statpress.html) (`ecb-statistics`) | ecb | 100 | 75 | 15 items (15 dated), newest 2026-12-18 12:30 | reuse allowed when accurate and the ECB is cited |
| [Bank of England](https://www.bankofengland.co.uk/rss/news) (`boe-news`) | bank-of-england | 100 | 95 | 50 items (50 dated), newest 2026-12-23 17:30 | copyright of the Bank, non-commercial use; only the title and a link are posted |
| [Bank of England — Speeches](https://www.bankofengland.co.uk/rss/speeches) (`boe-speeches`) | bank-of-england | 100 | 75 | 50 items (50 dated), newest 2026-12-18 13:30 | copyright of the Bank, non-commercial use; only the title and a link are posted |
| [U.S. Bureau of Labor Statistics — CPI](https://www.bls.gov/feed/cpi.rss) (`bls-cpi`) | bls | 100 | 100 | 12 items (12 dated), newest 2026-12-10 16:30 | public domain; cite BLS |
| [U.S. Bureau of Labor Statistics — Employment](https://www.bls.gov/feed/empsit.rss) (`bls-jobs`) | bls | 100 | 100 | 12 items (12 dated), newest 2026-12-04 16:27 | public domain; cite BLS |
| [U.S. Bureau of Labor Statistics — PPI](https://www.bls.gov/feed/ppi.rss) (`bls-ppi`) | bls | 100 | 90 | 12 items (12 dated), newest 2026-12-15 16:20 | public domain; cite BLS |
| [U.S. Bureau of Labor Statistics — JOLTS](https://www.bls.gov/feed/jolts.rss) (`bls-jolts`) | bls | 100 | 80 | 12 items (12 dated), newest 2026-12-01 17:50 | public domain; cite BLS |
| [U.S. SEC](https://www.sec.gov/news/pressreleases.rss) (`sec-press`) | sec | 100 | 85 | 25 items (25 dated), newest 2026-12-21 20:22 | public information, may be copied and distributed; at most 10 requests/s |
| [investingLive](https://investinglive.com/feed/) (`investinglive`) | finance-magnates | 78 | 80 | 25 items (25 dated), newest 2026-12-23 19:27 | public RSS page; the terms reserve all rights and name no RSS rule; only the title and a link are posted |
| [میهن بلاکچین](https://mihanblockchain.com/feed/) (`mihanblockchain`) | mihanblockchain | 65 | 60 | 10 items (10 dated), newest 2026-12-23 18:00 | explicitly allows other sites to republish when the source is named |

## Inactive

| Source | Reliability | Priority | Live result | Reason |
|---|---|---|---|---|
| U.S. Bureau of Economic Analysis (`bea`) | 100 | 95 | robots.txt: disallowed by robots.txt | The feed works, but robots.txt of apps.bea.gov disallows /rss/ for every bot (2026-12-23). GDP and PCE still arrive through investinglive. |
| U.S. CFTC (`cftc`) | 100 | 80 | no rss_url | The CFTC's own RSS page says all its feeds are temporarily disabled since October 2026; no feed address exists to test. |
| Eurostat (`eurostat`) | 100 | 90 | robots.txt: disallowed by robots.txt | Switched off on 2026-12-24: robots.txt of ec.europa.eu disallows `/eurostat/*?*p_p_id=estatsearchportlet…`. Phases 1-3 read it because Python's parser does not know wildcards. |
| U.S. Energy Information Administration (`eia-press`) | 100 | 85 | robots.txt: disallowed by robots.txt | Switched off on 2026-12-24: robots.txt of eia.gov disallows `/rss`. Python's parser stopped at the earlier `Allow: /`. |
| U.S. Energy Information Administration — Today in Energy (`eia-today`) | 100 | 65 | robots.txt: disallowed by robots.txt | robots.txt of eia.gov disallows `/rss` (2026-12-24); it also holds background articles. |
| Financial Times — Markets (`ft-markets`) | 92 | 75 | 25 items (25 dated), newest 2026-12-23 18:04 | The feed works (2026-12-23), but FT's current RSS/copyright terms could not be read by machine; an old copy (2011) allows personal use only. The owner decides. |
| MarketWatch (`marketwatch`) | 82 | 55 | 10 items (10 dated), newest 2026-12-23 20:05 | Only the "top stories" feed is alive and it is mostly personal finance; "real-time headlines" and "market pulse" stopped in 2025; the site refuses bots (HTTP 401), so its terms could not be read. |
| CNBC (`cnbc`) | 82 | 65 | no rss_url | Every CNBC address (its RSS page, robots.txt and the feeds) answers HTTP 403 to the bot (2026-12-23). |
| FXStreet (`fxstreet`) | 72 | 60 | FetchError: http_status: HTTP 403 | The site and the feed answer HTTP 403 to the bot (2026-12-23). |
| Kitco News (`kitco`) | 78 | 70 | no rss_url | No RSS feed on the site (2026-12-23), and the terms prohibit automated reading and republishing. |
| CoinDesk (`coindesk`) | 82 | 75 | 15 items (15 dated), newest 2026-12-23 16:26 | The feed works and robots.txt allows it (2026-12-23), but the terms page answers HTTP 429 to the bot, so they could not be read. The owner decides. |
| The Block (`the-block`) | 84 | 75 | 19 items (19 dated), newest 2026-12-23 18:25 | The feed works, but the terms prohibit systematic automated collection and redistribution (short excerpts with a link are allowed). The owner decides or asks for permission. |
| Decrypt (`decrypt`) | 72 | 60 | 36 items (36 dated), newest 2026-12-23 18:04 | The feed works, but the terms allow only non-commercial use and prohibit collecting content by automated means without consent. The owner decides or asks for permission. |
| Cointelegraph (`cointelegraph`) | 70 | 60 | 30 items (30 dated), newest 2026-12-23 16:24 | The feed works, but the terms strictly prohibit redistribution, automated content pipelines and any AI use without written consent. |
| Blockworks (`blockworks`) | 80 | 60 | 50 items (50 dated), newest 2026-01-07 17:30 | The feed still loads, but its newest item is from 2026-01-07. |
| یورونیوز فارسی — اقتصاد (`euronews-fa-business`) | 78 | 55 | 50 items (50 dated), newest 2026-12-23 15:47 | The feed works, but the terms allow personal use only and prohibit redistribution without permission. The owner decides or asks for permission. |

## Sponsored content

Removed by feed tag, address and wording (`config/editorial.yaml`: `promo_tags`, `promo_url_parts`,
`promo_phrases`) and per source (`exclude_url_parts`, `exclude_tags`, `exclude_titles`). Seen live:
Mihan Blockchain marks advertorials with the tag «رپورتاژ آگهی»; investingLive marks daily chart
analysis and broker pieces with the tag "Education" or "Technical Analysis".

## Not reachable from this container

donya-e-eqtesad.com, ecoiran.com, ibena.ir, isna.ir, irna.ir, tejaratnews.com, arzdigital.com, sena.ir and
eghtesadnews.com did not answer (probably no access from abroad), so no feed of theirs could be tested
and none is listed. The feed of coiniran.com answered 404. Signal channels are never sources.

## Notes

- Eurostat's feed answered once with an empty body and was fine in every later attempt; such a
  failure is recorded in `source_health` and tried again.
- CFTC: test again when its RSS page says the feeds are back.

## Raw output

```
✔ fed-monetary: 15 items (15 dated), newest 2026-12-09 22:30 Tehran; markets: macro=15; screening: pass=14, reject=1
    · Federal Reserve issues FOMC statement
    · Federal Reserve Board and Federal Open Market Committee release economic projections from 
    ⚠ malformed but usable: CharacterEncodingOverride: document declared as us-ascii, but parsed as utf-8
✔ fed-speeches: 15 items (15 dated), newest 2026-12-18 19:30 Tehran; markets: none=10, macro=5; screening: hold=1, pass=4, reject=10
    · Bowman, Opening Remarks
    · Bowman, Cross Currents in the U.S. Economy and Outlook for Monetary Policy
    ⚠ malformed but usable: CharacterEncodingOverride: document declared as us-ascii, but parsed as utf-8
✔ ecb-press: 15 items (15 dated), newest 2026-12-21 14:30 Tehran; markets: macro=9, none=6; screening: pass=6, reject=9
    · ECB updates macroprudential policy strategy for banking sector focusing on build-up of rel
    · Eurosystem position paper outlines concrete proposals related to upcoming reform of EU pru
✔ ecb-statistics: 15 items (15 dated), newest 2026-12-18 12:30 Tehran; markets: macro=12, none=3; screening: pass=12, reject=3
    · Euro area monthly balance of payments: October 2026
    · Euro area bank interest rate statistics: October 2026
✔ boe-news: 50 items (50 dated), newest 2026-12-23 17:30 Tehran; markets: none=36, macro=14; screening: pass=5, reject=45
    · Minutes of the Meeting of the Court of Directors held on 22 October 2026
    · Bank of England statement: Persia International Bank Plc
✔ boe-speeches: 50 items (50 dated), newest 2026-12-18 13:30 Tehran; markets: none=36, macro=14; screening: hold=1, pass=13, reject=36
    · Five reasons for 50 − speech by Catherine L. Mann
    · Payments: building connections − speech by Victoria Cleland
✔ bls-cpi: 12 items (12 dated), newest 2026-12-10 16:30 Tehran; markets: macro=12; screening: pass=12
    · CPI for all items decreases 0.1% in November; gasoline falls
    · CPI for all items increases 0.4% in October; shelter rises
✔ bls-jobs: 12 items (12 dated), newest 2026-12-04 16:27 Tehran; markets: macro=12; screening: pass=12
    · Nov. payroll employment (-6,000) essentially unchanged; jobless rate (4.0%) changes little
    · Payroll employment rises by 165,000 in October; unemployment rate changes little at 4.1%
✔ bls-ppi: 12 items (12 dated), newest 2026-12-15 16:20 Tehran; markets: macro=12; screening: pass=12
    · PPI for final demand decreases 0.1% in November; goods decline 1.4%; services rise 0.5%
    · PPI for final demand increases 0.3% in October; goods advance 0.5%, services rise 0.2%
✔ bls-jolts: 12 items (12 dated), newest 2026-12-01 17:50 Tehran; markets: macro=12; screening: pass=12
    · October job openings, hires, and total separations change little
    · September job openings, hires, and total separations change little; quits increase
✖ bea [inactive]: robots.txt: disallowed by robots.txt
✔ eurostat: 11 items (11 dated), newest 2026-12-18 13:30 Tehran; markets: macro=11; screening: pass=11
    · Production in construction down by 0.4% in both the euro area and the EU
    · Annual increase in labour costs at 3.5% in euro area
✔ sec-press: 25 items (25 dated), newest 2026-12-21 20:22 Tehran; markets: none=20, stocks=5; screening: hold=2, pass=3, reject=20
    · SEC Charges Broad Street Capital Markets, Its CEO, and Head Trader, and SRN Advisors and I
    · SEC Rescinds Regulation NMS Rules 611 and 610(e)
✖ cftc [inactive]: no rss_url
✔ eia-press: 14 items (14 dated), newest 2026-12-08 20:30 Tehran; markets: none=8, energy=6; screening: hold=5, pass=1, reject=8
    · EIA sees global oil stocks increasing amidst shifting dynamics for global oil trade
    · EIA raises November natural gas storage forecast after warm start to month
✔ eia-today [inactive]: 21 items (21 dated), newest 2026-12-21 17:30 Tehran; markets: energy=15, none=6; screening: hold=1, pass=13, reject=7
    · EU natural gas storage levels are the lowest since 2012
    · Operators plan to increase nuclear capacity by 1 gigawatt by 2034 from planned uprates
✔ investinglive: 25 items (25 dated), newest 2026-12-23 19:27 Tehran; markets: macro=11, forex=5, crypto=2, metals=2; screening: hold=3, pass=7, reject=15
    · EURUSD tests its lowest levels since March 2025. Sellers remain in control.
    · USDCHF climbs back above key hourly MAs
✔ ft-markets [inactive]: 25 items (25 dated), newest 2026-12-23 18:04 Tehran; markets: none=12, stocks=8, energy=3, indices=1; screening: hold=2, pass=7, reject=16
    · In tomorrow’s markets, what will abide?
    · Oil prices to fall in 2027 as Middle East exports return, Wall Street banks forecast
✔ marketwatch [inactive]: 10 items (10 dated), newest 2026-12-23 20:05 Tehran; markets: none=7, stocks=1, indices=1, macro=1; screening: pass=3, reject=7
    · The AI investment boom drove the economy in 2026. Is it running out of steam?
    · ‘Should I retire to become a babysitting grandma?’ was our most popular retirement questio
✖ cnbc [inactive]: no rss_url
✖ fxstreet [inactive]: FetchError: http_status: HTTP 403
✖ kitco [inactive]: no rss_url
✔ coindesk [inactive]: 15 items (15 dated), newest 2026-12-23 16:26 Tehran; markets: crypto=13, none=2; screening: hold=2, pass=8, reject=5
    · Live updates: Bitcoin slips back to $46,000 as inflation data points to more rate hikes
    · XRP falls 19% in a month as sellers keep the upper hand on Binance
✔ the-block [inactive]: 19 items (19 dated), newest 2026-12-23 18:25 Tehran; markets: crypto=19; screening: hold=6, pass=10, reject=3
    · Ethereum Foundation tests whether AI can handle the network’s future upgrades
    · ‘No-fail mission’: US lawmakers press financial and crypto firms on quantum readiness
✔ decrypt [inactive]: 36 items (36 dated), newest 2026-12-23 18:04 Tehran; markets: crypto=29, none=7; screening: hold=8, pass=13, reject=15
    · From Screen Price to Wallet: How a Tokenized Stock Swap Actually Works
    · Morning Minute: Claude Calls Zcash 'Most Sophisticated Cryptography Ever'
✔ cointelegraph [inactive]: 30 items (30 dated), newest 2026-12-23 16:24 Tehran; markets: crypto=21, none=9; screening: hold=4, pass=13, reject=13
    · UAE investor exits 49% WLFI stake ahead of US probes: Report
    · Ethereum devs back PQ Orbit for post-quantum consensus upgrade
✔ blockworks [inactive]: 50 items (50 dated), newest 2026-01-07 17:30 Tehran; markets: none=25, crypto=24, metals=1; screening: hold=1, pass=20, reject=29
    · Venezuela’s sanctions are stablecoins’ proof of concept
    · The Strategy playbook looks different in 2026
    ⚠ malformed but usable: CharacterEncodingOverride: document declared as us-ascii, but parsed as utf-8
✔ mihanblockchain: 10 items (10 dated), newest 2026-12-23 18:00 Tehran; markets: crypto=10; screening: hold=6, pass=2, reject=2
    · زمزمه‌های فروش کوین‌دسک، سه سال پس از تصاحب توسط بولیش
    · مدیرعامل فایربلاکس: بیت‌کوین ممکن است به دلیل خطر سرقت کوانتومی دچار فورک شود
✔ euronews-fa-business [inactive]: 50 items (50 dated), newest 2026-12-23 15:47 Tehran; markets: none=27, stocks=9, macro=6, forex=5; screening: hold=7, pass=9, reject=34
    · بورس‌های اروپا صعود کردند؛ همزمان با تلاش آمریکا برای گسترش محدودیت تراشه‌های چین
    · کریسمس ۲۰۲۶؛ تورم بیشترین فشار را بر بودجه جشن‌های اروپایی در کدام کشورها وارد می‌کند؟

24 ok, 5 failed (of 29)
```

## Phase 4: schedules and market data (checked live on 2026-12-24)

| Data | Address | Result | Limit and terms | Used |
|---|---|---|---|---|
| BLS release schedule | `www.bls.gov/schedule/news_release/bls.ics` | 313 events, until 2026-12-30 (2027 not published yet) | public domain; cite BLS | yes |
| BEA release dates | `apps.bea.gov/API/signup/release_dates.json` | 198 dates, until 2027-12-22 | official schedule; robots.txt allows `/API/` | yes |
| Federal Reserve calendar | `www.federalreserve.gov/json/calendar.json` | 7,847 events; the 2027 FOMC meetings are only on its page | public domain; cite the Board | yes |
| Eurostat calendar | `ec.europa.eu/eurostat/o/calendars/eventsIcal?theme=0&category=0` | 3,315 events, days without hours | CC BY 4.0; cite Eurostat | yes |
| ONS release calendar | `api.beta.ons.gov.uk/v1/search/releases?…type-upcoming` | 341 confirmed releases | Open Government Licence v3.0; 200 requests a minute | yes |
| FOMC, ECB, Bank of England, EIA weekly report | their own schedule pages | no file or API | dates copied by hand into `config/calendar.yaml` | yes |
| ECB reference rates | `www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml` | one file a working day, about 16:00 CET | free with the source named; for information only | `/asset` |
| CoinGecko Demo API | `api.coingecko.com/api/v3/simple/price` | works | 10,000 calls a month, 100 a minute; attribution required; **no commercial use**. The terms page answers 403 to the bot: read from its support pages and a search | built, off |
| FRED | `api.stlouisfed.org` | not tested | needs a key; some series carry third parties' rights | no |
| CoinPaprika | `api.coinpaprika.com` | not tested | the terms forbid redistribution | no |
