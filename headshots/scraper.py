"""Find players and their headshot URLs on a team roster page.

Handles the layouts most college/high-school athletics sites use:

* Sidearm "classic" list view      (li.sidearm-roster-player)
* Sidearm card view                (li.sidearm-list-card-item)
* Sidearm next-gen / Nuxt sites    (.s-person-card)  - used by many D-I schools
* A generic fallback for other platforms (links to bio pages that contain an
  image, plus schema.org Person JSON-LD)

If a page returns nothing useful and Playwright is installed, the page is
rendered in headless Chromium and parsed again.
"""
from __future__ import annotations

import html as htmllib
import ipaddress
import json
import os
import re
import socket
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup, Tag

USER_AGENT = (
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Whole-word only, so a player named Blankenship or Logan isn't mistaken for a placeholder
PLACEHOLDER_RE = re.compile(
    r"((^|[_\-. ])(default|placeholder|silhouette|blank|missing|logo|avatar|generic|"
    r"no[-_ ]?(image|photo|headshot))([_\-. ]|$)|\.svg$)",
    re.I,
)
STAFF_HREF_RE = re.compile(r"/(coaches|coach|staff|staff-directory)/", re.I)
BIO_HREF_RE = re.compile(r"/(roster|rosters|bios?|players?|athletes?)/", re.I)
_PHOTO_WORD = r"(photo|photograph|picture|pic|image|img|headshot|head shot|mugshot|thumbnail|portrait)s?"
# Always removed: link text and qualified photo captions ("bio photo", "Roster Headshot", "photo of ...")
NAME_NOISE_RE = re.compile(
    r"(\s*[-|:–]\s*)?\b("
    r"view (full )?(bio|profile)|full bio|bio page|read (more|bio)|"
    r"jersey number\s*#?\d+|"
    r"(bio|biography|profile|roster|player|team|staff|official|mug|action|individual)\s*" + _PHOTO_WORD + r"|"
    + _PHOTO_WORD + r"\s+(of|for)|headshot|head shot|mugshot|thumbnail"
    r")\b",
    re.I,
)
# Removed only if a first and last name is still left ("Jane Doe photo" yes, "Portia Photos" no)
NAME_WEAK_NOISE_RE = re.compile(r"(\s*[-|:–]\s*)?\b" + _PHOTO_WORD + r"\b", re.I)


class ScrapeError(Exception):
    """A problem the user should see (bad URL, blocked site, nothing found)."""


class BlockedError(ScrapeError):
    """The site refuses automated requests; the browser bookmarklet is the way in."""


@dataclass
class Person:
    name: str
    image_url: Optional[str]
    bio_url: Optional[str] = None
    number: Optional[str] = None
    role: str = "player"  # "player" or "staff"
    source: str = ""

    def key(self) -> str:
        if self.bio_url:
            return urlparse(self.bio_url).path.rstrip("/").lower()
        return re.sub(r"[^a-z]", "", self.name.lower())


@dataclass
class RosterResult:
    url: str
    title: str
    players: List[Person] = field(default_factory=list)
    rendered: bool = False

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "title": self.title,
            "rendered": self.rendered,
            "players": [asdict(p) for p in self.players],
        }


# --------------------------------------------------------------------------- #
# Network safety and fetching
# --------------------------------------------------------------------------- #

def _allow_private() -> bool:
    return os.environ.get("HEADSHOTS_ALLOW_PRIVATE", "0").lower() in ("1", "true", "yes")


def check_url(url: str) -> str:
    """Validate a user-supplied URL; refuse private/internal addresses by default."""
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ScrapeError("That doesn't look like a web address.")
    if not _allow_private():
        try:
            infos = socket.getaddrinfo(p.hostname, None)
        except socket.gaierror:
            raise ScrapeError(f"Couldn't find the site {p.hostname}.")
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                raise ScrapeError(
                    f"{p.hostname} is on a private network. Set HEADSHOTS_ALLOW_PRIVATE=1 to allow it."
                )
    return url


def fetch_html(url: str, timeout: int = 25) -> Tuple[str, str, int]:
    r = requests.get(url, headers=HEADERS, timeout=timeout, allow_redirects=True)
    return r.text, r.url, r.status_code


def render_html(url: str, timeout_ms: int = 30000) -> Optional[Tuple[str, str, int]]:
    """Render a page with headless Chromium. Returns None if Playwright isn't installed.

    Doesn't wait for the network to go quiet: ad and analytics scripts on athletics
    sites often never stop, which used to make this time out.
    """
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception:
        return None
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(user_agent=USER_AGENT, viewport={"width": 1400, "height": 1000})
            resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            status = resp.status if resp else 0
            try:
                page.wait_for_load_state("load", timeout=10000)
            except Exception:
                pass
            # Nudge lazy-loaded images, then give scripts a moment
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(2000)
            return page.content(), page.url, status
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def clean_name(raw: str) -> str:
    s = htmllib.unescape(raw or "")
    s = NAME_NOISE_RE.sub(" ", s)
    weak = re.sub(r"\s+", " ", NAME_WEAK_NOISE_RE.sub(" ", s)).strip(" -|,")
    if len(weak.split()) >= 2:
        s = weak
    s = re.sub(r"^\s*(#|no\.?)\s*\d+\s*", "", s, flags=re.I)  # leading jersey number
    s = re.sub(r"\s+", " ", s).strip(" -|, ")
    # "Last, First" -> "First Last" (but leave "Smith, Jr." alone)
    m = re.match(r"^([^,]+),\s*([^,]+)$", s)
    if m and not re.match(r"^(jr|sr|ii|iii|iv)\.?$", m.group(2).strip(), re.I):
        s = f"{m.group(2).strip()} {m.group(1).strip()}"
    return s


def _largest_from_srcset(srcset: str) -> Optional[str]:
    best, best_w = None, -1.0
    for part in srcset.split(","):
        bits = part.strip().split()
        if not bits:
            continue
        w = 0.0
        if len(bits) > 1:
            m = re.match(r"([\d.]+)[wx]", bits[1])
            w = float(m.group(1)) if m else 0.0
        if w >= best_w:
            best, best_w = bits[0], w
    return best


def full_res_url(u: Optional[str], base: str) -> Optional[str]:
    """Turn a thumbnail/crop URL into the original full-resolution image URL."""
    if not u:
        return None
    u = htmllib.unescape(u.strip().strip("'\""))
    if u.startswith("data:"):
        return None
    u = urljoin(base, u)
    p = urlparse(u)
    host = (p.hostname or "").lower()
    # Sidearm next-gen image proxy: images.sidearmdev.com/crop?url=<original>
    if "sidearmdev.com" in host or "imgproxy" in host:
        q = parse_qs(p.query)
        if q.get("url"):
            return q["url"][0]
    # Resize parameters (Sidearm ?width=80&quality=90, PrestoSports ?max_width=160&max_height=200, ...)
    # -> drop them to get the original. Only when every parameter is a resize/cache one.
    if p.query:
        keys = {k.lower() for k in parse_qs(p.query, keep_blank_values=True)}
        if keys and keys <= RESIZE_PARAMS and keys & RESIZE_CORE:
            return urlunparse(p._replace(query=""))
    return u


RESIZE_CORE = {"width", "height", "w", "h", "max_width", "max_height", "maxwidth", "maxheight", "mode", "crop"}
RESIZE_PARAMS = RESIZE_CORE | {"quality", "q", "anchor", "format", "fit", "scale", "rnd", "v", "t", "dpr", "type", "gravity"}


def _img_src(tag: Tag) -> Optional[str]:
    if tag is None:
        return None
    if tag.name == "img":
        for attr in ("data-src", "data-original", "data-lazy-src", "src"):
            v = tag.get(attr)
            if v and not v.startswith("data:"):
                return v
        if tag.get("srcset") or tag.get("data-srcset"):
            return _largest_from_srcset(tag.get("srcset") or tag.get("data-srcset"))
    if tag.name == "source":
        return _largest_from_srcset(tag.get("srcset", ""))
    style = tag.get("style") or ""
    m = re.search(r"background-image\s*:\s*url\(([^)]+)\)", style, re.I)
    if m:
        return m.group(1)
    for attr in ("data-bg", "data-background", "data-src"):
        if tag.get(attr):
            return tag.get(attr)
    return None


def _find_image(container: Tag) -> Optional[str]:
    img = container.find("img")
    src = _img_src(img) if img else None
    if not src:
        for el in container.select("[style*=background-image], [data-bg], [data-background]"):
            src = _img_src(el)
            if src:
                break
    if not src:
        source = container.find("source")
        src = _img_src(source) if source else None
    return src


def _is_placeholder(u: Optional[str]) -> bool:
    if not u:
        return True
    return bool(PLACEHOLDER_RE.search(urlparse(u).path.rsplit("/", 1)[-1]))


def _page_title(soup: BeautifulSoup) -> str:
    t = soup.title.get_text(" ", strip=True) if soup.title else ""
    og = soup.find("meta", property="og:site_name")
    site = og.get("content", "").strip() if og else ""
    # "2026-27 Women's Basketball Roster - Dordt University" -> "Dordt University 2026-27 Women's Basketball"
    parts = [p.strip() for p in re.split(r"\s[-|–]\s", t) if p.strip()]
    team = next((p for p in parts if re.search(r"roster", p, re.I)), parts[0] if parts else "")
    team = re.sub(r"\broster\b", "", team, flags=re.I)
    team = re.sub(r"(^|\s)(#\d+|\(RV\))(?=\s|$)", " ", team).strip()  # poll rankings
    school = site or next((p for p in parts if p != parts[0]), "")
    title = f"{school} {team}".strip() if school and school not in team else team
    return re.sub(r"\s+", " ", title) or "Roster"


# --------------------------------------------------------------------------- #
# Parsers
# --------------------------------------------------------------------------- #

def _parse_sidearm_nuxt(soup: BeautifulSoup, base: str) -> List[Person]:
    out = []
    for card in soup.select(".s-person-card"):
        anc_classes = " ".join(
            c for a in card.parents if isinstance(a, Tag) for c in (a.get("class") or [])
        ).lower()
        link = card.select_one("a[href*='/roster/']") or card.find("a", href=True)
        href = urljoin(base, link["href"]) if link and link.get("href") else None
        staff = "coaching-staff" in anc_classes or "staff" in anc_classes or bool(
            href and STAFF_HREF_RE.search(href)
        )
        name_el = card.select_one("[data-test-id='s-person-details__personal-single-line']") or card.find(
            ["h3", "h2", "h4"]
        )
        name = clean_name(name_el.get_text(" ", strip=True)) if name_el else ""
        if not name and link is not None:
            name = clean_name(link.get("aria-label", ""))
        number = None
        lab = " ".join(a.get("aria-label", "") for a in card.find_all("a"))
        m = re.search(r"jersey number\s*#?(\d+)", lab, re.I)
        if m:
            number = m.group(1)
        if name:
            out.append(Person(name, full_res_url(_find_image(card), base), href, number,
                              "staff" if staff else "player", "sidearm-nuxt"))
    return out


def _parse_sidearm_classic(soup: BeautifulSoup, base: str) -> List[Person]:
    out = []
    for li in soup.select("li.sidearm-roster-player"):
        name_el = li.select_one(".sidearm-roster-player-name h3, .sidearm-roster-player-name a, h3")
        name = clean_name(name_el.get_text(" ", strip=True)) if name_el else ""
        a = li.find("a", attrs={"aria-label": True})
        if not name and a is not None:
            name = clean_name(a["aria-label"])
        href = li.get("data-player-url") or (li.find("a", href=True) or {}).get("href")
        num_el = li.select_one(".sidearm-roster-player-jersey-number, .sidearm-roster-player-jersey span")
        number = num_el.get_text(strip=True) if num_el else None
        if name:
            out.append(Person(name, full_res_url(_find_image(li), base),
                              urljoin(base, href) if href else None, number or None, "player", "sidearm-classic"))
    return out


def _parse_sidearm_cards(soup: BeautifulSoup, base: str) -> List[Person]:
    out = []
    for li in soup.select("li.sidearm-list-card-item"):
        a = li.select_one("a.sidearm-roster-player-name") or li.select_one("a[title]") or li.find("a", href=True)
        if a is None:
            continue
        name = clean_name(a.get("title") or a.get_text(" ", strip=True))
        href = urljoin(base, a["href"]) if a.get("href") else None
        num_el = li.select_one(".sidearm-roster-player-jersey span, .sidearm-roster-player-jersey")
        number = re.sub(r"\D", "", num_el.get_text()) if num_el else None
        role = "staff" if href and STAFF_HREF_RE.search(href) else "player"
        if name:
            out.append(Person(name, full_res_url(_find_image(li), base), href, number or None, role, "sidearm-card"))
    return out


def _parse_sidearm_coaches(soup: BeautifulSoup, base: str) -> List[Person]:
    out = []
    for li in soup.select("li.sidearm-roster-coach"):
        name_el = li.select_one(".sidearm-roster-coach-name")
        if not name_el:
            continue
        a = li.find("a", href=True)
        out.append(Person(clean_name(name_el.get_text(" ", strip=True)), full_res_url(_find_image(li), base),
                          urljoin(base, a["href"]) if a else None, None, "staff", "sidearm-coach"))
    return out


def _parse_jsonld(soup: BeautifulSoup, base: str) -> List[Person]:
    out = []
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
                continue
            if not isinstance(d, dict):
                continue
            for v in d.values():
                if isinstance(v, (list, dict)):
                    stack.append(v)
            if d.get("@type") == "Person" and d.get("name"):
                img = d.get("image")
                if isinstance(img, dict):
                    img = img.get("url")
                if isinstance(img, list):
                    img = img[0] if img else None
                out.append(Person(clean_name(d["name"]), full_res_url(img, base),
                                  urljoin(base, d["url"]) if d.get("url") else None, None, "player", "json-ld"))
    return out


def _parse_generic(soup: BeautifulSoup, base: str) -> List[Person]:
    """Links to bio pages that contain (or sit next to) an image."""
    out = []
    page_host = urlparse(base).hostname
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"])
        if urlparse(href).hostname != page_host or not BIO_HREF_RE.search(urlparse(href).path):
            continue
        if re.search(r"/roster/?$|/roster/(print|\d{4}-\d{2,4})/?$", urlparse(href).path):
            continue
        img = a.find("img")
        container = a
        if img is None:
            # look at the nearest small ancestor (a card / table row)
            for anc in list(a.parents)[:3]:
                if isinstance(anc, Tag) and anc.find("img") and len(anc.find_all("a", href=True)) <= 4:
                    container, img = anc, anc.find("img")
                    break
        if img is None:
            continue
        name = clean_name(a.get("aria-label") or a.get("title") or a.get_text(" ", strip=True) or img.get("alt", ""))
        if len(name.split()) < 2 or len(name) > 60:
            alt = clean_name(img.get("alt", ""))
            name = alt if 2 <= len(alt.split()) <= 6 else name
        if len(name.split()) < 2 or len(name) > 60:
            continue
        role = "staff" if STAFF_HREF_RE.search(href) else "player"
        out.append(Person(name, full_res_url(_find_image(container), base), href, None, role, "generic"))
    return out


def _merge(lists: List[List[Person]]) -> List[Person]:
    merged: Dict[str, Person] = {}
    order: List[str] = []
    for lst in lists:
        for p in lst:
            k = p.key()
            if k not in merged:
                merged[k] = p
                order.append(k)
                continue
            cur = merged[k]
            # Same person seen twice (photo link + name link): keep the plain name.
            # e.g. "Jane Doe Bio" from a caption vs "Jane Doe" from the name link.
            if p.name and p.name.lower() != cur.name.lower() and p.name.lower() in cur.name.lower():
                cur.name = p.name
            if (_is_placeholder(cur.image_url)) and not _is_placeholder(p.image_url):
                cur.image_url = p.image_url
            cur.number = cur.number or p.number
            if p.role == "staff":
                cur.role = "staff"
    people = [merged[k] for k in order]
    for p in people:
        if _is_placeholder(p.image_url):
            p.image_url = None
    return people


def parse_roster(html: str, base_url: str) -> Tuple[str, List[Person]]:
    soup = BeautifulSoup(html, "lxml")
    title = _page_title(soup)
    sidearm = [
        _parse_sidearm_nuxt(soup, base_url),
        _parse_sidearm_cards(soup, base_url),
        _parse_sidearm_classic(soup, base_url),
        _parse_sidearm_coaches(soup, base_url),
    ]
    people = _merge(sidearm)
    if not any(p.role == "player" for p in people):
        people = _merge([_parse_jsonld(soup, base_url), _parse_generic(soup, base_url)])
    return title, people


def scrape(url: str, include_staff: bool = False) -> RosterResult:
    url = check_url(url)
    render_mode = os.environ.get("HEADSHOTS_RENDER_JS", "auto").lower()
    html, final_url, status = "", url, 0
    rendered = False
    err = None
    if render_mode != "always":
        try:
            html, final_url, status = fetch_html(url)
        except requests.RequestException as e:
            err = f"Couldn't load the page: {e.__class__.__name__}"
    title, people = parse_roster(html, final_url) if html and status < 400 else ("Roster", [])
    if not any(p.role == "player" for p in people) and render_mode != "never" and status not in (404, 410):
        try:
            r = render_html(url)
        except Exception as e:  # timeouts, browser crashes: fall through to a clear message
            r = None
            err = err or f"The page didn't finish loading ({e.__class__.__name__})."
        if r:
            html, final_url, rstatus = r
            rendered = True
            if rstatus < 400:
                title, people = parse_roster(html, final_url)
            status = rstatus if not people else status
    if not people:
        if status in (401, 403, 429):
            raise BlockedError(
                f"This site blocks automated tools (HTTP {status}), so the server can't read it. "
                "Open the roster in your own browser and use the “Send to Roster Headshots” "
                "bookmark instead (see “Blocked site?” below)."
            )
        if status >= 400:
            raise ScrapeError(f"The site answered with HTTP {status}.")
        if err:
            raise ScrapeError(err)
        hint = "" if rendered else " Installing the optional browser renderer (see README) may help."
        raise ScrapeError("No players with headshots were found on that page." + hint +
                          " You can also try the “Send to Roster Headshots” bookmark.")
    if not include_staff:
        people = [p for p in people if p.role == "player"]
    return RosterResult(final_url, title, people, rendered)


def parse_page(url: str, html: str, include_staff: bool = False) -> RosterResult:
    """Parse a page the user's own browser sent us (bookmarklet import). No network access."""
    p = urlparse(url or "")
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ScrapeError("The page address sent by the browser isn't valid.")
    title, people = parse_roster(html, url)
    if not people:
        raise ScrapeError("No players with headshots were found on that page. "
                          "Make sure the roster itself is showing (not the schedule or a news story).")
    if not include_staff:
        people = [x for x in people if x.role == "player"]
        if not people:
            raise ScrapeError("Only coaches and staff were found. Tick “Include coaches & staff” to use them.")
    return RosterResult(url, title, people, False)


def download_image(url: str, referer: Optional[str] = None, max_bytes: int = 40 * 1024 * 1024) -> bytes:
    check_url(url)
    headers = dict(HEADERS, Accept="image/avif,image/webp,image/png,image/jpeg,image/*;q=0.8,*/*;q=0.5")
    if referer:
        headers["Referer"] = referer
    with requests.get(url, headers=headers, timeout=40, stream=True) as r:
        r.raise_for_status()
        chunks, total = [], 0
        for chunk in r.iter_content(64 * 1024):
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("Image is larger than 40 MB")
            chunks.append(chunk)
    return b"".join(chunks)
