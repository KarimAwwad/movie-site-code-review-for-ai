#!/usr/bin/env python3
"""
phase2c_tests.py — Offline unit & HTTP test suite for grab.py v1.7.0 (Phase 2C multi-indexer,
CAM fallback/upgrade, and supplemental dub muxing)

Run:
    python phase2c_tests.py
"""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import grab


META = {
    "tmdb": 693134,
    "imdb": "tt15239678",
    "title": "Dune Part Two",
    "original_title": "Dune Part Two",
    "original_language": "en",
    "alternatives": [],
    "year": "2024",
    "runtime": 166,
    "poster": "",
}

ROW_1080 = {
    "title": "Dune.Part.Two.2024.1080p.WEB-DL.DDP5.1.H264-GRP",
    "detail_url": "https://1337x.to/torrent/1/x/",
    "seeds": 240,
    "peers": 12,
    "size": 8 * 1024 ** 3,
    "magnet": "magnet:?xt=urn:btih:" + "a" * 40,
}


class Phase2CTests(unittest.TestCase):
    def setUp(self):
        self.old_cfg = dict(grab.CFG)
        self.old_jobs = dict(grab.JOBS)
        self.old_reviewed = dict(grab.REVIEWED)
        self.old_seen = dict(grab.SEEN)
        self.old_upgrade = dict(grab.UPGRADE_LAST_CHECK)
        self.old_pending = list(grab.PENDING_DELETE)
        self.old_ffmpeg, self.old_ffprobe, self.old_ytdlp = grab.FFMPEG, grab.FFPROBE, grab.YTDLP

        grab.CFG.clear()
        grab.CFG.update(grab.DEFAULTS)
        grab.CFG["max_quality"] = "1080p"
        grab.CFG["min_seeds"] = 3
        grab.CFG["auto_scan"] = False
        grab.CFG["allow_cam_fallback"] = True
        grab.JOBS.clear()
        grab.REVIEWED.clear()
        grab.SEEN.clear()
        grab.UPGRADE_LAST_CHECK.clear()
        grab.PENDING_DELETE[:] = []
        grab.FFMPEG = "ffmpeg"
        grab.FFPROBE = "ffprobe"
        grab.YTDLP = ""

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.lib = root / "library"
        self.stage = root / "staging"
        self.lib.mkdir()
        self.stage.mkdir()
        grab.CFG["library_root"] = str(self.lib)
        grab.CFG["staging_root"] = str(self.stage)
        grab.CFG["jobs_file"] = str(root / "jobs.json")

    def tearDown(self):
        grab.CFG.clear()
        grab.CFG.update(self.old_cfg)
        grab.JOBS.clear()
        grab.JOBS.update(self.old_jobs)
        grab.REVIEWED.clear()
        grab.REVIEWED.update(self.old_reviewed)
        grab.SEEN.clear()
        grab.SEEN.update(self.old_seen)
        grab.UPGRADE_LAST_CHECK.clear()
        grab.UPGRADE_LAST_CHECK.update(self.old_upgrade)
        grab.PENDING_DELETE[:] = self.old_pending
        grab.FFMPEG, grab.FFPROBE, grab.YTDLP = self.old_ffmpeg, self.old_ffprobe, self.old_ytdlp
        self.tmp.cleanup()

    def _touch(self, name: str) -> Path:
        p = self.lib / name
        p.write_bytes(b"x")
        return p

    # ------------------------------------------------------------------ CAM detection

    def test_u01_cam_bracket_and_scene_token(self):
        self.assertTrue(grab.is_cam_release("Dune Part Two (2024) 1080p HDCAM x264-GRP"))
        self.assertTrue(grab.is_cam_release("Dune Part Two (2024) [CAM]"))
        self.assertTrue(grab.is_cam_release("Dune Part Two (2024) 720p HDTS"))
        self.assertFalse(grab.is_cam_release("Dune Part Two (2024) 1080p WEB-DL"))

    def test_u02_cam_token_only_counts_after_the_year(self):
        # a film literally called Cam keeps its title, because only the suffix is scanned
        self.assertFalse(grab.is_cam_release("Cam (2018) 1080p WEB-DL"))
        self.assertTrue(grab.is_cam_release("Cam (2018) 720p CAMRip"))
        self.assertFalse(grab.is_cam_release("Dune (2024) 1080p [tmdb-693134]"))

    # ------------------------------------------------------------------ library scans

    def test_u03_library_entries_digital_before_cam(self):
        self._touch("Dune Part Two (2024) [tmdb-693134] [CAM].mp4")
        self._touch("Dune Part Two (2024) [tmdb-693134].mp4")
        hits = grab.find_library_entries_for_tmdb(693134)
        self.assertEqual(len(hits), 2)
        self.assertFalse(grab.is_cam_release(hits[0].name))
        self.assertTrue(grab.is_cam_release(hits[1].name))
        self.assertEqual(grab.find_existing_in_library(693134), hits[0])

    def test_u04_cam_items_only_when_every_copy_is_cam(self):
        self._touch("Dune Part Two (2024) [tmdb-693134] [CAM].mp4")
        self._touch("Heat (1995) [tmdb-949] [CAM].mp4")
        self._touch("Heat (1995) [tmdb-949].mp4")
        ids = [tid for tid, _paths in grab.find_cam_library_items()]
        self.assertIn(693134, ids)
        self.assertNotIn(949, ids)

    # ------------------------------------------------------------------ ranking

    def test_u05_digital_only_excludes_cam(self):
        cam = dict(ROW_1080, quality="1080p", cam=True, hash="b" * 40)
        kept, why = grab.rank([cam], digital_only=True)
        self.assertEqual(kept, [])
        self.assertIn("digital", why)

    def test_u06_cam_never_outranks_digital_and_hashes_dedupe(self):
        digital = dict(ROW_1080, quality="720p", cam=False)
        cam = dict(ROW_1080, quality="1080p", cam=True, hash="c" * 40)
        dupe = dict(ROW_1080, quality="720p", cam=False, seeds=1)
        kept, why = grab.rank([cam, digital, dupe])
        self.assertEqual(why, "")
        self.assertFalse(kept[0]["cam"])
        self.assertEqual(len(kept), 2)          # the dupe shares a hash with `digital`
        self.assertTrue(kept[-1]["cam"])

    def test_u07_rank_seed_floor(self):
        low = dict(ROW_1080, quality="1080p", cam=False, seeds=1)
        kept, why = grab.rank([low])
        self.assertEqual(kept, [])
        self.assertIn("min_seeds", why)

    # ------------------------------------------------------------------ parsing

    def test_u08_parse_size_bytes(self):
        self.assertEqual(grab.parse_size_bytes("8.5 GB"), int(8.5 * 1024 ** 3))
        self.assertEqual(grab.parse_size_bytes("700 MiB"), 700 * 1024 ** 2)
        self.assertEqual(grab.parse_size_bytes("no size here"), 0)

    def test_u09_junk_release(self):
        self.assertTrue(grab.is_junk_release("Dune.Part.Two.2024.1080p.WEB-DL.exe"))
        self.assertTrue(grab.is_junk_release("Dune.Part.Two.2024.SAMPLE.mkv"))
        self.assertTrue(grab.is_junk_release("ab"))
        self.assertFalse(grab.is_junk_release("Dune.Part.Two.2024.1080p.WEB-DL.mkv"))

    def test_u10_quality_parse(self):
        self.assertEqual(grab.parse_quality_from_name("Film 2024 4K HDR"), "2160p")
        self.assertEqual(grab.parse_quality_from_name("Film 2024 1080p"), "1080p")
        self.assertEqual(grab.parse_quality_from_name("Film 2024"), "")

    def test_u11_release_languages_keep_regions_and_add_original(self):
        langs = grab.detect_release_languages("Film.2024.1080p.MULTi.VFQ.x264", META)
        bcps = [l["lang"] for l in langs]
        self.assertIn("fr-CA", bcps)
        self.assertEqual(bcps[0], "en")         # the original language is always first
        self.assertIn("mul", bcps)

    def test_u12_btih_base32_and_hex(self):
        raw = bytes(range(20))
        b32 = base64.b32encode(raw).decode()
        self.assertEqual(grab.extract_btih("magnet:?xt=urn:btih:" + b32), raw.hex())
        self.assertEqual(grab.extract_btih("magnet:?xt=urn:btih:" + "A" * 40), "a" * 40)

    # ------------------------------------------------------------------ scraped candidate gating

    def test_u13_scraped_candidates_gate_junk_ceiling_seeds_and_year(self):
        rows = [
            dict(ROW_1080, title="Dune.Part.Two.2024.1080p.WEB-DL.x264-GRP.exe"),
            dict(ROW_1080, title="Dune.Part.Two.2024.2160p.WEB-DL.x265-GRP", hash="d" * 40),
            dict(ROW_1080, title="Dune.Part.Two.2024.1080p.WEB-DL.x264-GRP", seeds=1, hash="e" * 40),
            dict(ROW_1080, title="Dune.Part.Two.2019.1080p.WEB-DL.x264-GRP", hash="f" * 40),
            dict(ROW_1080, title="Unrelated.Film.2024.1080p.WEB-DL.x264-GRP", hash="9" * 40),
            ROW_1080,
        ]
        out = grab._build_scraped_candidates("1337x", rows, META)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["quality"], "1080p")
        self.assertFalse(out[0]["cam"])
        self.assertTrue(out[0]["magnet"].startswith("magnet:?xt=urn:btih:"))

    def test_u14_parse_1337x_html(self):
        page = (
            '<table><tr><td class="coll-1 name"><a href="/torrent/55/dune-part-two-2024/">'
            'Dune Part Two 2024 1080p</a></td>'
            '<td class="coll-2 seeds">312</td><td class="coll-3 leeches">18</td>'
            '<td class="coll-4 size">8.4 GB</td>'
            '<td><a href="magnet:?xt=urn:btih:' + "a" * 40 + '">magnet</a></td></tr></table>'
        )
        rows = grab._parse_1337x_html(page, "1337x.to")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["seeds"], 312)
        self.assertEqual(rows[0]["size"], int(8.4 * 1024 ** 3))
        self.assertTrue(rows[0]["detail_url"].startswith("https://1337x.to/torrent/55/"))

    def test_u15_parse_ext_html_falls_back_to_dn(self):
        mag = "magnet:?xt=urn:btih:" + "b" * 40 + "&dn=Dune+Part+Two+2024+1080p"
        page = '<table><tr><td>' + '<a href="' + mag + '">magnet</a>' + '</td><td>120</td><td>4</td></tr></table>'
        rows = grab._parse_ext_html(page, "ext.to")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Dune Part Two 2024 1080p")
        self.assertEqual(rows[0]["seeds"], 120)

    # ------------------------------------------------------------------ supplemental dubs

    def test_u16_supplemental_dubs_only_missing_languages(self):
        primary = {"source": "yts", "hash": "a" * 40, "cam": False,
                   "languages": [{"lang": "en", "iso3": "eng", "label": "English"}]}
        ar = {"source": "1337x", "hash": "b" * 40, "cam": False, "seeds": 50, "track_count": 1,
              "languages": [{"lang": "ar", "iso3": "ara", "label": "Arabic"}]}
        fr = {"source": "ext", "hash": "c" * 40, "cam": False, "seeds": 40, "track_count": 1,
              "languages": [{"lang": "fr", "iso3": "fra", "label": "French"}]}
        en_only = {"source": "1337x", "hash": "d" * 40, "cam": False, "seeds": 60, "track_count": 1,
                   "languages": [{"lang": "en", "iso3": "eng", "label": "English"}]}
        cam = dict(ar, hash="e" * 40, cam=True)
        grab.CFG["max_dub_sources"] = 2
        chosen = grab.select_supplemental_dub_sources(primary, [en_only, ar, fr, cam], META)
        self.assertEqual([c["hash"] for c in chosen], ["b" * 40, "c" * 40])
        self.assertEqual(chosen[0]["target_languages"][0]["lang"], "ar")

    def test_u17_supplemental_mux_cmd_maps_base_and_dub_streams(self):
        base = [{"lang": "en", "title": "English"}, {"lang": "fr", "title": "French"}]
        dubs = [(Path("dub.mp4"), 0, {"iso3": "ara", "label": "Arabic"})]
        cmd = grab.build_supplemental_mux_cmd(Path("base.mp4"), base, dubs, Path("out.mp4"))
        self.assertEqual(cmd.count("-map"), 4)                  # 1 video + 2 base audio + 1 dub
        self.assertIn("0:a:1", cmd)
        self.assertIn("1:a:0", cmd)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertIn("language=ara", cmd)
        self.assertIn("title=Arabic", cmd)
        self.assertEqual(cmd[cmd.index("-disposition:a:0") + 1], "default")
        self.assertEqual(cmd[cmd.index("-disposition:a:2") + 1], "0")

    # ------------------------------------------------------------------ config

    def test_u18_enabled_indexers_from_config(self):
        grab.CFG["indexers_enabled"] = ["YTS", " ext ", ""]
        self.assertEqual(grab.enabled_indexers(), ["yts", "ext"])

    def test_u19_load_config_clamps(self):
        cfg_path = Path(self.tmp.name) / "grab.json"
        cfg_path.write_text(json.dumps({
            "library_root": str(self.lib), "staging_root": str(self.stage),
            "cam_upgrade_interval_hours": 0, "dub_sync_tolerance_sec": 0,
            "indexer_timeout_sec": 999, "indexers_enabled": "yts", "x1337_hosts": [],
        }), encoding="utf-8")
        cfg = grab.load_config(str(cfg_path))
        self.assertEqual(cfg["cam_upgrade_interval_hours"], 0.25)
        self.assertEqual(cfg["dub_sync_tolerance_sec"], 0.5)
        self.assertEqual(cfg["indexer_timeout_sec"], 20)
        self.assertEqual(cfg["indexers_enabled"], ["yts"])
        self.assertEqual(list(cfg["x1337_hosts"]), list(grab.X1337_HOSTS))

    # ------------------------------------------------------------------ HTTP

    def _serve(self):
        srv = grab.Server(("127.0.0.1", 0), grab.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def test_u20_health_reports_indexers_and_cam_settings(self):
        port = self._serve()
        body = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/health").read())
        self.assertEqual(body["version"], grab.VERSION)
        self.assertEqual(body["indexers_enabled"], ["yts", "1337x", "ext"])
        self.assertTrue(body["yt_m3u8_only"])
        self.assertIn("cam_upgrade_interval_hours", body)

    def test_u21_upgrade_404_without_a_cam_entry(self):
        port = self._serve()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/upgrade?tmdb=949&force=1", data=b"", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 404)
        self.assertIn("no [CAM]", json.loads(ctx.exception.read())["error"])

    def test_u22_upgrade_cooldown_skips(self):
        grab.UPGRADE_LAST_CHECK[949] = time.time()
        res = grab.trigger_cam_upgrade_for_tmdb(949, force_recheck=False)
        self.assertTrue(res["skipped"])
        self.assertEqual(res["reason"], "cooldown")

    # ------------------------------------------------------------------ filing & upgrade

    def test_u23_finalize_removes_the_replaced_cam_copy(self):
        old = self._touch("Dune Part Two (2024) [tmdb-693134] [CAM].mp4")
        video = self.stage / "downloaded.mp4"
        video.write_bytes(b"v")
        job = grab.new_job(693134)
        job.update(title="Dune Part Two", year="2024", cam=False,
                   replaces_path=str(old), replaces_all=[str(old)])
        self.assertTrue(grab.finalize(job, video))
        self.assertFalse(old.exists())
        self.assertEqual(job["state"], "done")
        self.assertTrue(Path(job["path"]).is_file())

    def test_u24_finalize_queues_a_locked_cam_copy(self):
        old = self._touch("Dune Part Two (2024) [tmdb-693134] [CAM].mp4")
        video = self.stage / "downloaded.mp4"
        video.write_bytes(b"v")
        job = grab.new_job(693134)
        job.update(title="Dune Part Two", year="2024", replaces_path=str(old))
        locked = OSError("in use")
        locked.winerror = 32
        with mock.patch.object(Path, "unlink", side_effect=locked):
            self.assertTrue(grab.finalize(job, video))
        self.assertIn(str(old), grab.PENDING_DELETE)
        self.assertTrue(old.exists())

    # ------------------------------------------------------------------ verification

    def test_u25_cam_job_is_exempt_from_the_resolution_gate(self):
        video = self.stage / "Dune.Part.Two.2024.1080p.HDCAM.x264-GRP.mkv"
        video.write_bytes(b"v")
        job = grab.new_job(693134)
        job.update(title="Dune Part Two", year="2024", runtime=166, quality="1080p",
                   cam=True, size=0, state="handed_off")
        grab.CFG["min_size_gb"] = 6
        self.assertTrue(grab.finalize(job, video))
        self.assertEqual(job["state"], "done")

    def test_u26_locked_move_does_not_re_mux(self):
        video = self.stage / "downloaded.mp4"
        video.write_bytes(b"v")
        job = grab.new_job(693134)
        job.update(title="Dune Part Two", year="2024", runtime=166, quality="1080p",
                   cam=False, state="handed_off",
                   audio_tracks=[{"index": 1, "iso3": "eng", "label": "English"}])
        mux = mock.Mock(return_value=True)
        locked = OSError("in use")
        locked.winerror = 32
        with mock.patch.object(grab, "mux_audio_tracks", mux), \
             mock.patch.object(Path, "unlink", side_effect=locked):
            grab.finalize(job, video)
        with mock.patch.object(grab, "mux_audio_tracks", mux):
            self.assertTrue(grab.finalize(job, video))
        self.assertEqual(job["state"], "done")
        self.assertEqual(mux.call_count, 1)      # the locked retry must not mux a second time


if __name__ == "__main__":
    unittest.main(verbosity=2)