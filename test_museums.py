"""The search outside the archive, with the museums' answers stubbed: no test goes online."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

import museums
import server
from test_server import ServerTestCase

MOMA = """Title,Artist,Date,Medium,ObjectID,URL,ImageURL
Untitled,Rosemarie Trockel,1984,Paint,1,https://www.moma.org/collection/works/1,https://www.moma.org/media/1.jpg
No picture,Rosemarie Trockel,1985,Paint,2,https://www.moma.org/collection/works/2,
Blåbær,Asger Jørn,1950,Oil,3,https://www.moma.org/collection/works/3,https://www.moma.org/media/3.jpg
"""


def work(key="smk:1", artist="Rosemarie Trockel", title="Terning", image="https://iip.smk.dk/1.jpg"):
    return museums.Work(key, title, artist, "1993", "Print", f"https://open.smk.dk/{key}", image, image)


def library(url, **params):
    """Contemporary Art Library's answers: one artist with two shows, one of them on Daily."""
    if url.endswith("/search_fulltext"):
        return {"items": [{"slug": "solo-10"}] if params["page"] == 1 else []}
    if url.endswith("/search"):
        return [{"type": "artist", "name": "Ull Hohn", "slug": "ull-hohn-5"}, {"type": "artist", "name": "Someone Else", "slug": "else-6"}, {"type": "project", "name": "x", "slug": "x-9"}]
    if "/artist/ull-hohn-5" in url:
        show = {"listing_venue": "Haus, Berlin", "sortable_date": "2025-01-02", "image_versions": {"medium": "https://cdn.contemporaryartlibrary.org/t.jpg"}}
        return {"data": [{"attributes": {**show, "cal_slug": "solo-10", "listing_artist_name": "Ull Hohn", "listing_title": "<i>Revisions</i> & more"}},
                         {"attributes": {**show, "cal_slug": "group-11", "listing_artist_name": "", "listing_title": "Group", "sortable_date": "2026-01-01"}}]}
    if "/project/" in url:
        picture = {"medium": "https://cdn.contemporaryartlibrary.org/m.jpg", "xlarge": "https://cdn.contemporaryartlibrary.org/x.jpg"}
        group = "11" in url
        return {"data": [{"attributes": {"cal_slug": "group-11" if group else "solo-10", "listing_title": "Revisions", "listing_venue": "Haus, Berlin", "sortable_date": "2025-01-02", "is_group_exhibition": group,
                                         "caption_artist": [{"title": "Ull Hohn"}] + ([{"title": "Tom Burr"}] if group else []), "images": [picture, picture], "image_credit": "Photo: N"}}]}
    raise AssertionError(url)


class RankTest(unittest.TestCase):
    def test_words_start_words_and_the_artists_own_come_first(self):
        works = [work("smk:1", "Someone", "After Trockel"), work("smk:2", "Bull Trockels", "x"), work("smk:3", "A. Strockel", "x")]
        self.assertEqual([w.key for w in museums.rank("trockel", [works])], ["smk:2", "smk:1"])

    def test_museums_take_turns(self):
        first, second = [work(f"moma:{n}") for n in range(3)], [work("smk:9")]
        self.assertEqual([w.key for w in museums.rank("trockel", [first, second])], ["moma:0", "smk:9", "moma:1", "moma:2"])

    def test_names(self):
        self.assertEqual(museums.natural_name("Trockel, Rosemarie"), "Rosemarie Trockel")
        self.assertEqual(museums.natural_name("Vasarely"), "Vasarely")


class CollectionTest(unittest.TestCase):
    def test_finds_works_with_pictures_ignoring_accents(self):
        with tempfile.TemporaryDirectory() as folder:
            collection = museums.Collection(Path(folder) / "moma.db")
            collection.build(io.StringIO(MOMA))
            self.assertEqual([w.title for w in collection.search("trockel")], ["Untitled"])
            self.assertEqual([w.artist for w in collection.search("jorn blabaer")], ["Asger Jørn"])
            self.assertEqual(collection.search("a_ger") + collection.search("%"), [])
            self.assertEqual(collection.work("3").title, "Blåbær")
            with self.assertRaises(ValueError):
                collection.build(io.StringIO("Title,Artist,Date,Medium,ObjectID,URL,ImageURL\n"))
            self.assertEqual(len(collection.search("trockel")), 1)  # a bad download keeps the old list


class SearchPageTest(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.museums = museums.Museums(None)
        for patch in (mock.patch.object(server, "MUSEUMS", self.museums), mock.patch.object(museums, "fetch", library),
                      mock.patch.dict(museums.LIVE, {"smk": lambda query: [work()], "aic": self.fail_source, "vam": lambda query: [], "met": lambda query: []})):
            patch.start()
            self.addCleanup(patch.stop)

    @staticmethod
    def fail_source(query):
        raise OSError("down")

    def get(self, path, **params):
        with urlopen(f"{self.base}{path}?{urlencode(params)}") as response:
            return response.read().decode()

    def test_one_silent_museum_does_not_hide_the_others(self):
        answer = json.loads(self.get("/museum-search", q="trockel"))
        self.assertIn("Terning", answer["cards"])
        self.assertIn("No answer from Art Institute of Chicago", answer["status"])

    def test_saving_a_work(self):
        channel = self.channel("Prints")
        self.get("/museum-search", q="trockel")
        with mock.patch.object(museums, "download", return_value=(b"picture", "image/jpeg")):
            answer = self.post("/save-artwork", {"key": "smk:1", "channel_id": channel})
            again = self.post("/save-artwork", {"key": "smk:1", "channel_id": channel})
        self.assertEqual((answer["message"], again["message"]), ("Saved to Prints.", "Already in Prints."))
        self.assertEqual(self.query("SELECT type, title, description, source_url FROM blocks"), [("image", "Rosemarie Trockel, Terning (1993)", "Print. SMK", "https://open.smk.dk/smk:1")])
        path = self.query("SELECT path FROM assets")[0][0]
        self.assertEqual((server.ASSETS.parent / path).read_bytes(), b"picture")
        self.assertIn("Prints", json.loads(self.get("/museum-search", q="trockel"))["cards"])
        self.assertIn("Rosemarie Trockel, Terning", self.get("/search", q="trockel terning"))

    def test_unknown_work_and_failed_download_save_nothing(self):
        channel = self.channel("Prints")
        self.assertIn("expired", self.post("/save-artwork", {"key": "smk:404", "channel_id": channel})["message"])
        self.get("/museum-search", q="trockel")
        with mock.patch.object(museums, "download", side_effect=OSError):
            self.assertIn("didn't send", self.post("/save-artwork", {"key": "smk:1", "channel_id": channel})["message"])
        self.assertEqual(self.query("SELECT COUNT(*) FROM blocks"), [(0,)])

    def test_pictures_only_come_from_the_museums(self):
        for image in ("https://evil.example/1.jpg", "http://iip.smk.dk/1.jpg", "https://smk.dk.evil.example/1.jpg", "file:///etc/passwd"):
            with self.assertRaises(ValueError):
                museums.download(image)

    def test_passes_on_only_chicagos_pictures(self):
        number = "43e01ce1-8823-05f0-0088-66fe32486640"
        address = f"https://www.artic.edu/iiif/2/{number}/full/400,/0/default.jpg"
        self.assertEqual(museums.picture_address(address), f"/museum-picture/{number}/400")
        self.assertEqual(museums.picture_address("https://iip.smk.dk/1.jpg"), "https://iip.smk.dk/1.jpg")
        self.assertEqual(museums.chicago_picture(f"{number}/400"), address)
        for path in (f"{number}/9999", "../../400", "x/400", number, f"{number}/400/x"):
            self.assertIsNone(museums.chicago_picture(path), path)

    def test_exhibitions(self):
        answer = json.loads(self.get("/show-search", q="ull hohn"))
        self.assertEqual(answer["status"], "2 exhibitions with pictures.")
        self.assertLess(answer["cards"].index("group-11"), answer["cards"].index("solo-10"))  # newest first
        self.assertIn("Revisions &amp; more", answer["cards"])
        self.assertEqual(answer["cards"].count("CONTEMPORARY ART DAILY"), 1)

    def test_exhibition_pages_credit_only_solo_shows_to_an_artist(self):
        self.assertEqual(self.get("/exhibition/solo-10").count("class='block museum-work'"), 2)
        self.assertIn("Photo: N", self.get("/exhibition/solo-10"))
        self.assertEqual(self.museums.work("cal:10/2").artist, "Ull Hohn")
        # The search page opens a show from this page: its heading, facts and pictures.
        page = self.get("/exhibition/solo-10")
        self.assertRegex(page, r"class='hero compact'>.*<h1 class='search-title'>Revisions</h1><p>Ull Hohn</p>")
        self.assertIn("class='show-card' href='/exhibition/solo-10'", json.loads(self.get("/show-search", q="ull hohn"))["cards"])
        group = self.museums.work("cal:11/1")
        self.assertEqual((group.artist, "Tom Burr" in group.medium), ("", True))
        with self.assertRaises(HTTPError) as caught:
            self.get("/exhibition/..%2F..%2Fsearch")
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()


if __name__ == "__main__":
    unittest.main()
