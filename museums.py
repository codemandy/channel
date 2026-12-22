"""Search museums and Contemporary Art Library for art that isn't in the archive.

Four museums are asked live (SMK, Art Institute of Chicago, V&A, The Met). MoMA has no
search API but publishes its whole collection as a file, which is kept as a small local
index (Collection) on the Mac. No keys are needed. Only works with a picture are listed.

Contemporary Art Library documents exhibitions, and holds everything Contemporary Art Daily
has published. Its pictures seldom name the work, so they are shown per exhibition (Show).
"""

from __future__ import annotations

import csv
import html
import io
import json
import re
import sqlite3
import threading
import time
import unicodedata
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

AGENT = "channel-art-search/1.0"
TIMEOUT = 9
PER_SOURCE = 100
MET_OBJECTS = 24  # The Met needs one request per work
MOMA_FILE = "https://media.githubusercontent.com/media/MuseumofModernArt/collection/main/Artworks.csv"
MOMA_MAX_AGE = 30 * 86400
IMAGE_HOSTS = ("smk.dk", "artic.edu", "vam.ac.uk", "metmuseum.org", "moma.org", "contemporaryartlibrary.org")
IMAGE_MAX_BYTES = 40_000_000
NAMES = {"moma": "MoMA", "smk": "SMK", "aic": "Art Institute of Chicago", "vam": "V&A", "met": "The Met", "cal": "Contemporary Art Library"}
LIBRARY = "https://stacks.contemporaryartlibrary.org/api/v1/library"
LIBRARY_SITE = "https://www.contemporaryartlibrary.org/project"

# Letters that don't split into a plain letter and an accent, spelled out for searching.
UNDECOMPOSED = str.maketrans({"ø": "o", "æ": "ae", "œ": "oe", "đ": "d", "ð": "d", "ł": "l", "þ": "th", "ı": "i"})


def fold(value: object) -> str:
    """Text for matching: no case and no accents, so "moller" finds "Møller"."""
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    return "".join(char for char in text if not unicodedata.combining(char)).translate(UNDECOMPOSED)


def words_of(value: object) -> list[str]:
    return re.findall(r"\w+", fold(value))


@dataclass(frozen=True)
class Work:
    key: str  # "smk:KKS1995-49/5"
    title: str
    artist: str
    year: str
    medium: str
    page: str  # the museum's own page
    thumb: str
    image: str

    @property
    def museum(self) -> str:
        return NAMES[self.key.split(":", 1)[0]]


def text(value: object) -> str:
    return " ".join(str(value or "").split())


def natural_name(name: str) -> str:
    """"Trockel, Rosemarie" → "Rosemarie Trockel"."""
    last, comma, first = text(name).partition(", ")
    return f"{first} {last}" if comma and "," not in first else text(name)


def fetch(url: str, **params: object) -> dict:
    if params:
        url += "?" + urlencode(params)
    request = Request(url, headers={"Accept": "application/json", "User-Agent": AGENT, "AIC-User-Agent": AGENT})
    with urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def smk(query: str) -> list[Work]:
    data = fetch("https://api.smk.dk/api/v1/art/search/", keys=query, rows=PER_SOURCE, filters="[has_image:true]")
    works = []
    for item in data.get("items", []):
        thumb, number = item.get("image_thumbnail"), item.get("object_number")
        if not thumb or not number:
            continue
        iiif = item.get("image_iiif_id")
        works.append(Work(
            f"smk:{number}", text((item.get("titles") or [{}])[0].get("title")), ", ".join(natural_name(name) for name in item.get("artist") or []),
            text((item.get("production_date") or [{}])[0].get("period")), text(", ".join(item.get("techniques") or [])),
            item.get("frontend_url") or f"https://open.smk.dk/artwork/image/{number}", thumb, f"{iiif}/full/!2048,2048/0/default.jpg" if iiif else thumb))
    return works


def aic(query: str) -> list[Work]:
    body = {"query": {"bool": {
        "must": [{"multi_match": {"query": query, "type": "cross_fields", "operator": "and", "fields": ["artist_title", "title"]}}],
        "filter": [{"exists": {"field": "image_id"}}]}}}
    data = fetch("https://api.artic.edu/api/v1/artworks/search", limit=PER_SOURCE, fields="id,title,artist_title,date_display,medium_display,image_id", params=json.dumps(body))
    return [Work(
        f"aic:{item['id']}", text(item.get("title")), text(item.get("artist_title")), text(item.get("date_display")), text(item.get("medium_display")),
        f"https://www.artic.edu/artworks/{item['id']}", f"https://www.artic.edu/iiif/2/{item['image_id']}/full/400,/0/default.jpg",
        f"https://www.artic.edu/iiif/2/{item['image_id']}/full/843,/0/default.jpg") for item in data.get("data", []) if item.get("image_id")]


def vam(query: str) -> list[Work]:
    data = fetch("https://api.vam.ac.uk/v2/objects/search", q=query, page_size=PER_SOURCE, images_exist=1)
    works = []
    for item in data.get("records", []):
        base = (item.get("_images") or {}).get("_iiif_image_base_url")
        if base:
            works.append(Work(
                f"vam:{item['systemNumber']}", text(item.get("_primaryTitle") or item.get("objectType")), natural_name((item.get("_primaryMaker") or {}).get("name", "")),
                text(item.get("_primaryDate")), text(item.get("objectType")), f"https://collections.vam.ac.uk/item/{item['systemNumber']}/",
                f"{base}full/!600,600/0/default.jpg", f"{base}full/!2048,2048/0/default.jpg"))
    return works


def met(query: str) -> list[Work]:
    api = "https://collectionapi.metmuseum.org/public/collection"
    found = []
    for field in ("artistOrCulture", "title"):
        data = fetch(f"{api}/v1.1/search", q=query, hasImages="true", limit=MET_OBJECTS, **{field: "true"})
        found += [number for number in data.get("objectIDs") or [] if number not in found]

    def work(number: int) -> Work | None:
        try:
            item = fetch(f"{api}/v1/objects/{number}")
        except (OSError, ValueError):
            return None
        thumb = item.get("primaryImageSmall")
        return Work(
            f"met:{number}", text(item.get("title")), text(item.get("artistDisplayName")), text(item.get("objectDate")), text(item.get("medium")),
            item.get("objectURL") or f"https://www.metmuseum.org/art/collection/search/{number}", thumb, item.get("primaryImage") or thumb) if thumb else None

    with ThreadPoolExecutor(8) as pool:
        return [work for work in pool.map(work, found[:MET_OBJECTS]) if work]


LIVE = {"smk": smk, "aic": aic, "vam": vam, "met": met}


@dataclass(frozen=True)
class Show:
    slug: str  # ends in the Library's number for it
    artist: str
    title: str
    venue: str
    year: str
    dates: str
    thumb: str
    daily: bool  # also on Contemporary Art Daily

    @property
    def page(self) -> str:
        return f"{LIBRARY_SITE}/{self.slug}"


def plain(value: object) -> str:
    return text(html.unescape(re.sub(r"<[^>]+>", "", str(value or ""))))


def library_shows(query: str) -> list[Show]:
    """The exhibitions of every artist with this name; without one, those whose name matches."""
    wanted = words_of(query)

    def daily(page: int) -> set[str]:
        try:
            return {item.get("slug") for item in fetch(f"{LIBRARY}/search_fulltext", q=query, daily="true", page=page).get("items", [])}
        except (OSError, ValueError):
            return set()  # only the label is lost

    def project(slug: str) -> dict:
        try:
            return fetch(f"{LIBRARY}/project/{slug}.json")["data"][0]["attributes"]
        except (OSError, ValueError, LookupError):
            return {}

    with ThreadPoolExecutor(4) as pool:
        labels = [pool.submit(daily, page) for page in (1, 2)]
        hits = fetch(f"{LIBRARY}/search", q=query)
        artists = [hit["slug"] for hit in hits if hit.get("type") == "artist" and all(any(word.startswith(want) for word in words_of(hit.get("name"))) for want in wanted)]
        if artists:
            listed = [item["attributes"] for page in pool.map(lambda slug: fetch(f"{LIBRARY}/artist/{slug}.json"), artists[:4]) for item in page.get("data", [])]
        else:
            listed = list(pool.map(project, [hit["slug"] for hit in hits if hit.get("type") == "project"][:12]))
        on_daily = set().union(*(label.result() for label in labels))
    shows = {}
    for item in listed:
        thumb = (item.get("image_versions") or {}).get("medium") or item.get("primary_image")
        if thumb and item.get("cal_slug") and not item.get("is_preview"):
            shows[item["cal_slug"]] = Show(
                item["cal_slug"], plain(item.get("listing_artist_name") or item.get("artist_override") or ", ".join(artist["title"] for artist in item.get("caption_artist") or [])),
                plain(item.get("listing_title")), plain(item.get("listing_venue")), str(item.get("sortable_date") or "")[:4], plain(item.get("date")), thumb, item["cal_slug"] in on_daily)
    # Newest first; an artist's own shows and group shows are told apart by the names on the card.
    return sorted(shows.values(), key=lambda show: show.year, reverse=True)


def library_pictures(slug: str) -> tuple[Show, list[Work], str]:
    """(the exhibition, its pictures, the photo credit)."""
    item = fetch(f"{LIBRARY}/project/{slug}.json")["data"][0]["attributes"]
    artists = [plain(artist.get("title")) for artist in item.get("caption_artist") or []]
    names = plain(item.get("artist_override")) or ", ".join(artists)
    pictures = item.get("images") or []
    show = Show(item["cal_slug"], names, plain(item.get("listing_title")), plain(item.get("listing_venue")), str(item.get("sortable_date") or "")[:4],
                plain(item.get("date")), item.get("primary_image") or "", False)
    alone = not item.get("is_group_exhibition") and len(artists) < 2
    where = f"Exhibition at {show.venue}" if show.venue else "Exhibition"
    works = []
    for number, picture in enumerate(pictures, 1):
        thumb = picture.get("medium") or picture.get("large")
        if thumb:
            # In a group show nothing says whose work a picture shows, so everyone is named in the details.
            works.append(Work(
                f"cal:{slug.rsplit('-', 1)[-1]}/{number}", plain(picture.get("work_caption") or picture.get("caption")) or show.title or show.venue,
                names if alone else "", show.year, where if alone or not names else f"{where}, with {names}", f"{show.page}#{number}",
                thumb, picture.get("xlarge") or picture.get("large") or thumb))
    return show, works, plain(item.get("image_credit"))


class Collection:
    """MoMA's collection as a local index, downloaded once and renewed monthly in the background."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.building = False
        self.retry_at = 0.0

    def start(self) -> None:
        """Downloads the collection in the background when it's missing or old."""
        with self.lock:
            fresh = self.path.exists() and time.time() - self.path.stat().st_mtime < MOMA_MAX_AGE
            if fresh or self.building or time.monotonic() < self.retry_at:
                return
            self.building = True
        threading.Thread(target=self._download, daemon=True).start()

    def _download(self) -> None:
        try:
            with urlopen(Request(MOMA_FILE, headers={"User-Agent": AGENT}), timeout=60) as response:
                self.build(io.TextIOWrapper(response, encoding="utf-8-sig", newline=""))
        except (OSError, ValueError, KeyError, csv.Error, sqlite3.Error) as error:
            self.retry_at = time.monotonic() + 600
            print(f"Could not download MoMA's collection: {error}")
        finally:
            self.building = False

    def build(self, lines) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        scratch = self.path.with_name(self.path.name + ".part")
        scratch.unlink(missing_ok=True)
        connection = sqlite3.connect(scratch)
        try:
            connection.execute("CREATE TABLE works (id TEXT PRIMARY KEY, title TEXT, artist TEXT, year TEXT, medium TEXT, page TEXT, image TEXT, folded TEXT)")
            connection.executemany("INSERT OR IGNORE INTO works VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
                (row["ObjectID"], text(row["Title"]), text(row["Artist"]), text(row["Date"]), text(row["Medium"]),
                 row["URL"] or f"https://www.moma.org/collection/works/{row['ObjectID']}", row["ImageURL"], " " + " ".join(words_of(f"{row['Artist']} {row['Title']}")))
                for row in csv.DictReader(lines) if row["ImageURL"]))
            if not connection.execute("SELECT 1 FROM works LIMIT 1").fetchone():
                raise ValueError("the file has no works")
            connection.commit()
        finally:
            connection.close()
        scratch.replace(self.path)

    def _rows(self, where: str, values: list[str]) -> list[Work]:
        connection = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            rows = connection.execute(f"SELECT id, title, artist, year, medium, page, image FROM works WHERE {where}", values).fetchall()
        finally:
            connection.close()
        return [Work(f"moma:{number}", title, artist, year, medium, page, image, image) for number, title, artist, year, medium, page, image in rows]

    def search(self, query: str) -> list[Work]:
        # Words hold only letters, digits and _, so _ is the one character LIKE could misread.
        words = [word.replace("_", r"\_") for word in words_of(query)]
        return self._rows(" AND ".join([r"folded LIKE ? ESCAPE '\'"] * len(words)), [f"% {word}%" for word in words]) if words else []

    def work(self, number: str) -> Work | None:
        return next(iter(self._rows("id = ?", [number])), None) if self.path.exists() else None


def rank(query: str, sources: list[list[Work]]) -> list[Work]:
    """Works where every word starts a word of the artist or title: the artist's own
    first, then title matches. Museums take turns, so a big one doesn't bury the others."""
    wanted = words_of(query)

    def missing(value: str) -> int:
        have = words_of(value)
        return sum(not any(word.startswith(want) for word in have) for want in wanted)

    placed = []
    for order, works in enumerate(sources):
        turns: dict[int, int] = {}
        for work in works:
            if not wanted or missing(f"{work.artist} {work.title}"):
                continue
            in_artist = missing(work.artist)
            # Group works ("Various Artists, …") come after the artist's own.
            level = 0 if not in_artist and "," not in work.artist else 1 if not in_artist else 2
            turns[level] = turns.get(level, 0) + 1
            placed.append(((level, turns[level], order), work))
    placed.sort(key=lambda item: item[0])
    return list({work.key: work for _, work in placed}.values())


class Museums:
    """Searches every museum at once and remembers recent answers."""

    def __init__(self, collection: Collection | None):
        self.collection = collection
        self.pool = ThreadPoolExecutor(12)
        self.lock = threading.Lock()
        self.answers: OrderedDict[str, tuple[float, list[Work]]] = OrderedDict()
        self.works: OrderedDict[str, Work] = OrderedDict()
        self.library: OrderedDict[str, tuple[float, object]] = OrderedDict()

    def _remembered(self, name: str, find):
        with self.lock:
            saved = self.library.get(name)
        if saved and time.monotonic() - saved[0] < 3600:
            return saved[1]
        answer = find()
        with self.lock:
            self.library[name] = (time.monotonic(), answer)
            while len(self.library) > 60:
                self.library.popitem(last=False)
        return answer

    def shows(self, query: str) -> list[Show]:
        return self._remembered("search " + " ".join(words_of(query)), lambda: library_shows(query)) if words_of(query) else []

    def show(self, slug: str) -> tuple[Show, list[Work], str]:
        return self._remembered("show " + slug.rsplit("-", 1)[-1], lambda: library_pictures(slug))

    def search(self, query: str) -> tuple[list[Work], list[str], bool]:
        """(works, museums that didn't answer, whether MoMA's list is still on its way)."""
        name = " ".join(words_of(query))
        if not name:
            return [], [], False
        with self.lock:
            saved = self.answers.get(name)
            if saved and time.monotonic() - saved[0] < 3600:
                self.answers.move_to_end(name)
                return saved[1], [], False
        jobs = {source: self.pool.submit(find, query) for source, find in LIVE.items()}
        waiting = False
        if self.collection:
            self.collection.start()
            if self.collection.path.exists():
                jobs["moma"] = self.pool.submit(self.collection.search, query)
            else:
                waiting = self.collection.building
        wait(jobs.values(), timeout=TIMEOUT + 4)
        found, silent = [], []
        for source in ("moma", *LIVE):
            job = jobs.get(source)
            if job is None:
                if source == "moma" and self.collection and not waiting:
                    silent.append(NAMES[source])
            elif not job.done() or job.exception():
                silent.append(NAMES[source])
            else:
                found.append(job.result())
        works = rank(query, found)
        with self.lock:
            for work in works:
                self.works[work.key] = work
                self.works.move_to_end(work.key)
            while len(self.works) > 20000:
                self.works.popitem(last=False)
            if not silent and not waiting:
                self.answers[name] = (time.monotonic(), works)
                while len(self.answers) > 40:
                    self.answers.popitem(last=False)
        return works, silent, waiting

    def work(self, key: str) -> Work | None:
        with self.lock:
            work = self.works.get(key)
        if not work and self.collection and key.startswith("moma:"):
            work = self.collection.work(key.split(":", 1)[1])
        if not work and re.fullmatch(r"cal:\d+/\d+", key):
            try:
                work = next((picture for picture in self.show(key[4:].split("/")[0])[1] if picture.key == key), None)
            except (OSError, ValueError, LookupError):
                pass
        return work


def museum_host(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and any(host == name or host.endswith("." + name) for name in IMAGE_HOSTS)


CHICAGO = re.compile(r"https://www\.artic\.edu/iiif/2/([0-9a-f-]{36})/full/(400|843),/0/default\.jpg")


def picture_address(url: str) -> str:
    """Where a page loads a picture from. Chicago only answers apps that name themselves
    in a header, which an <img> can't send, so Channel passes those pictures on."""
    match = CHICAGO.fullmatch(url)
    return f"/museum-picture/{match[1]}/{match[2]}" if match else url


def chicago_picture(path: str) -> str | None:
    """The museum's address for a /museum-picture/ path, if it is one."""
    url = "https://www.artic.edu/iiif/2/{}/full/{},/0/default.jpg".format(*path.split("/")) if path.count("/") == 1 else ""
    return url if CHICAGO.fullmatch(url) else None


def download(address: str) -> tuple[bytes, str]:
    """(picture, content type), only from the museums' own servers."""
    url = quote(address, safe=":/?&=!,%+@")
    if not museum_host(url):
        raise ValueError("the picture isn't on the museum's site")
    with urlopen(Request(url, headers={"User-Agent": AGENT, "AIC-User-Agent": AGENT}), timeout=30) as response:
        kind = response.headers.get_content_type()
        if not museum_host(response.geturl()) or kind not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            raise ValueError("the museum didn't send a picture")
        data = response.read(IMAGE_MAX_BYTES + 1)
    if not data or len(data) > IMAGE_MAX_BYTES:
        raise ValueError("the picture is empty or too large")
    return data, kind
