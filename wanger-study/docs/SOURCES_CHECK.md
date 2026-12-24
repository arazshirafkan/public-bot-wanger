# Sources check — 2026-12-24

Checked live from the development container with the bot's own fetcher (robots.txt first, honest
User-Agent) by `python -m wanger_study sources test --all --details`. No address was guessed: each comes
from the publisher's own page. The last part of each result is what the rules would do with the items in the
feed that day (pass / hold for the owner / reject). Times are Tehran time. `reliability_score` and
`priority` are **proposals for the owner to confirm**.

## Active

| Source | Country | Type | Reliability | Live result | Terms |
|---|---|---|---|---|---|
| [UK Visas and Immigration (GOV.UK)](https://www.gov.uk/government/organisations/uk-visas-and-immigration.atom) (`govuk-ukvi`) | GB | official_government | 100 | 20 items (20 dated), newest 2026-12-23 20:19; hold=1, reject=19 | Open Government Licence v3.0 — reuse allowed with attribution |
| [Chevening Scholarships](https://www.chevening.org/news/feed/) (`chevening`) | GB | official_scholarship | 100 | 10 items (10 dated), newest 2026-12-18 19:51; reject=10 | Crown copyright — headline, short facts and link only |
| [Commonwealth Scholarship Commission (UK)](https://cscuk.fcdo.gov.uk/feed/) (`cscuk`) | GB | official_scholarship | 100 | 10 items (10 dated), newest 2026-12-22 21:51; reject=10 | all rights reserved — headline, short facts and link only |
| [Freie Universität Berlin](https://www.fu-berlin.de/en/newsuebersicht/index.rss?format=rss) (`fu-berlin`) | DE | official_university | 95 | 30 items (30 dated), newest 2026-12-22 16:26; hold=1, pass=1, reject=28 | subject to copyright — headline, short facts and link only |
| [Immigration, Refugees and Citizenship Canada](https://api.io.canada.ca/io-server/gc/news/en/v2?dept=departmentofcitizenshipandimmigration&sort=publishedDate&orderBy=desc&publishedDate%3E=2021-07-23&pick=50&format=atom&atomtitle=Immigration,%20Refugees%20and%20Citizenship%20Canada) (`ircc`) | CA | official_government | 100 | 50 items (50 dated), newest 2026-12-18 19:34; hold=3, reject=47 | non-commercial reproduction allowed with attribution (canada.ca terms) |
| [USCIS Alerts](https://www.uscis.gov/news/rss-feed/22984) (`uscis-alerts`) | US | official_government | 100 | 50 items (50 dated), newest 2026-12-17 22:37; reject=50 | US government work, public domain; the site offers the feed |
| [European Education and Culture Executive Agency (Erasmus+)](https://www.eacea.ec.europa.eu/node/49/rss_en) (`eacea`) | INT | official_scholarship | 100 | 30 items (30 dated), newest 2026-12-16 02:30; reject=30 | CC BY 4.0 — reuse allowed with attribution |
| [Ministero dell'Interno](https://www.interno.gov.it/it/rss/news.xml) (`italy-interno`) | IT | official_government | 100 | 10 items (0 dated), newest undated; reject=10 | CC BY 4.0 — reuse allowed with attribution |
| [Duolingo English Test](https://blog.englishtest.duolingo.com/rss/) (`duolingo-test`) | INT | official_test | 95 | 15 items (15 dated), newest 2026-12-18 18:05; reject=15 | terms page not readable by a machine; switched on by the owner (2026-12-24) — headline, short facts and link only |
| [LSAC (LSAT)](https://www.lsac.org/blog.xml) (`lsac`) | US | official_test | 95 | 50 items (50 dated), newest 2026-12-23 03:30; expired=1, hold=5, pass=6, reject=38 | no terms about reuse found; switched on by the owner (2026-12-24) — headline, short facts and link only |
| [Opportunity Desk](https://opportunitydesk.org/feed/) (`opportunity-desk`) | – | blog | 55 | 10 items (10 dated), newest 2026-12-24 07:17; hold=1, reject=9 | public feed; the disclaimer does not forbid reuse — headline, short facts and link only |

Opportunity Desk is a blog, so all its items wait for the owner. The feed of the Ministero dell'Interno
writes its dates in a form the parser does not know; its items get the time they were first seen.

## Inactive

| Source | Live result | Reason |
|---|---|---|
| [DAAD](https://www.daad-interim.de/de/feed/) (`daad`) | the feed has no items | since 17 Dec 2026 every DAAD site redirects to an interim domain after an incident; the feed there is empty |
| German Rectors' Conference (HRK) (`hrk`) | no rss_url | robots.txt disallows the feed |
| [Technical University of Munich](https://www.tum.de/en/news.rss) (`tum`) | 30 items (30 dated), newest 2026-12-22 13:41; reject=30 | the terms forbid reuse without consent; research news, no calls |
| [Karlsruhe Institute of Technology](https://www.kit.edu/english/news.rss) (`kit`) | 6 items (6 dated), newest 2026-12-22 11:02; reject=6 | works, but research news only: nothing about admission or funding |
| [Heidelberg University](https://www.uni-heidelberg.de/en/newsroom/3007/all/feed.xml) (`heidelberg`) | 20 items (20 dated), newest 2026-12-23 12:26; reject=20 | works, but research news only: nothing about admission or funding |
| [Leiden University](https://www.universiteitleiden.nl/en/news/rss.xml) (`leiden`) | 15 items (15 dated), newest 2026-12-22 14:50; reject=15 | works, but research news only: nothing about admission or funding |
| [Bilkent University](https://w3.bilkent.edu.tr/en/feed/) (`bilkent`) | 10 items (10 dated), newest 2026-12-21 21:43; reject=10 | works, but campus events and seminars only |
| [Ministero degli Affari Esteri](https://www.esteri.it/en/feed) (`italy-esteri`) | FetchError: http_status: HTTP 403 | general diplomacy news, and the site flagged the bot as automated |
| [University of British Columbia](https://news.ubc.ca/feed/) (`ubc`) | 21 items (21 dated), newest 2026-12-21 21:25; reject=21 | the terms forbid reproduction without permission |
| [Canadian Bureau for International Education](https://cbie.ca/feed/) (`cbie`) | 10 items (10 dated), newest 2026-12-15 19:31; hold=4, reject=6 | the terms forbid reproduction without permission |
| [Institute of International Education](https://www.iie.org/feed/) (`iie`) | 10 items (10 dated), newest 2026-12-09 14:30; reject=10 | the terms forbid automated access |
| [USCIS All News](https://www.uscis.gov/news/rss-feed/59144) (`uscis-news`) | 50 items (50 dated), newest 2026-12-22 22:50; hold=1, reject=49 | works, but mostly enforcement news; the alerts feed carries what matters to students |
| [UK Research and Innovation — opportunities](https://www.ukri.org/opportunity/feed/) (`ukri`) | 20 items (20 dated), newest 2026-12-23 15:36; reject=20 | funding for researchers and organisations, not for students |
| [Magoosh GRE](https://magoosh.com/gre/feed/) (`magoosh-gre`) | 10 items (10 dated), newest 2026-06-16 19:30; hold=1, reject=9 | a commercial prep company (advertising), last item June 2026 |
| [The PIE News](https://thepienews.com/feed/) (`pie-news`) | 10 items (10 dated), newest 2026-12-23 17:21; hold=5, reject=5 | the terms allow personal, non-commercial use only and forbid extraction |
| [Study International](https://studyinternational.com/feed) (`study-international`) | 10 items (10 dated), newest 2026-12-24 08:27; hold=1, reject=9 | no terms that allow reuse were found; sponsored content is common |
| [Opportunities for Africans](https://www.opportunitiesforafricans.com/feed/) (`opportunities-for-africans`) | 10 items (10 dated), newest 2026-12-23 20:54; reject=10 | no terms that allow reuse were found; made for African applicants |
| [Scholarship Region](https://www.scholarshipregion.com/feed/) (`scholarship-region`) | 10 items (10 dated), newest 2026-12-23 16:05; hold=3, reject=7 | no terms that allow reuse were found |
| [Inside Higher Ed](https://www.insidehighered.com/rss.xml) (`inside-higher-ed`) | 10 items (10 dated), newest 2026-12-24 01:30; reject=10 | all rights reserved; US campus politics more than study abroad |
| [GOV.UK — news on international students](https://www.gov.uk/search/news-and-communications.atom?keywords=international+students) (`govuk-student-news`) | 20 items (20 dated), newest 2026-12-24 03:31; reject=20 | works, but the search returns all government news, none of it about studying |
| [GOV.UK — student visa guidance](https://www.gov.uk/search/guidance-and-regulation.atom?keywords=student+visa) (`govuk-student-guidance`) | 20 items (20 dated), newest 2026-12-23 21:41; hold=1, reject=19 | works, but the search returns mostly travel advice; the UKVI feed carries the student visa guidance |

## No feed found, or the site refuses the bot (not in the configuration)

| Area | Checked |
|---|---|
| United Kingdom | UKCISA, UCAS: no feed. Study UK: HTTP 403. British Council: no answer. |
| Germany | uni-assist, make-it-in-germany.com: no feed. Auswärtiges Amt: a challenge page. BAMF: connection error. |
| Italy | Study in Italy, Universitaly, MUR: no feed. |
| Canada | EduCanada, Vanier: no feed. |
| Australia | Home Affairs, the immigration minister, Department of Education, DFAT, TEQSA: HTTP 403. studyaustralia.gov.au: no feed. |
| United States | travel.state.gov, state.gov: HTTP 403. studyinthestates.dhs.gov: no feed. |
| Netherlands | IND, Nuffic, Study in NL, Studielink: no feed. government.nl explains RSS, but no feed link was found. |
| Türkiye | Türkiye Bursları, YÖK, Göç İdaresi, TÜBİTAK, ÖSYM: no feed. |
| Tests | IELTS, ETS (TOEFL, GRE), Pearson PTE, GMAC, College Board, ACT, Cambridge, IDP: no feed. |
| News and blogs | ICEF Monitor, University World News, scholars4dev, Youth Opportunities: no feed advertised. ApplyBoard: HTTP 404. WENR: an empty feed. |

**Consequence:** the Netherlands, Türkiye, Australia and most tests (IELTS, TOEFL, PTE, GRE) have no active
official source in Phase 1. Their public pages or APIs are the next step (transport `page`, PLAN.md); the terms and robots.txt
of each come first.

## Notes

- **DAAD:** since 17 December 2026 every DAAD site redirects to an interim domain after an incident. The feed
  there is empty and the domain is new, so the source stays off until the original site is back.
- **Switched on by the owner on 2026-12-24:** Duolingo English Test (its terms page cannot be read by a
  machine) and LSAC (no terms about reuse found). Both are blogs about many things, so only headlines that
  name the test pass (`title_names`), and only the headline, short facts and the link are posted.
- Sites without an open licence get the headline, short quoted facts and the link; the feed's own summary is
  shown only where the licence allows it (`excerpt: true`).
