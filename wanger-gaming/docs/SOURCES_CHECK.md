# Live check of the sources — 2026-12-23

Output of `python -m wanger_gaming sources test --all`, run on 2026-12-23 at about 16:30 UTC from
the build machine (a cloud server in the bot's own HTTP client: SSRF guard, robots.txt, 5 MB limit).
**22 of 30 work.** Times are Tehran time. "rules" is what the Phase 1 classification says
about the items in the feed at that moment; nothing was sent anywhere.

`reliability_score`, `priority` and `owner_group` were proposals; **the owner approved them on
2026-12-23** ("تایید میکنم"), together with the sources added beyond the task's list.

## Active (22)

| Source | Lang | Items | Newest | rules | reliability | priority | owner_group | scope | Feed |
|---|---|---|---|---|---|---|---|---|---|
| PlayStation Blog | en | 10 | 2026-12-23 03:30 | publish=5, filtered=5 | 95 | 85 | sony | gaming | <https://blog.playstation.com/feed/> |
| Xbox Wire | en | 10 | 2026-12-22 22:00 | publish=8, filtered=1, irrelevant=1 | 95 | 85 | microsoft | gaming | <https://news.xbox.com/en-us/feed/> |
| Nintendo UK | en | 10 | 2026-12-21 13:30 | publish=9, filtered=1 | 95 | 80 | nintendo | gaming | <https://www.nintendo.com/en-gb/news.xml> |
| Steam News | en | 20 | 2026-12-16 05:09 | publish=19, filtered=1 | 95 | 60 | valve | gaming | <https://store.steampowered.com/feeds/news.xml> |
| Bungie | en | 25 | 2026-12-16 21:30 | publish=24, filtered=1 | 95 | 60 | sony | gaming | <https://www.bungie.net/en/rss/News> |
| Square Enix | en | 10 | 2026-12-09 20:31 | publish=8, filtered=2 | 95 | 65 | square-enix | gaming | <https://www.square-enix-games.com/en_US/rss> |
| GamesIndustry.biz | en | 50 | 2026-12-22 14:30 | publish=37, held=9, irrelevant=3, filtered=1 | 90 | 80 | ziff-davis | gaming | <https://www.gamesindustry.biz/feed/news> |
| Game Developer | en | 50 | 2026-12-23 03:15 | publish=31, held=14, filtered=4, irrelevant=1 | 88 | 75 | game-developer | gaming | <https://www.gamedeveloper.com/rss.xml> |
| Gematsu | en | 20 | 2026-12-23 16:30 | publish=18, irrelevant=2 | 88 | 78 | gematsu | gaming | <https://www.gematsu.com/feed> |
| VGC | en | 10 | 2026-12-23 14:35 | publish=5, filtered=3, irrelevant=1, held=1 | 87 | 78 | vgc | gaming | <https://www.videogameschronicle.com/feed/> |
| Eurogamer | en | 50 | 2026-12-23 17:40 | publish=40, held=6, irrelevant=4 | 87 | 76 | ziff-davis | gaming | <https://www.eurogamer.net/feed/news> |
| Rock Paper Shotgun | en | 50 | 2026-12-23 14:47 | publish=42, held=7, filtered=1 | 84 | 65 | ziff-davis | gaming | <https://www.rockpapershotgun.com/feed/news> |
| IGN | en | 20 | 2026-12-23 18:30 | irrelevant=15, publish=5 | 82 | 72 | ziff-davis | mixed | <https://www.ign.com/rss/v2/articles/feed> |
| PC Gamer | en | 50 | 2026-12-23 19:27 | publish=27, irrelevant=11, filtered=9, held=3 | 83 | 68 | future | mixed | <https://www.pcgamer.com/feeds.xml> |
| GameSpot | en | 15 | 2026-12-23 19:30 | filtered=7, publish=6, irrelevant=1, held=1 | 80 | 66 | fandom | mixed | <https://www.gamespot.com/feeds/mashup/> |
| Polygon | en | 10 | 2026-12-23 19:59 | publish=5, irrelevant=2, filtered=2, held=1 | 76 | 58 | valnet | mixed | <https://www.polygon.com/feed/gaming/> |
| Kotaku | en | 20 | 2026-12-23 20:00 | irrelevant=8, filtered=5, publish=4, held=3 | 74 | 55 | keleops | mixed | <https://kotaku.com/feed> |
| Gamekult | fr | 46 | 2026-12-23 18:37 | publish=30, filtered=8, irrelevant=5, held=3 | 82 | 55 | reworld | gaming | <https://www.gamekult.com/feed.xml> |
| Gameswelt | de | 30 | 2026-12-23 13:13 | publish=21, irrelevant=7, held=2 | 76 | 50 | gameswelt | gaming | <https://www.gameswelt.de/feeds/news/rss.xml> |
| Vandal | es | 30 | 2026-12-23 19:53 | publish=18, filtered=8, held=4 | 76 | 50 | el-espanol | mixed | <https://vandal.elespanol.com/xml.cgi> |
| 3DJuegos | es | 27 | 2026-12-23 19:46 | publish=15, irrelevant=10, held=1, filtered=1 | 70 | 40 | webedia | mixed | <https://www.3djuegos.com/feedburner.xml> |
| StopGame | ru | 30 | 2026-12-23 19:18 | publish=21, irrelevant=3, filtered=3, held=3 | 76 | 50 | stopgame | gaming | <https://rss.stopgame.ru/rss_news.xml> |

VGC's feed is malformed but usable (it declares ASCII and sends UTF-8). Nintendo's items carry
midnight as their time, so with the 6-hour age limit most of them are `stale`: they are official
background, not a fast source.

## Not active (8) — kept in `config/sources.yaml` with `active: false`

| Source | Feed tried | Result of this run | Reason |
|---|---|---|---|
| Epic Games Store | — | no rss_url | no public feed found; the site answers HTTP 403 to automated readers |
| Ubisoft News | — | no rss_url | the news page declares no RSS feed (checked 2026-12-23) |
| Electronic Arts News | — | no rss_url | the news page declares no RSS feed (checked 2026-12-23) |
| Blizzard News | — | no rss_url | the news page declares no RSS feed (checked 2026-12-23) |
| JeuxVideo.com | https://www.jeuxvideo.com/rss/rss-news.xml | robots.txt: disallowed by robots.txt | robots.txt disallows the feed for this bot |
| GameStar | https://www.gamestar.de/news/rss/news.rss | FetchError: http_status: HTTP 403 | HTTP 403 to automated readers |
| زومجی | https://www.zoomg.ir/feed/ | robots.txt: robots.txt unreachable (timeout) | the site was unreachable from the build machine and its terms could not be read |
| گیمفا | https://gamefa.com/feed/ | robots.txt: robots.txt unreachable (timeout) | the site was unreachable from the build machine and its terms could not be read |

## How the feeds were found

No **active** address is a guess: one is used only if the site declares it
(`<link rel="alternate" type="application/rss+xml">`, a link on its RSS page, or the well-known feed
of the site's own CMS) **and** it answered with a parseable feed and robots.txt allows it.

- Zoomg and Gamefa did not answer the build machine at all (timeout, also for robots.txt), so neither
  the feed nor the terms could be checked; the `/feed/` addresses kept for them are unverified. The GitHub runner may be able to: *Actions → Wanger Gaming
  News → Run workflow → `sources test`* does not test inactive sources; to test them, run
  `python -m wanger_gaming sources test --all` from a network that reaches them.
- JeuxVideo.com disallows the feed in robots.txt; GameStar answers 403. Gamekult (French) and
  Gameswelt (German) are used instead: they were not on the owner's list — **please confirm**.
  The same goes for Vandal (Spanish), StopGame (Russian), Bungie and Square Enix.

## Tested and working, but not added

Their languages have no keyword lists yet, so sensitive news could not be recognised (ADR-006):
True Gaming and Saudi Gamer (Arabic), Merlin'in Kazanı (Turkish), PlayUA (Ukrainian), Eurogamer.pt
(Portuguese), Gamebrott (Indonesian), 4Gamer (Japanese). Also working but not needed now:
Nintendo Life (English), Playground and Igromania (Russian).

## Owner groups

Sites of one company count as one independent source (used from Phase 3). Found in the press:

- IGN, Eurogamer, Rock Paper Shotgun, GamesIndustry.biz → `ziff-davis`
  ([source](https://games.slashdot.org/story/24/05/21/211237/ign-scoops-up-eurogamer-rock-paper-shotgun-and-more))
- Kotaku → `keleops` ([Axios](https://www.axios.com/2025/07/02/kotaku-sale-keleops-go-media))
- Polygon → `valnet` ([PC Gamer](https://www.pcgamer.com/gaming-industry/polygon-sale-valnet))
- GameSpot → `fandom` ([CGMagazine](https://www.cgmagonline.com/news/playstack-balatro-purchased-fandom-sale/))
- Gamekult → `reworld` ([Wikipedia](https://en.wikipedia.org/wiki/Gamekult))
- Bungie → `sony`; Blizzard → `microsoft`

**Not confirmed by a source, please check:** `webedia` for 3DJuegos, GameStar and JeuxVideo.com, the
owner of Game Developer, `future` for PC Gamer, `el-espanol` for Vandal and `zoomit` for Zoomg.

## APIs of Phase 4 (checked 2026-12-24)

| API | Used | Live result | Terms and robots.txt |
|---|---|---|---|
| [GamerPower](https://www.gamerpower.com/api-read) | yes, free games | 23 of 23 readable sources ok in this run; 6 offers left after our filter | free, no key, also commercial, active link back, at most 10 requests/s. robots.txt: `Disallow: /api/*` (ADR-028) |
| [IGDB](https://api-docs.igdb.com) | yes, calendar | **not tested**: needs the owner's Twitch client | free for non-commercial use, 4 requests/s. No robots.txt (404) |
| [CheapShark](https://apidocs.cheapshark.com) | no | answered | robots.txt closes `/api/1.0/`; its redirect (affiliate) links are required |
| Wikidata | no | timeout (60 s) | robots.txt closes `/sparql` |
| RAWG | no | not tried | key; hobby use, no redistribution |
| IsThereAnyDeal | no | not tried | new app registrations paused |
| Steam and Epic store endpoints | no | — | undocumented |
