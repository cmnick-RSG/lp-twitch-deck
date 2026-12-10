"""
Competitor coverage scanner — DAILY.

For each competitor game (SullyGnome), find channels that streamed it in the last
day with peak concurrent viewers >= THRESHOLD and followers >= MIN_FOLL, skipping
Russian-language channels (EXCLUDE_LANGS), enrich each with contact email + social
links (Twitch GraphQL panels/socials), DEDUP against the whole MasterCRM AND the outreach book
(every tab — skip anyone already a contact anywhere), and append the new ones to the
"Competitor Coverage" tab. Channels WITHOUT a profile email are never added.

Fully autonomous: service-account auth (env GCP_SA_KEY in CI, or local key file).
"""
from __future__ import annotations

import glob
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

from urllib.parse import quote

import requests
import gspread
from google.oauth2.service_account import Credentials

# ---- config ----------------------------------------------------------------
SHEET_ID = "11x1FDXRGDZIKuyakmEjt2C5LrXC1-42K9eDdXkyTKuQ"      # MasterCRM
# Outreach book. Dedup MUST cover it too: contacts live there that never reach
# MasterCRM (DS invitees, journalists, UA lists...). Without it the scanner keeps
# re-adding them to Competitor Coverage as "new" every run.
EA_SHEET_ID = "1Vc3neddP-H0ANxKk96cDNm8HoIPz03fA6hilX3CXuxY"
TAB = "Competitor Coverage"
CHECKPOINT = os.environ.get("LP_CHECKPOINT", "competitor_scan_rows.json")
THRESHOLD = int(os.environ.get("LP_COMP_MIN", "50"))   # peak in the game: cheap paging cutoff
# Nikita 2026-12-09: qualify by the channel's AVERAGE viewers, 50+ = 30-day all-games
# average (SullyGnome channeltables/games, channelviewtime / channelstreamtime).
AVG_MIN = int(os.environ.get("LP_AVG_MIN", "50"))
MIN_FOLL = int(os.environ.get("LP_MIN_FOLLOWERS", "1000"))  # drop fake/botted low-follower channels
# languages we no longer source into the CRM (SullyGnome `language` field, lowercased).
# NOTE: "russian" only — Ukrainian is a separate language and is NOT excluded.
EXCLUDE_LANGS = {"russian"}
# languages we flag visually in the sheet (SullyGnome `language`, lowercased) ->
# row gets a tinted background so they stand out at a glance. Ukrainian = blue.
HIGHLIGHT_LANGS = {"ukrainian": "CFE2F3"}
# SullyGnome day window: 1 = last day (normal daily run). Override LP_SCAN_WINDOW=7
# for a one-off weekly backfill (e.g. when seeding newly-added competitor games).
SCAN_WINDOW = int(os.environ.get("LP_SCAN_WINDOW", "1"))
# optional: restrict a run to specific SullyGnome game ids (comma/space separated).
# empty = scan all GAMES. Used for targeted backfills of just the new competitors.
_ONLY_RAW = [x for x in re.split(r"[,\s]+", os.environ.get("LP_ONLY_GAMES", "")) if x]
ONLY_GAMES = [int(x) for x in _ONLY_RAW]   # ordered: a cut-short sweep does these first
STATUSES = ["Not contacted", "Contacted", "Keys Given (PT)", "Keys Given (Playtest)"]
try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Kyiv")
except Exception:  # noqa: BLE001  (no tzdata locally — Kyiv is UTC+3 in summer)
    TZ = timezone(timedelta(hours=3))
# competitor games: SullyGnome numeric id -> display name (name is used url-encoded)
GAMES = {
    164411: "Content Warning", 196063: "PEAK", 203585: "Gamble With Your Friends",
    115691: "Escape the Backrooms", 211429: "Burglin' Gnomes", 151427: "Lethal Company",
    218831: "Funnel Runners", 210742: "Pratfall", 214291: "Forest Escape: Last Train",
    221410: "Meowgic", 201544: "YAPYAP", 186876: "R.E.P.O.",
    221608: "Grain Rot", 211693: "Dig Dig Die",
    206127: "RV There Yet?", 184245: "Schedule I",
    197572: "Shift at Midnight", 58977: "Phasmophobia", 224047: "Bombanana!",
    212609: "Project: Doors", 223542: "Meccha Chameleon",
    227154: "Machine Party", 214411: "Super Battle Golf",
    126390: "Backrooms: Escape Together", 228970: "How to Fish",
    192898: "MIMESIS", 224185: "Cat Mail Co.", 205721: "Far Far West",
    105461: "Palworld", 220677: "Librarian: Tidy Up the Arcane Library!",
    218839: "Friendly Steps", 184398: "A Game About Digging A Hole",
    222879: "A Game About Chopping Trees",
    # Four is a Party 2025 (Daedalic co-op event) — added 2026-09-02
    21076: "Golf With Your Friends",
    223143: "The Mound: Omen of Cthulhu",
    185351: "Guilty as Sock!",
    181873: "The Headliners",
    150543: "Make Way",
    132676: "Solarpunk",
    125558: "King of the Castle",
    # added 2026-09-04
    197799: "Among Us",          # Twitch 919012536 - duplicate category, catches mis-clicks
    47418: "Among Us (main)",    # Twitch 510218 - the real 2018 game
    170262: "Chained Together",
    220086: "Bills Must Be Paid",
    210185: "Big Walk",
    # added 2026-09-11
    214435: "WheelMates",
    81530: "It Takes Two",
    185236: "Split Fiction",
    227589: "Shady Job",
    # added 2026-09-11 (batch 2)
    1695: "Gang Beasts",
    173729: "Supermarket Together",
    58724: "Party Animals",
    # added 2026-09-11 (batch 3)
    209003: "Project P.I.T.T.",
    # added 2026-09-23 - Twitch category 1063058051
    222559: "Sitting Ducks",
    # added 2026-10-27 (Steam apps 5335510, 4349200, 1454400, 5208630)
    234221: "Moon Sweepers",     # Twitch 195574289
    227832: "Probably Stolen",   # Twitch 366412048 - demo streams land here
    1996: "Cookie Clicker",      # Twitch 324573 - the 650600069 duplicate is empty
    232445: "Fart Together",     # Twitch 321313344 - demo streams land here
    # added 2026-10-27 - picked from MasterCRM "Bundles": co-op horror / party chaos
    # games with >= 8 qualifying channels in 30 days that were not yet in our books
    222765: "Invokyr",
    59667: "The Outlast Trials",
    207990: "Fears to Fathom - Scratch Creek",
    46245: "Pummel Party",
    225624: "Dawson Oaks Trailer Park",
    136801: "Demonologist",
    43758: "Overcooked! 2",
    55155: "Sons of the Forest",
    229476: "the cabin game",
    194988: "GONE Fishing",      # Twitch 253234167; 1377029155 is a 1979 BASIC game
    67039: "DEVOUR",             # the 100621 duplicate is empty
    170927: "Species: Unknown",
    230450: "Dumb Ways to Build",
    161273: "The Other Side",    # Twitch 618479630, the 2025 ghost-hunting co-op
    180198: "Cursed Companions",
    # added 2026-10-27 (Steam 4312190) - Twitch 1207887450; 16603 "Crack" is a 1988 game
    232777: "CRACK",
    # added 2026-11-10 - Playrooms (Steam 5037510, Twitch 1046135592),
    # Worst Class Ever (Steam 5175310, Twitch 1079429381; no streams yet on release day)
    232932: "Playrooms",
    236012: "Worst Class Ever",
    # added 2026-12-04 - 18 releases 12.10-06.12 picked by 30d SullyGnome yield (SteamDB weekly peaks)
    229426: 'Exterminauts',  # co-op PvE shooter, beta
    235488: 'No Asteroids',
    234805: 'One More Lawn',
    233526: 'Finals Week',  # SullyGnome name has a trailing space; the API ignores it
    231900: 'just volleyball',
    236491: 'How They Built the Pyramids',
    219250: 'We Were Here Tomorrow',
    226689: 'S.O.N.A.R.: Submarine Operators Not Actually Ready',
    210215: 'Rat Game',  # Twitch 2093091237, released 2026-10-30
    210334: 'Scam Line',
    206499: 'Nomad Drive',
    235426: 'Potato Please',
    205404: 'Casualties: Unknown',
    236400: 'SHRED A BILLION',
    230548: 'Find the Needle',  # Twitch 1458901309, not 'One in Ten Million'
    211850: 'DREADMOOR',
    187257: 'Am I Nima',
    234056: "Can 'Em All",
    # added 2026-12-09 - Nikita's picks (SteamDB) + notable calendar releases 30.11-09.12
    238138: 'Lost Bitcoin',
    237853: 'SCRAPSCRAP',
    232474: 'Hela: Of Mice & Magic',
    194703: 'Blind Descent',
    236500: 'Dirt Town',
    227350: 'Guns of Eschaton',
}
HEADER = ["Capture date", "Competitor game", "Streamer", "Peak viewers",
          "Followers", "Email", "Socials", "Status"]

# distinct pastel per competitor game (hex) — quick visual grouping in column B
GAME_COLORS = {
    "Content Warning": "FADAD5", "PEAK": "FFF2CC", "Gamble With Your Friends": "D9EAD3",
    "Escape the Backrooms": "D0E0E3", "Burglin' Gnomes": "EAD1DC", "Lethal Company": "FCE5CD",
    "Funnel Runners": "CFE2F3", "Pratfall": "D9D2E9", "Forest Escape: Last Train": "B6D7A8",
    "Meowgic": "FCE1F0", "YAPYAP": "E6F0C8", "R.E.P.O.": "F4CCCC",
    "Grain Rot": "F9CB9C", "Dig Dig Die": "B4A7D6",
    "RV There Yet?": "A4C2F4", "Schedule I": "FFE599",
    "Shift at Midnight": "D7A9E3", "Phasmophobia": "C9DAF8", "Bombanana!": "FCD5CE",
    "Project: Doors": "B7E1CD", "Meccha Chameleon": "E1D5E7",
    "Machine Party": "FFD966", "Super Battle Golf": "A2C4C9",
    "Backrooms: Escape Together": "DD9EBD", "How to Fish": "A6E3E9",
    "MIMESIS": "D5A6BD", "Cat Mail Co.": "FFE0B2", "Far Far West": "E8C1A0",
    "Palworld": "C5E1A5", "Librarian: Tidy Up the Arcane Library!": "B3E5FC",
    "Friendly Steps": "F8BBD0", "A Game About Digging A Hole": "D7CCC8",
    "A Game About Chopping Trees": "DCEDC8",
    "Golf With Your Friends": "FFCDD2",
    "The Mound: Omen of Cthulhu": "C5CAE9",
    "Guilty as Sock!": "FFF9C4",
    "The Headliners": "B2DFDB",
    "Make Way": "F0C0A8",
    "Solarpunk": "AED581",
    "King of the Castle": "E1BEE7",
    "Among Us": "FFAB91",
    "Among Us (main)": "FF8A65",
    "Chained Together": "9FA8DA",
    "Bills Must Be Paid": "80CBC4",
    "Big Walk": "BCAAA4",
    "WheelMates": "FFE082",
    "It Takes Two": "EF9A9A",
    "Split Fiction": "90CAF9",
    "Shady Job": "B39DDB",
    "Gang Beasts": "EC407A",
    "Supermarket Together": "5C6BC0",
    "Party Animals": "66BB6A",
    "Project P.I.T.T.": "42A5F5",
    "Sitting Ducks": "80DEEA",
    "Moon Sweepers": "B0BEC5",
    "Probably Stolen": "CE93D8",
    "Cookie Clicker": "BCAAA4",
    "Fart Together": "C5E1A5",
    "Invokyr": "7E57C2",
    "The Outlast Trials": "8D6E63",
    "Fears to Fathom - Scratch Creek": "A1887F",
    "Pummel Party": "FFB74D",
    "Dawson Oaks Trailer Park": "DCE775",
    "Demonologist": "E57373",
    "Overcooked! 2": "4FC3F7",
    "Sons of the Forest": "81C784",
    "the cabin game": "FFD54F",
    "GONE Fishing": "4DB6AC",
    "DEVOUR": "F06292",
    "Species: Unknown": "9575CD",
    "Dumb Ways to Build": "FF8A65",
    "The Other Side": "90A4AE",
    "Cursed Companions": "BA68C8",
    "CRACK": "FFE082",
    "Playrooms": "F48FB1",
    "Worst Class Ever": "AED581",
    'Exterminauts': "FFAB91",
    'No Asteroids': "B2EBF2",
    'One More Lawn': "C5E1A5",
    'Finals Week': "FFE0B2",
    'just volleyball': "81D4FA",
    'How They Built the Pyramids': "FFCC80",
    'We Were Here Tomorrow': "CE93D8",
    'S.O.N.A.R.: Submarine Operators Not Actually Ready': "80CBC4",
    'Rat Game': "BCAAA4",
    'Scam Line': "F8BBD0",
    'Nomad Drive': "A5D6A7",
    'Potato Please': "FFF59D",
    'Casualties: Unknown': "B39DDB",
    'SHRED A BILLION': "DCEDC8",
    'Find the Needle': "D7CCC8",
    'DREADMOOR': "90CAF9",
    'Am I Nima': "EF9A9A",
    "Can 'Em All": "E6EE9C",
    'Lost Bitcoin': "F0B27A",
    'SCRAPSCRAP': "AED6F1",
    'Hela: Of Mice & Magic': "D2B4DE",
    'Blind Descent': "A3E4D7",
    'Dirt Town': "F9E79F",
    'Guns of Eschaton': "E59866",
}

SULLY_H = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"),
           "Referer": "https://sullygnome.com/", "X-Requested-With": "XMLHttpRequest",
           "Accept": "application/json, text/javascript, */*; q=0.01"}
GQL_H = {"Client-ID": "kimne78kx3ncx6brgo4mv6wki5h1ko", "Content-Type": "application/json"}
GQL_Q = ("query($l:String!){user(login:$l){displayName description "
         "broadcastSettings{language title} channel{socialMedias{name url}} "
         "panels{__typename ... on DefaultPanel{description linkURL}}}}")
# non-contact "emails" scraped from panels we must never use: Google Calendar feed
# ids (…@group.calendar.google.com), image files, hash-like local parts.
# Declared language is not enough: some Russian channels set their Twitch language
# to EN (serega_pirat, 480k followers, streams titled in Russian, slipped straight
# through EXCLUDE_LANGS). So we also read the script of the profile text.
# Ukrainian and Russian are told apart by letters the other alphabet lacks:
#   і ї є ґ  -> Ukrainian only      ы ъ э -> Russian only
# Cyrillic with no Ukrainian markers is treated as Russian. That errs toward
# dropping a contact rather than mailing a Russian one, which is the safer miss.
CYRILLIC = re.compile(r"[Ѐ-ӿ]")
UA_ONLY = re.compile(r"[іїєґІЇЄҐ]")     # letters Russian and Bulgarian both lack
MIN_CYRILLIC = 8                        # below this it is noise, not a language signal
# Cyrillic languages that are NOT Russian and must never be dropped as such.
CYRILLIC_OK = {"bg", "mk", "sr", "bel", "bul", "srp", "mkd"}


def script_lang(text, declared=""):
    """Guess a channel's real language -> 'ukrainian' | 'russian' | None.

    Declared language wins when it is meaningful: serega_pirat (480k followers)
    labels himself EN and streams in Russian, so we fall back to reading the
    alphabet of his profile text.

    Two traps this avoids, both found in live data:
      * a single Cyrillic char inside a kaomoji or a "中文/русский/English" list is
        not a Russian channel -> require MIN_CYRILLIC characters;
      * Bulgarian is Cyrillic with no Ukrainian letters, so a naive check calls it
        Russian -> trust an explicitly declared Cyrillic-but-not-Russian language.

    Residual risk: a Bulgarian/Macedonian channel that declares EN reads as Russian
    and gets dropped. That is the intended direction to fail — missing a contact
    beats mailing a Russian one.
    """
    d = (declared or "").strip().lower()
    if d in ("uk", "ukr", "ukrainian"):
        return "ukrainian"
    if d in ("ru", "rus", "russian"):
        return "russian"
    if d in CYRILLIC_OK:
        return None
    if len(CYRILLIC.findall(text or "")) < MIN_CYRILLIC:
        return None
    return "ukrainian" if UA_ONLY.search(text) else "russian"


JUNK_EMAIL = re.compile(r"@(group\.)?calendar\.google\.com$|\.(png|jpe?g|gif|webp)$"
                        r"|^[0-9a-f]{20,}@", re.I)

# Agency domains that only ever bounce an autoresponder back at us: mail to them
# is answered by the agency, not the streamer, so the contact is worthless. A
# channel whose ONLY address sits here is treated as having no email at all and
# is skipped (reach it by hand via socials instead).
# Add more with LP_BLOCKED_DOMAINS="a.com,b.net" (env extends this list).
BLOCKED_DOMAINS = {"movdi.mx"}
BLOCKED_DOMAINS |= {d.strip().lower().lstrip("@")
                    for d in os.environ.get("LP_BLOCKED_DOMAINS", "").split(",")
                    if d.strip()}


def blocked_domain(email):
    """True when the address sits on a blocked agency domain (or a subdomain)."""
    dom = str(email or "").rpartition("@")[2].lower()
    return any(dom == b or dom.endswith("." + b) for b in BLOCKED_DOMAINS)


DELAY = float(os.environ.get("LP_DELAY", "1.0"))


def creds():
    scopes = ["https://www.googleapis.com/auth/spreadsheets",
              "https://www.googleapis.com/auth/drive"]
    raw = os.environ.get("GCP_SA_KEY")
    if raw:
        return Credentials.from_service_account_info(json.loads(raw), scopes=scopes)
    key = glob.glob(os.path.join(os.path.dirname(__file__), "*ai-labs-rsg*.json"))
    return Credentials.from_service_account_file(key[0], scopes=scopes)


def channels_last_day(gid, name):
    """Channels that streamed the game in the last SCAN_WINDOW day(s), with peak (maxviewers).

    Retries each page instead of abandoning the game on the first hiccup: a single
    read timeout used to `break` the loop, silently truncating a game's channel list
    and printing one line nobody reads. How to Fish (11k channels) hit that every
    run, so two "catch-up" passes in a row collected the same first 727 rows and
    added nothing. Now a page is retried with backoff, and if it still fails the
    partial result is flagged loudly.
    """
    ne = quote(name, safe="")
    out, start, tot = [], 0, None
    stopped_early = False
    while True:
        # Sort column 5 = maxviewers (peak), descending — verified monotonic. We only
        # keep channels with peak >= THRESHOLD, so once a page ends below it every
        # remaining channel is too and we stop. Over a 365-day window this is the
        # difference between paginating a game's full ~200k roster and just the few
        # thousand that can qualify (2026-09-14: a full 365d/53-game sweep is ~1.95M
        # channels / 19k pages / ~5h + IP-ban risk without this; a tiny fraction with).
        u = (f"https://sullygnome.com/api/tables/gametables/getgamechannels/{SCAN_WINDOW}/{gid}/{ne}"
             f"/0/1/5/desc/{start}/100")
        j = None
        for attempt in range(1, 5):
            try:
                j = requests.get(u, headers=SULLY_H, timeout=45).json()
                break
            except Exception as e:  # noqa: BLE001
                wait = DELAY * attempt * 2
                print(f"    {name}: page @{start} attempt {attempt}/4 failed ({e}); "
                      f"retrying in {wait:.0f}s")
                time.sleep(wait)
        if j is None:
            print(f"    !! {name}: giving up at offset {start} — list is INCOMPLETE "
                  f"({len(out)} of {tot if tot is not None else '?'} fetched)")
            break
        batch = j.get("data", [])
        out.extend(batch)
        if tot is None:
            tot = j.get("recordsTotal", 0)
        start += 100
        # peak-desc: the last row of this page is the smallest peak on it. Once that
        # is below the threshold, the cutoff has been crossed — stop.
        if batch and (batch[-1].get("maxviewers") or 0) < THRESHOLD:
            stopped_early = True
            break
        if not batch or start >= tot:
            break
        time.sleep(DELAY)
    # Only warn about a short read when we did NOT deliberately stop at the cutoff.
    if not stopped_early and tot and len(out) < tot:
        print(f"    WARNING {name}: fetched {len(out)}/{tot} channels")
    return out


def enrich(login):
    """Return (email, socials_string, profile_text) from Twitch GraphQL.

    profile_text is displayName + description + current stream title, used to sniff
    the channel's actual script when its declared language lies.
    """
    try:
        j = requests.post("https://gql.twitch.tv/gql", headers=GQL_H,
                          data=json.dumps({"query": GQL_Q, "variables": {"l": login}}),
                          timeout=20).json()
        u = (j.get("data") or {}).get("user") or {}
        sm = (u.get("channel") or {}).get("socialMedias") or []
        panels = u.get("panels") or []
        ptext = " ".join([(p.get("description") or "") + " " + (p.get("linkURL") or "")
                          for p in panels if p])
        socials = {}
        for s in sm:
            if s.get("url"):
                socials[(s.get("name") or "link").lower()] = s["url"]
        for lk in re.findall(r"https?://[^\s)\]]+", ptext):
            low = lk.lower()
            for k in ("linktr", "linktree", "beacons", "pixie", "discord", "instagram",
                      "twitter", "x.com", "youtube", "youtu.be", "tiktok"):
                if k in low and k not in socials:
                    socials[k] = lk
        emails = sorted(set(emails_in(
                                       (u.get("description") or "") + " " + ptext)))
        # drop non-contact junk: Google Calendar feed ids, image files, hash-like local parts
        emails = [e for e in emails if not JUNK_EMAIL.search(e)]
        bs = u.get("broadcastSettings") or {}
        blob = " ".join([u.get("displayName") or "", u.get("description") or "",
                         bs.get("title") or ""])
        return (emails[0] if emails else "",
                "\n".join(f"{k}: {v}" for k, v in socials.items()), blob)
    except Exception:  # noqa: BLE001
        return "", "", ""


# A creator already in the CRM under a NON-Twitch link was invisible to dedup:
# VEGETTA777 sat in "Palaye Creators" as a YouTube link with a different email, so
# neither the twitch.tv login match nor the email match fired and the scan re-added
# him as a fresh lead (2026-09-04) — a partner-owned contact we must never mail.
# Harvest the handle from any platform URL and compare that to the twitch login.
HANDLE_RE = re.compile(
    r"(?:twitch\.tv|youtube\.com|kick\.com|tiktok\.com|twitter\.com|x\.com|instagram\.com)"
    r"/(?:@|user/|c/|channel/)?([A-Za-z0-9_.\-]{3,30})", re.I)
HANDLE_STOP = {"watch", "channel", "playlist", "results", "embed", "shorts", "feed",
               "about", "videos", "live", "user", "home", "explore", "hashtag",
               "intent", "share", "reel", "stories", "status", "invite"}


def handles(text):
    """Normalised creator handles found in any platform URL inside `text`."""
    out = set()
    for m in HANDLE_RE.findall(text or ""):
        k = re.sub(r"[^a-z0-9]", "", m.lower())
        if k and k not in HANDLE_STOP:
            out.add(k)
    return out


def _hyperlink_logins(sh, tabs=None):
    """Twitch logins from cells' derived hyperlink field (catches rich-text links
    like the Streamer/Name cells we insert). One metadata call for the whole book."""
    out = set()
    try:
        ranges = tabs if tabs is not None else [w.title for w in sh.worksheets()]
        md = sh.fetch_sheet_metadata(params={
            "ranges": ranges, "fields": "sheets/data/rowData/values/hyperlink"})
        for s in md.get("sheets", []):
            for d in s.get("data", []):
                for row in d.get("rowData", []):
                    for v in row.get("values", []):
                        out |= handles(v.get("hyperlink") or "")
    except Exception:  # noqa: BLE001
        pass
    return out


def gs(fn, tries=6, what=""):
    """Google Sheets calls fail with transient 5xx/429s. A single 503 used to kill
    main() at the write step AFTER a multi-hour scrape (2026-09-03: 40 games, ~390k
    channels paginated, then `sh.worksheet(TAB)` 503'd and every collected row was
    lost). Retry with growing backoff instead."""
    for a in range(1, tries + 1):
        try:
            return fn()
        except Exception as e:                                    # noqa: BLE001
            code = getattr(getattr(e, "response", None), "status_code", None)
            transient = code in (429, 500, 502, 503, 504) or "503" in str(e) or "500" in str(e)
            if a == tries or not transient:
                raise
            wait = min(60, 4 * a * a)
            print(f"    sheets{' ' + what if what else ''}: attempt {a}/{tries} "
                  f"failed ({code or str(e)[:40]}); retrying in {wait}s", flush=True)
            time.sleep(wait)


# ---- email extraction -------------------------------------------------------
# Two bugs bit us here, both from a too-permissive pattern (found 2026-09-11 when
# a send bounced off OCrayyyGaming@gmail.comrawr):
#   1. `\w` is Unicode-aware in Python, so a bio reading "聯絡信箱twitch.ray4013@gmail.com"
#      yielded the CJK prefix as part of the local part.
#   2. the TLD was `[a-z]{2,}` with no upper bound, so "gmail.com" followed by glued
#      text ("...@gmail.comrawr", "@gmail.comkick", "@outlook.compfp") matched whole.
# Hence: ASCII-only classes, and the TLD validated against the IANA list. When the
# TLD is unknown but starts with a real one and the leftover is >= 2 chars, it is
# glued text and gets trimmed; a 1-char leftover is left alone because that is far
# more likely a human typo (gmail.con) than our parsing.
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}")


def _load_tlds():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "tlds.txt"),
                  encoding="utf-8") as fh:
            return frozenset(l.strip().lower() for l in fh if l.strip())
    except Exception:  # noqa: BLE001
        return frozenset()


TLDS = _load_tlds()


def clean_email(raw):
    """Pull one well-formed address out of `raw`, or None."""
    m = EMAIL_RE.search(str(raw or ""))
    if not m:
        return None
    e = m.group(0).strip(".,;:-").lower()
    local, _, domain = e.partition("@")
    if not local or "." not in domain:
        return None
    head, _, tld = domain.rpartition(".")
    if TLDS and tld not in TLDS:
        cands = [tld[:n] for n in range(2, len(tld)) if tld[:n] in TLDS]
        if not cands:
            return None
        best = max(cands, key=len)
        if len(tld) - len(best) < 2:
            return None                      # 1 leftover char - a typo, not our glue
        e = local + "@" + head + "." + best
    if JUNK_EMAIL.search(e) or blocked_domain(e):
        return None
    return e


def emails_in(text):
    """Every distinct well-formed address in `text`."""
    out = []
    for m in EMAIL_RE.finditer(str(text or "")):
        e = clean_email(m.group(0))
        if e and e not in out:
            out.append(e)
    return out

# ---- deep email mining ------------------------------------------------------
# Only 27% of channels new to us carry an email on Twitch; 70% carry none but do
# link a linktree / X / personal site (measured 2026-09-10 over 260 channels).
# Mining those links recovered 283 contacts in one 7-day sweep - including shroud
# (11.3M followers), Rakin (1.7M) and Jay3 (897k), all of whom we had been silently
# dropping for months. X alone supplied 200 of the 283: it serves og:description,
# bio and all, to a plain GET, and the Twitterbot UA gets a 26KB page instead of
# 198KB. Set LP_DEEP_EMAIL=0 to switch this off (e.g. if CI's IP starts getting 403s).
DEEP_EMAIL = os.environ.get("LP_DEEP_EMAIL", "1") == "1"
WEB_UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"),
          "Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-US,en;q=0.9"}
X_UA = {"User-Agent": "Twitterbot/1.0", "Accept": "text/html"}
URL_RE = re.compile(r"https?://[^\s|,)\"']+", re.I)
X_HOST = re.compile(r"^https?://(www\.)?(x|twitter)\.com/", re.I)
# these never hand an email to a plain fetch - don't waste the request
DEAD_HOST = re.compile(r"(instagram\.com|tiktok\.com|discord\.(gg|com)|t\.me|telegram|"
                       r"facebook\.com|reddit\.com|twitch\.tv|youtube\.com|youtu\.be|spotify|"
                       r"steamcommunity|throne\.com|amazon\.|tipeee|streamlabs|streamelements|"
                       r"ko-fi|patreon|paypal|donationalerts|beacons\.ai|allmylinks)", re.I)
BIO_HOST = re.compile(r"(linktr\.ee|solo\.to|carrd\.co|bio\.link|lit\.link|linkr\.bio|"
                      r"campsite\.bio|lnk\.bio|link\.me|bsky\.app)", re.I)
# an address counts only if it is plausibly THE CREATOR'S. Without this the first
# pass happily returned your@email.com, example@wallhack.com, the aggregator's own
# business@backloggd.com and a courier's 711ec@sp88.com - 5 junk out of 11.
CONSUMER_MAIL = re.compile(r"@(gmail|googlemail|outlook|hotmail|live|msn|yahoo|ymail|proton"
                           r"|protonmail|pm\.me|icloud|me\.com|aol|gmx|web\.de|mail\.ru|yandex"
                           r"|zoho|fastmail|tutanota|seznam|naver|daum|qq\.com|163\.com|126\.com"
                           r"|bk\.ru|inbox\.|list\.ru|freenet|t-online)\.", re.I)
PLACEHOLDER_MAIL = re.compile(r"^(example|your|youremail|email|e?mail|name|username|user|test"
                              r"|sample|demo|firstname|lastname|foo|bar|xxx|none|address)@"
                              r"|@(example|domain|yourdomain|email|test|sentry|wixpress|godaddy"
                              r"|squarespace|shopify|crowdcontrol|streamlabs|streamelements"
                              r"|backloggd|throne)\.", re.I)


def _name_tokens(*names):
    out = set()
    for n in names:
        low = str(n or "").lower()
        k = re.sub(r"[^a-z0-9]", "", low)
        if len(k) >= 4:
            out.add(k)
            stem = k.rstrip("0123456789")        # "peereira7" -> "peereira"
            if len(stem) >= 4:
                out.add(stem)
        for piece in re.split(r"[^a-z0-9]+", low):
            if len(piece) >= 4:
                out.add(piece)
    return out


def _mail_score(email, toks):
    """3 = personal mailbox that also matches the channel name, 2 = one of the two."""
    if PLACEHOLDER_MAIL.search(email) or JUNK_EMAIL.search(email):
        return 0
    flat = re.sub(r"[^a-z0-9]", "", email.lower())
    local = re.sub(r"[^a-z0-9]", "", email.split("@", 1)[0].lower())
    # match both ways: the channel name inside the address (aciixx@streamermerch.de)
    # and the address inside the channel name (peereira@... for channel peereira7)
    named = (any(t in flat for t in toks)
             or (len(local) >= 4 and any(local in t for t in toks)))
    consumer = bool(CONSUMER_MAIL.search(email))
    return 3 if (consumer and named) else (2 if (consumer or named) else 0)


def _mail_candidates(text, toks):
    """Scored (score, email) pairs (score >= 2 only) found in `text`."""
    out = []
    for e in set(emails_in(text)):
        if len(e) > 80 or re.search(r"\.(png|jpe?g|gif|svg|webp|css|js)$", e):
            continue
        s = _mail_score(e, toks)
        if s >= 2:
            out.append((s, e))
    return out


FETCH_TIMEOUT = float(os.environ.get("LP_FETCH_TIMEOUT", "12"))


def _get(url, timeout=None):
    try:
        r = requests.get(url, headers=(X_UA if X_HOST.search(url) else WEB_UA),
                         timeout=timeout or FETCH_TIMEOUT, allow_redirects=True)
        return r.text if r.status_code == 200 else None
    except Exception:  # noqa: BLE001
        return None


def deep_email(socials, login, display):
    """Dig an email out of the channel's own links when Twitch shows none.

    Collects candidates across ALL sources and keeps the highest-scoring one, rather
    than returning the first link that yields anything. A name-matched consumer
    mailbox (score 3) always beats a bare consumer mailbox (score 2), even if the
    bare one appears on an earlier link. Without this, maple_1206 (阿楓轟炸,
    "maple bombing") was mailed at yatzi2733@gmail.com — a consumer address scraped
    off a shared bio-link page, scored 2 — while its real address maplebomb1206@gmail.com
    (score 3, matches the name) sat on lit.link and lost the race (2026-09-11).
    Only a perfect score-3 short-circuits; a score-2 is returned solely as a
    last resort after every source is checked.
    """
    if not DEEP_EMAIL or not socials:
        return None
    toks = _name_tokens(login, display)
    best = [0, None]  # [score, email]

    def consider(text):
        for s, e in _mail_candidates(text, toks):
            # equal score: a business-style inbox beats a personal one
            # (letsgameitoutbusiness@ over letsgameitout@ in the same description)
            if s > best[0] or (s == best[0] and BIZ_MAIL.search(e)
                                and not BIZ_MAIL.search(best[1] or "")):
                best[0], best[1] = s, e
        return best[0] >= 3

    m = re.search(r"mailto:(\S+)", socials, re.I)
    if m:
        hit = clean_email(m.group(1))
        if hit:
            s = _mail_score(hit, toks)
            if s > best[0]:
                best[0], best[1] = s, hit
    if best[0] < 3:
        consider(socials)
    if best[0] < 3:
        urls = [u.rstrip(".,)") for u in URL_RE.findall(socials) if not DEAD_HOST.search(u)]
        urls.sort(key=lambda x: 0 if BIO_HOST.search(x) else (1 if X_HOST.search(x) else 2))
        for u in urls[:4]:
            page = _get(u)
            time.sleep(0.4)
            if page and consider(page):
                break
            if best[0] < 3 and not BIO_HOST.search(u) and not X_HOST.search(u):
                base = re.match(r"(https?://[^/]+)", u)
                if base:
                    for path in ("/contact", "/about"):
                        page = _get(base.group(1) + path)
                        time.sleep(0.2)
                        if page and consider(page):
                            break
            if best[0] >= 3:
                break
    if best[0] < 3:
        # YouTube channel description (public text; the hidden "business email" behind
        # YouTube's CAPTCHA is never touched). Added 2026-10-27: on 366 qualifying
        # channels the steps above had missed, this found 14 more addresses.
        for u in YT_URL.findall(socials)[:2]:
            if consider(_yt_description(u)):
                break
            time.sleep(0.6)
    return best[1] if best[0] >= 2 else None


BIZ_MAIL = re.compile(r"business|biz|collab|contact|partner|sponsor|negocio|contato|work|booking|mgmt|management|pr@", re.I)
YT_URL = re.compile(r"https?://(?:www\.|m\.)?youtube\.com/[^\s,;|]+", re.I)
_YT_DESC = re.compile(r'"description":"((?:[^"\\]|\\.)*)"')


def _yt_description(url):
    """Public description of a YouTube channel ('' if unreadable).

    The page loads with a plain GET (consent cookie avoids the EU interstitial). The
    first "channelMetadataRenderer" in the HTML is only a list of type names, so look
    for the object form, then the schema.org Person block, then og:description.
    """
    u = re.sub(r"/(videos|featured|shorts|streams|about|live)/?$", "", url.split("?")[0].rstrip("/"))
    try:
        r = requests.get(u, headers=WEB_UA, cookies={"CONSENT": "YES+cb", "SOCS": "CAI"},
                         timeout=FETCH_TIMEOUT)
        t = r.text if r.status_code == 200 else ""
    except Exception:  # noqa: BLE001
        return ""
    i = t.find('"channelMetadataRenderer":{')
    m = _YT_DESC.search(t, i) if i >= 0 else None
    if not m or (i >= 0 and m.start() - i > 20000):
        m = _YT_DESC.search(t)
    if m:
        try:
            return json.loads('"' + m.group(1) + '"')
        except Exception:  # noqa: BLE001
            return m.group(1)
    m = re.search(r'<meta property="og:description" content="([^"]*)"', t)
    return m.group(1) if m else ""

def crm_seen(*books):
    """Every creator handle + email already present in ANY tab of the given books.

    Read cells as FORMULA so twitch.tv URLs inside HYPERLINK() formulas are exposed,
    and harvest each book's derived hyperlink field as well so inserted rich-text
    links dedup too. Pass both MasterCRM and the outreach book — a contact that
    exists in either one must not be re-added.
    """
    logins, emails = set(), set()
    for sh in books:
        for w in sh.worksheets():
            # One read per tab across two big books trips the 60 reads/min quota
            # (shared with the dashboard jobs): the 09:00 scan died on a 429 here
            # most days in Dec 2026. Retry with backoff and pace the reads.
            vals = gs(lambda: w.get_values(value_render_option="FORMULA"),
                      tries=8, what=f"read '{w.title}'")
            time.sleep(1.5)
            text = "\n".join("\t".join(str(c) for c in r) for r in vals).lower()
            logins |= handles(text)
            emails |= set(emails_in(text))
        logins |= gs(lambda: _hyperlink_logins(sh), tries=8, what="hyperlinks")
    return logins, emails


def link_streamer(sh, gid, start_row0, pairs):
    """Write column C rows as real clickable links (name -> channel URL),
    styled bold + underlined blue so they read as links."""
    accent = _rgb(11, 87, 208)
    rowdata = [{"values": [{
        "userEnteredValue": {"stringValue": name},
        "userEnteredFormat": {"textFormat": {
            "bold": True, "underline": True, "foregroundColor": accent,
            "fontSize": 10, "link": {"uri": url}}}}]} for name, url in pairs]
    sh.batch_update({"requests": [{"updateCells": {
        "range": {"sheetId": gid, "startRowIndex": start_row0,
                  "endRowIndex": start_row0 + len(pairs),
                  "startColumnIndex": 2, "endColumnIndex": 3},
        "rows": rowdata,
        "fields": "userEnteredValue,userEnteredFormat.textFormat"}}]})


def _rgb(r, g, b):
    return {"red": r / 255, "green": g / 255, "blue": b / 255}


def _hex(h):
    return _rgb(int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def beautify(sh, cc):
    """Presentable, idempotent styling: frozen colored header, zebra rows,
    per-game color, peak gradient, wrapped socials, a Status dropdown with
    colored states, thousands separators, sensible widths. Re-applied safely
    every run (old bandings + conditional-format rules are cleared first)."""
    gid = cc.id
    n = len(cc.get_all_values()) or 1
    NC = len(HEADER)  # 8
    W = [105, 180, 160, 90, 100, 240, 430, 130]  # per-column pixel widths
    HEADER_BG = _hex("1B2A4A")       # deep indigo
    WHITE = _rgb(255, 255, 255)
    BAND_A = _rgb(255, 255, 255)
    BAND_B = _hex("EEF3FB")          # very light blue-gray

    meta = sh.fetch_sheet_metadata()
    old_bandings, n_cf = [], 0
    for s in meta.get("sheets", []):
        if s.get("properties", {}).get("sheetId") == gid:
            old_bandings = [b["bandedRangeId"] for b in s.get("bandedRanges", [])]
            n_cf = len(s.get("conditionalFormats", []))

    reqs = [{"updateSheetProperties": {
        "properties": {"sheetId": gid, "gridProperties": {"frozenRowCount": 1}},
        "fields": "gridProperties.frozenRowCount"}}]
    reqs += [{"deleteBanding": {"bandedRangeId": b}} for b in old_bandings]
    reqs += [{"deleteConditionalFormatRule": {"sheetId": gid, "index": 0}}
             for _ in range(n_cf)]
    reqs.append({"addBanding": {"bandedRange": {
        "range": {"sheetId": gid, "startRowIndex": 0, "endRowIndex": n,
                  "startColumnIndex": 0, "endColumnIndex": NC},
        "rowProperties": {"headerColor": HEADER_BG, "firstBandColor": BAND_A,
                          "secondBandColor": BAND_B}}}})
    # header row
    reqs.append({"repeatCell": {
        "range": {"sheetId": gid, "startRowIndex": 0, "endRowIndex": 1,
                  "startColumnIndex": 0, "endColumnIndex": NC},
        "cell": {"userEnteredFormat": {
            "backgroundColor": HEADER_BG, "horizontalAlignment": "CENTER",
            "verticalAlignment": "MIDDLE", "wrapStrategy": "WRAP",
            "textFormat": {"foregroundColor": WHITE, "bold": True, "fontSize": 11}}},
        "fields": "userEnteredFormat(backgroundColor,horizontalAlignment,verticalAlignment,wrapStrategy,textFormat)"}})
    reqs.append({"updateDimensionProperties": {
        "range": {"sheetId": gid, "dimension": "ROWS", "startIndex": 0, "endIndex": 1},
        "properties": {"pixelSize": 40}, "fields": "pixelSize"}})
    for i, w in enumerate(W):
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": gid, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
            "properties": {"pixelSize": w}, "fields": "pixelSize"}})

    def rng(c0, c1):
        return {"sheetId": gid, "startRowIndex": 1, "endRowIndex": n,
                "startColumnIndex": c0, "endColumnIndex": c1}

    if n > 1:
        # base data format: compact, top-aligned, clipped
        reqs.append({"repeatCell": {"range": rng(0, NC),
            "cell": {"userEnteredFormat": {"verticalAlignment": "TOP",
                     "wrapStrategy": "CLIP", "textFormat": {"fontSize": 10}}},
            "fields": "userEnteredFormat(verticalAlignment,wrapStrategy,textFormat.fontSize)"}})
        # peak + followers: thousands separator, centered
        reqs.append({"repeatCell": {"range": rng(3, 5),
            "cell": {"userEnteredFormat": {
                "numberFormat": {"type": "NUMBER", "pattern": "#,##0"},
                "horizontalAlignment": "CENTER"}},
            "fields": "userEnteredFormat(numberFormat,horizontalAlignment)"}})
        # capture date centered
        reqs.append({"repeatCell": {"range": rng(0, 1),
            "cell": {"userEnteredFormat": {"horizontalAlignment": "CENTER"}},
            "fields": "userEnteredFormat.horizontalAlignment"}})
        # socials: wrap so each link sits on its own line
        reqs.append({"repeatCell": {"range": rng(6, 7),
            "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP"}},
            "fields": "userEnteredFormat.wrapStrategy"}})
        # Status: centered + dropdown validation
        reqs.append({"repeatCell": {"range": rng(7, 8),
            "cell": {"userEnteredFormat": {"horizontalAlignment": "CENTER"}},
            "fields": "userEnteredFormat.horizontalAlignment"}})
        reqs.append({"repeatCell": {"range": rng(7, 8),
            "cell": {"dataValidation": {
                "condition": {"type": "ONE_OF_LIST",
                              "values": [{"userEnteredValue": s} for s in STATUSES]},
                "showCustomUi": True, "strict": False}},
            "fields": "dataValidation"}})
        # per-game color on the game column
        for gname, hexc in GAME_COLORS.items():
            reqs.append({"addConditionalFormatRule": {"index": 0, "rule": {
                "ranges": [rng(1, 2)],
                "booleanRule": {"condition": {"type": "TEXT_EQ",
                                "values": [{"userEnteredValue": gname}]},
                                "format": {"backgroundColor": _hex(hexc)}}}}})
        # peak gradient (light -> strong): highlights the big streams at a glance
        reqs.append({"addConditionalFormatRule": {"index": 0, "rule": {
            "ranges": [rng(3, 4)],
            "gradientRule": {"minpoint": {"color": _hex("FFFFFF"), "type": "MIN"},
                             "midpoint": {"color": _hex("C9DAF8"), "type": "PERCENTILE", "value": "60"},
                             "maxpoint": {"color": _hex("3C78D8"), "type": "MAX"}}}}})
        # Status colors
        reqs.append({"addConditionalFormatRule": {"index": 0, "rule": {
            "ranges": [rng(7, 8)],
            "booleanRule": {"condition": {"type": "TEXT_EQ",
                            "values": [{"userEnteredValue": "Contacted"}]},
                            "format": {"backgroundColor": _hex("B6D7A8"),
                                       "textFormat": {"foregroundColor": _hex("274E13"), "bold": True}}}}}})
        reqs.append({"addConditionalFormatRule": {"index": 0, "rule": {
            "ranges": [rng(7, 8)],
            "booleanRule": {"condition": {"type": "TEXT_EQ",
                            "values": [{"userEnteredValue": "Not contacted"}]},
                            "format": {"backgroundColor": _hex("F4CCCC"),
                                       "textFormat": {"foregroundColor": _hex("990000")}}}}}})
    sh.batch_update({"requests": reqs})


def highlight_langs(sh, cc, start_row0, rows):
    """Tint whole rows whose SullyGnome language is in HIGHLIGHT_LANGS.

    A direct cell background beats the zebra banding beautify() lays down, so the
    flag survives later runs. `rows` carry their language in the last column (it is
    stripped before the values are written to the sheet).
    """
    reqs = []
    for i, r in enumerate(rows):
        colour = HIGHLIGHT_LANGS.get(r[9] if len(r) > 9 else "")
        if not colour:
            continue
        reqs.append({"repeatCell": {
            "range": {"sheetId": cc.id, "startRowIndex": start_row0 + i,
                      "endRowIndex": start_row0 + i + 1,
                      "startColumnIndex": 0, "endColumnIndex": len(HEADER)},
            "cell": {"userEnteredFormat": {"backgroundColor": _hex(colour)}},
            "fields": "userEnteredFormat.backgroundColor"}})
    if not reqs:
        return
    for j in range(0, len(reqs), 400):
        sh.batch_update({"requests": reqs[j:j + 400]})
    print(f"  flagged {len(reqs)} rows by language "
          f"({', '.join(sorted(HIGHLIGHT_LANGS))})")


_AVG_CACHE = {}


def channel_avg_30d(cid):
    """Channel's 30-day average viewers across all games, or None if unknown."""
    if not cid:
        return None
    if cid in _AVG_CACHE:
        return _AVG_CACHE[cid]
    u = f"https://sullygnome.com/api/tables/channeltables/games/30/{cid}/%20/1/2/desc/0/100"
    val = None
    for attempt in range(1, 4):
        try:
            d = requests.get(u, headers=SULLY_H, timeout=45).json().get("data") or []
            if d:
                st = d[0].get("channelstreamtime") or 0
                val = (d[0].get("channelviewtime") or 0) / st if st else None
            break
        except Exception:  # noqa: BLE001
            time.sleep(DELAY * attempt * 2)
    _AVG_CACHE[cid] = val
    return val


def main():
    gc = gspread.authorize(creds())
    sh = gs(lambda: gc.open_by_key(SHEET_ID), what="open MasterCRM")
    try:
        ea = gs(lambda: gc.open_by_key(EA_SHEET_ID), what="open outreach")
    except Exception as e:  # noqa: BLE001 — never let a dedup source break the run
        print(f"WARN: outreach book unreachable ({e}); deduping against MasterCRM only")
        ea = None
    seen_logins, seen_emails = crm_seen(*(x for x in (sh, ea) if x))
    src = "MasterCRM + outreach book" if ea else "MasterCRM only"
    print(f"dedup index: {len(seen_logins)} twitch logins, "
          f"{len(seen_emails)} emails ({src})")

    today = datetime.now(TZ).strftime("%Y-%m-%d")
    rows, added_logins = [], set()
    skipped_by_script = 0
    deep_hits = 0
    with requests.Session() as s:
        s.headers.update(SULLY_H)
        order = ([(g, GAMES[g]) for g in ONLY_GAMES if g in GAMES]
                 if ONLY_GAMES else list(GAMES.items()))
        for gid, name in order:
            if False:
                continue
            chans = [c for c in channels_last_day(gid, name)
                     if (c.get("maxviewers") or 0) >= THRESHOLD
                     and (c.get("followers") or 0) >= MIN_FOLL
                     and (c.get("language") or "").strip().lower() not in EXCLUDE_LANGS]
            print(f"  {name}: {len(chans)} channels (>= {THRESHOLD} peak, then 30d avg >= {AVG_MIN}; >= {MIN_FOLL} followers, "
                  f"excl. {'/'.join(sorted(EXCLUDE_LANGS))}, window={SCAN_WINDOW}d)")
            for c in chans:
                login = (c.get("twitchurl") or "").rstrip("/").rsplit("/", 1)[-1].lower()
                if not login or login in seen_logins or login in added_logins:
                    continue
                avg = channel_avg_30d(c.get("id"))
                time.sleep(0.5)
                if avg is None or avg < AVG_MIN:
                    continue  # qualify on the channel's 30d average, not the peak
                email, socials, blob = enrich(login)
                if not email:
                    email = deep_email(socials, login, c.get("displayname"))
                    if email:
                        deep_hits += 1
                if not email:
                    continue  # policy: never add a contact without a profile email
                sniffed = script_lang(blob, c.get("language"))
                if sniffed in EXCLUDE_LANGS:
                    skipped_by_script += 1
                    continue  # declared language lied — the profile text is Russian
                if email.lower() in seen_emails:
                    continue  # same person already a contact by email
                added_logins.add(login)
                # trailing url is stripped before writing; used for the link
                rows.append([today, name, c.get("displayname") or login,
                             c.get("maxviewers"), c.get("followers"), email, socials,
                             "Not contacted", f"https://www.twitch.tv/{login}",
                             sniffed or (c.get("language") or "").strip().lower()])
                time.sleep(0.3)
            time.sleep(DELAY)
            try:
                with open(CHECKPOINT, "w", encoding="utf-8") as fh:
                    json.dump(rows, fh, ensure_ascii=False)
                print(f"    [checkpoint {len(rows)} rows after {name}]", flush=True)
            except Exception as e:                                # noqa: BLE001
                print(f"    !! checkpoint failed: {e}", flush=True)

    rows.sort(key=lambda r: -(r[3] or 0))
    # Persist before touching Sheets: the scrape above costs hours, the write costs
    # seconds, and it is the write that fails. LP_FROM_CHECKPOINT=1 replays this file
    # straight to the sheet with no re-scraping.
    try:
        with open(CHECKPOINT, "w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False)
        print(f"checkpoint: {len(rows)} rows -> {CHECKPOINT}", flush=True)
    except Exception as e:                                        # noqa: BLE001
        print(f"!! could not write checkpoint: {e}", flush=True)
    write_rows(sh, rows, deep_hits)


def write_rows(sh, rows, deep_hits=0):
    cc = gs(lambda: sh.worksheet(TAB), what="open tab")
    # Re-check against the LIVE tab immediately before appending. The dedup index is
    # built at the start of a run and a run can last hours, so anything written to
    # the tab meanwhile is invisible to it. On 2026-09-04 a manual 30-day sweep
    # overlapped the 06:00 CI run: both indexed the tab before either wrote, and five
    # creators (kariithow, AlexiaRaye, Amph, bowuh, NurseRaquel) landed twice. The
    # duplicates never caused a double mailing (the campaign builder dedups by email
    # again) but they left the CRM reading "Not contacted" for people already mailed.
    if rows:
        live = gs(lambda: cc.get_values(value_render_option="FORMULA"), what="recheck")
        blob = chr(10).join(chr(9).join(str(c) for c in r) for r in live)
        have_h = handles(blob)
        have_e = set(emails_in(blob))
        keep = []
        for r in rows:
            login = re.sub(r"[^a-z0-9]", "", str(r[8]).rsplit("/", 1)[-1].lower())
            if login in have_h or str(r[5]).strip().lower() in have_e:
                continue
            keep.append(r)
        if len(keep) != len(rows):
            print("pre-write recheck: dropped %d rows that appeared in the tab while "
                  "this run was in flight" % (len(rows) - len(keep)), flush=True)
        rows = keep
    # Only seed the header on a genuinely empty tab. Nikita renames columns and
    # appends his own (Status EA, Content Status, Status EA EVENT, Date...), and a
    # blind rewrite of A1:H1 silently reverted them every run.
    if not gs(lambda: cc.get_all_values(), what="read tab"):
        gs(lambda: cc.update(values=[HEADER], range_name="A1"), what="header")
    start = len(gs(lambda: cc.get_all_values(), what="read tab"))
    if rows:
        gs(lambda: cc.append_rows([r[:8] for r in rows],
                                  value_input_option="USER_ENTERED"), what="append")
    gs(lambda: beautify(sh, cc), what="beautify")
    if rows:
        gs(lambda: link_streamer(sh, cc.id, start, [(r[2], r[8]) for r in rows]), what="links")
        gs(lambda: highlight_langs(sh, cc, start, rows), what="highlight")
    print(f"\nAppended {len(rows)} NEW competitor streamers to '{TAB}'."
          + (f" ({deep_hits} of them via socials/X mining — no Twitch-profile email)"
             if deep_hits else ""))
    for r in rows[:10]:
        print(f"  {r[1]:24.24} {str(r[2])[:20]:20} peak={r[3]} foll={r[4]} email={'yes' if r[5] else '-'}")


if __name__ == "__main__":
    if os.environ.get("LP_FROM_CHECKPOINT") == "1":
        with open(CHECKPOINT, encoding="utf-8") as fh:
            saved = json.load(fh)
        print(f"replaying {len(saved)} checkpointed rows into '{TAB}' (no scraping)")
        write_rows(gs(lambda: gspread.authorize(creds()).open_by_key(SHEET_ID)), saved)
        print(f"Appended {len(saved)} NEW competitor streamers to '{TAB}'.")
    else:
        main()
