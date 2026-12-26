import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest

from cuento import export as X
from cuento import project as P

FF = ["ffmpeg", "-v", "error", "-y"]


def block(id, a, b, source="A", **kw):
    return {"id": id, "type": "block", "source": source, "in": a, "out": b, "text": "", "audio": "lav", **kw}


def doc(*seq):
    d = P.empty_doc("t")
    d["sources"]["A"] = {"proxy": "/none", "camera": "/none", "lav": None, "frames": 240}
    d["seq"] = list(seq)
    P.normalize(d)
    return d


class Plan(unittest.TestCase):
    def test_segments(self):
        d = doc(block("a", 10, 20), block("b", 20, 30), {"id": "g", "type": "gap", "dur": 5}, block("c", 50, 60))
        segs, total = X.segments(d)
        self.assertEqual(total, 35)
        self.assertEqual([(s["type"], s["at"], s["dur"]) for s in segs], [("block", 0, 20), ("gap", 20, 5), ("block", 25, 10)])

    def test_gain_change_at_a_split_has_no_fade(self):
        a, b = X.segments(doc(block("a", 10, 20), block("b", 20, 30, gain=3)))[0]
        self.assertTrue(a["joins"] and b["joined"])
        self.assertNotIn("t=out", X.sound_filter(a, []))
        self.assertNotIn("t=in", X.sound_filter(b, []))

    def test_range(self):
        d = doc(block("a", 10, 20), block("b", 100, 130))
        segs, total = X.segments(d, 5, 15)
        self.assertEqual(total, 10)
        self.assertEqual([(s["in"], s["out"], s["at"]) for s in segs], [(15, 20, 0), (100, 105, 5)])
        for bad in ((5, 5), (0, 41), (-1, 5)):
            with self.assertRaises(P.OpError):
                X.segments(d, *bad)

    def test_effects_follow_the_heard_track(self):
        fx = [{"track": "a2", "start": 5, "dur": 5, "chain": [{"type": "eq", "warmth": 2}]}]
        lav, cam = X.segments(doc(block("a", 0, 20), block("b", 50, 70, audio="cam")))[0]
        self.assertIn("bass=f=220:g=2:enable", X.sound_filter(lav, fx))
        self.assertNotIn("bass", X.sound_filter(cam, fx))
        self.assertEqual(X.effect_filters([{"type": "reverb"}]), ([], ["reverb"]))

    def test_missing_original_is_named_not_replaced(self):
        d = doc(block("a", 0, 20))
        self.assertEqual(X.inputs(d, X.segments(d)[0])[1], ["/none"])
        with self.assertRaises(P.OpError):
            X.run(d, "/tmp", "/tmp/never.mp4")


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class Render(unittest.TestCase):
    """Every source frame has its own grey level, so the exported file shows which frame it came from."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.cam = os.path.join(cls.dir, "A.mov")
        subprocess.run([*FF, "-f", "lavfi", "-i", "color=c=black:s=320x180:r=24000/1001:d=5.005,format=yuv420p,geq=lum='16+mod(N*7,211)':cb=128:cr=128",
                        "-f", "lavfi", "-i", "sine=f=440:r=48000:d=5.005", "-c:v", "libx264", "-qp", "0", "-colorspace", "bt709",
                        "-c:a", "pcm_s16le", cls.cam], check=True)
        cls.lav = os.path.join(cls.dir, "A.wav")
        subprocess.run([*FF, "-f", "lavfi", "-i", "sine=f=1000:r=48000:d=5.005", cls.lav], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)

    def doc(self, *seq):
        d = doc(*seq)
        d["sources"]["A"].update(proxy=self.cam, camera=self.cam, lav=self.lav, frames=120)
        return d

    def export(self, d, name="out.mp4", **kw):
        out = os.path.join(self.dir, name)
        if os.path.exists(out):
            os.remove(out)
        return X.run(d, self.dir, out, **kw)

    def greys(self, path):
        raw = subprocess.run([*FF, "-i", path, "-vf", "crop=2:2,extractplanes=y,format=gray10le", "-f", "rawvideo", "-"],
                             capture_output=True, check=True).stdout
        return [int.from_bytes(raw[i:i + 2], "little") / 4 for i in range(0, len(raw), 8)]

    def rms(self, path):
        raw = subprocess.run([*FF, "-i", path, "-f", "f32le", "-ac", "1", "-"], capture_output=True, check=True).stdout
        import array
        a = array.array("f", raw[: len(raw) // 4 * 4])
        return (sum(x * x for x in a) / len(a)) ** 0.5

    def test_exact_frames_in_order(self):
        d = self.doc(block("a", 10, 22), {"id": "g", "type": "gap", "dur": 4}, block("b", 0, 6), block("c", 90, 100))
        r = self.export(d, "cut.mov", fmt="prores")
        want = [16 + n * 7 % 211 for n in [*range(10, 22), 0, 0, 0, 0, *range(6), *range(90, 100)]]
        got = self.greys(r["file"])
        self.assertEqual(len(got), 32)
        self.assertTrue(all(abs(g - w) <= 2 for g, w in zip(got, want)), (got, want))

    def test_sound_length_and_gain(self):
        seg = X.segments(self.doc(block("a", 10, 34)))[0]
        files = {("A", "lav"): (self.lav, 0.0, 0.0)}
        raw = os.path.join(self.dir, "s.f32")
        peaks = []
        for gain in (0, 6):
            seg[0]["gain"] = gain
            peaks.append(X._write_sound({"audio_fx": []}, seg, files, raw, 0, lambda: None))
            self.assertEqual(os.path.getsize(raw), 24 * 2002 * 8)
        self.assertAlmostEqual(peaks[0], 0.125, delta=0.003)   # mono to stereo keeps the level
        self.assertAlmostEqual(peaks[1] / peaks[0], 1.995, delta=0.02)

    def test_short_source_is_held_and_reported(self):
        r = self.export(self.doc(block("a", 110, 130)))
        self.assertEqual(r["frames"], 20)
        self.assertIn("10 frames past the end", " ".join(r["warnings"]))

    def test_job_cancel_and_no_overwrite(self):
        d = self.doc(block("a", 0, 120))

        class FakeProject:
            name, cache, sent = "t", self.dir, []

            def notify(self, ev):
                self.sent.append(ev)
        p = FakeProject()
        p.doc = d
        out = os.path.join(self.dir, "job.mp4")
        X.start(p, file=out)
        with self.assertRaises(P.OpError):
            X.start(p, file=out + "2.mp4")
        X.cancel(p)
        for t in threading.enumerate():
            if t is not threading.current_thread() and t.daemon:
                t.join(20)
        self.assertEqual(X.status(p)["status"], "cancelled")
        self.assertFalse(os.path.exists(out) or os.path.exists(out + ".part"))
        open(out, "w").close()
        with self.assertRaises(P.OpError):
            X.start(p, file=out)
        json.dumps(p.sent)


if __name__ == "__main__":
    unittest.main()
