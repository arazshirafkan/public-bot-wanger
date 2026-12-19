# Live source check — 2026-12-18

Run on the build machine: `python -m wanger_sports sources test --all` (robots.txt + fetch + parse
+ classify a sample of each feed). Times are shown in Asia/Tehran. Re-run it any time; the same
command runs in Actions as the read-only `sources test`.

**Result: 29 ok, 4 failed (of 33).** The 4 failing feeds are kept in `config/sources.yaml` as
`active: false` with the reason, never removed or replaced silently:

| Source | Problem | What is needed |
|---|---|---|
| `uefa` | the feed is invalid XML (`mismatched tag` at line 46) | owner: keep waiting, or find UEFA's current official feed URL |
| `mma-fighting` | HTTP 404 (the feed URL is gone) | owner: confirm a new official URL, or drop it |
| `varzesh3` | robots.txt unreachable from the build machine (blocked) | owner: choose Persian sources; try from another network |
| `isna-sport` | robots.txt timed out from the build machine | as above |

**From GitHub Actions** (the CI smoke run, same day): 28 ok — `hltv` answered **HTTP 403** to the
GitHub-hosted runner (it works from the build machine). It stays active for now: the run goes on
without it, and its circuit breaker pauses it after 4 failed runs. Owner: keep, or deactivate.

Notes: `formula1-com` items carry no dates (they are stored with the fetch time) and the feed
declares `us-ascii` while being UTF-8 (parsed fine). Multi-sport feeds put items they cannot
classify into `other` (#ورزش) — by design, rather than guessing.

## Full output

```text
✔ bbc-sport: 50 items (50 dated), newest 2026-12-18 21:25 Tehran; sports: other=23, football=19, formula1=2
    · Superb England take charge of first Test in SA
    · Why Arsenal spent £850k to make Cushing head coach
✔ guardian-sport: 24 items (24 dated), newest 2026-12-18 21:37 Tehran; sports: football=14, cricket=4, american_football=2
    · NFL playoff race: Bears v Bills is a riveting potential Super Bowl preview
    · USMNT in final stages of hiring Roberto Martínez as next coach
✔ espn: 45 items (45 dated), newest 2026-12-18 21:12 Tehran; sports: other=20, american_football=11, football=6
    · CFP first-round megapreview: What you need to know for all 4 games
    · Kirk Ferentz gets his moment in the sun
✔ sky-sports: 20 items (20 dated), newest 2026-12-18 21:15 Tehran; sports: other=7, football=6, cricket=4
    · Hull City under investigation by Independent Football Regulator
    · Arsenal Women appoint Cushing
✔ bbc-football: 50 items (50 dated), newest 2026-12-18 20:49 Tehran; sports: football=50
    · Why Arsenal spent £850k to make Cushing head coach
    · Nyoni - the teenage midfielder who saved Liverpool a fortune
✔ guardian-football: 50 items (50 dated), newest 2026-12-18 21:43 Tehran; sports: football=50
    · Nick Cushing targets trophies after being appointed Arsenal Women head coach
    · Frank rages at ‘14 matches in 45 days’; Endrick seeks Madrid exit; WCL draw: football – li
✔ espn-soccer: 22 items (22 dated), newest 2026-12-18 21:14 Tehran; sports: football=22
    · Sources: Martínez near deal to replace Pochettino as USMNT coach
    · Pochettino: Transfers not 'the only way' to save Man United
✖ uefa [inactive]: FeedParseError: SAXParseException: <unknown>:46:333: mismatched tag
✔ espn-nba: 18 items (18 dated), newest 2026-12-18 16:59 Tehran; sports: basketball=18
    · NBA trade intel: Execs on Nuggets-Clippers deal, Cavs' options
    · Trade deadline: Next steps for Denver, LA and every team
✔ bbc-basketball: 17 items (17 dated), newest 2026-12-10 00:27 Tehran; sports: basketball=17
    · Former NBA star Malik Beasley pleads guilty in sports betting case
    · Trump given NBA championship ring by Knicks owner
✔ bbc-tennis: 50 items (50 dated), newest 2026-12-16 09:32 Tehran; sports: tennis=50
    · Former tennis chief banned for 18 years for match-fixing
    · Cruz Hewitt - son of Lleyton - given Australian Open wildcard
✔ espn-tennis: 22 items (22 dated), newest 2026-12-16 15:36 Tehran; sports: tennis=22
    · Former Croatian tennis CEO banned 18 years for giving corrupt wild cards
    · Cruz Hewitt, son of Lleyton, gets Australian Open wild card
✔ bbc-formula1: 49 items (49 dated), newest 2026-12-18 13:53 Tehran; sports: formula1=49
    · Ferrari fire head of track engineering Togninalli
    · Ferrari want 'confident humility' from new team boss
✔ formula1-com: 10 items (0 dated), newest undated Tehran; sports: formula1=10
    · Eddie Irvine on Ferrari, Leclerc vs Hamilton and Antonelli
    · REVEALED: Your favourite race from a thrilling 2026 F1 season
    ⚠ malformed but usable: CharacterEncodingOverride: document declared as us-ascii, but parsed as utf-8
✔ autosport-f1: 50 items (50 dated), newest 2026-12-18 12:50 Tehran; sports: formula1=50
    · Key Ferrari F1 engineer Togninalli departs Maranello
    · Mercedes highlighted F1 2026 as "our year" during ground-effect struggles
✔ motorsport-motogp: 50 items (50 dated), newest 2026-12-18 19:54 Tehran; sports: motogp=50
    · The moment Marc Marquez changed his approach to MotoGP in 2026
    · How once-erratic Pedro Acosta became one of the most reliable riders on the grid
✔ crash-motogp: 50 items (50 dated), newest 2026-12-18 17:30 Tehran; sports: motogp=49, formula1=1
    · Pecco Bagnaia reflects on “reluctant” end to Ducati MotoGP stint
    · Yamaha reflects on “very tough” V4 MotoGP season: “We had lost all the data”
✔ bbc-boxing: 43 items (43 dated), newest 2026-12-18 12:41 Tehran; sports: boxing=43
    · Arthur boys look to follow dad's footsteps to boxing summit
    · I've always been called slow & now I know why - Joyce
✖ mma-fighting [inactive]: FetchError: http_status: HTTP 404
✔ espn-mma: 21 items (21 dated), newest 2026-12-17 17:42 Tehran; sports: mma=21
    · MMA pound-for-pound rankings: Alex Pereira rises after KO victory
    · Divisional rankings: Diego Lopes strengthens his case as a lightweight contender
✔ bbc-athletics: 45 items (45 dated), newest 2026-12-15 15:13 Tehran; sports: athletics=45
    · The teen sprinter whose unusual style went viral
    · Kerr named athlete of the year at Scottish Sports Awards
✔ bbc-cycling: 19 items (19 dated), newest 2026-12-16 19:12 Tehran; sports: cycling=19
    · Lack of response to Tarling death unbearable, says father
    · Welsh cycling unhappy at initial Commonwealths omission
✔ cyclingnews: 50 items (50 dated), newest 2026-12-18 20:38 Tehran; sports: cycling=50
    · Paul Seixas welcome at UAE 'if he's going to be a good boy' says Tadej Pogačar
    · How to watch Mathieu van der Poel and Wout van Aert's cyclo-cross return at the UCI Cyclo-
✔ swimswam: 10 items (10 dated), newest 2026-12-18 20:50 Tehran; sports: swimming=10
    · Winter Juniors Qualifier Delaney Snodgrass Becomes First Verbal Commit In Duquesne’s Class
    · 2026 ISL All-Star Match: Douglass, Walsh & Smith Put U.S. Women In Driver’s Seat
✔ bbc-cricket: 31 items (31 dated), newest 2026-12-18 21:11 Tehran; sports: cricket=31
    · Superb England take charge of first Test in SA
    · Middlesex & Cornish guilty of conduct breaches against female staff
✔ espncricinfo: 50 items (50 dated), newest 2026-12-18 21:42 Tehran; sports: cricket=50
    · Baker looks forward to 'phenomenal' IPL learnings ahead of the 2027 Ashes
    · England in control after Baker spearheads ruthless bowling display
✔ bbc-golf: 29 items (29 dated), newest 2026-12-17 14:14 Tehran; sports: golf=29
    · McIlroy goes close to hole-in-one with putter
    · Scheffler equals Woods record with fifth PGA Tour award
✔ espn-nfl: 28 items (28 dated), newest 2026-12-18 20:56 Tehran; sports: american_football=28
    · Pancakes, a broken helmet and the art of being a physical WR
    · Jaguars QB Lawrence remains in concussion protocol, won't play vs. Texans
✔ espn-mlb: 20 items (20 dated), newest 2026-12-18 16:07 Tehran; sports: baseball=20
    · State of the AL Central: Is Cleveland still the class of a close division?
    · AL East: Judge an MVP? Blue Jays bounce back?
✔ espn-nhl: 13 items (13 dated), newest 2026-12-18 20:46 Tehran; sports: ice_hockey=13
    · Five logical trades that we'd love to see: Karlsson, Michkov, O'Reilly on the move
    · Power Rankings: A lucky or unlucky player for all 32 teams
✔ hltv: 10 items (10 dated), newest 2026-12-18 21:01 Tehran; sports: esports=10
    · Lekr0 retires and transitions to coaching
    · Short news: Week 48
✖ varzesh3 [inactive]: robots.txt: robots.txt unreachable (blocked)
✖ isna-sport [inactive]: robots.txt: robots.txt unreachable (timeout)

29 ok, 4 failed (of 33)
```
