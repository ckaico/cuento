"""Export the active cut as one finished video file.

Each clip is decoded from the camera original, cut to the exact frame, and piped
into a single encoder, so the whole video is encoded once. Layers are rendered
as ProRes 4444 masters (cached by content hash) and laid over the picture. Sound
is the track heard in the editor, per clip, with its gain, the short fades at
cuts and the effects marked on the timeline.

Proxies are never used unless a draft is asked for: a missing original stops the
export and names the file. An export never writes over an existing file.
"""
import array
import functools
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time

from . import render
from .project import FPS_DEN, FPS_NUM, STAGE, OpError, layer_hash, seq_layout

RATE = 48000
SAMPLES = RATE * FPS_DEN // FPS_NUM   # samples per frame: exactly 2002
FADE = 0.006                          # seconds, the same fade the editor plays at a cut
SIZES = {"1080p": (1920, 1080), "4k": (3840, 2160)}
FORMATS = {"h264": ".mp4", "prores": ".mov"}
Z_ORDER = {"background": 1, "behind_person": 2, "above_person": 3}
HDR = ("arib-std-b67", "smpte2084")
FFMPEG = ["nice", "-n", "10", "ffmpeg", "-v", "error", "-nostdin", "-y"]


class Cancelled(Exception):
    pass


def folder():
    return os.environ.get("CUENTO_EXPORTS") or os.path.expanduser("~/Movies/Cuento")


# ---------------------------------------------------------------- what to export

def segments(doc, start=0, end=None):
    """The timeline between two frames as [{source, in, out, audio, gain, at, joined, joins}] and gaps.

    `joined`/`joins` say the media runs on from the previous / into the next segment, so no fade belongs there.
    """
    items, total = seq_layout(doc["seq"])
    end = total if end is None else end
    if not 0 <= start < end <= total:
        raise OpError(f"range {start}-{end} is outside the timeline (0-{total})")
    out = []
    for it, s, d in items:
        a, b = max(s, start), min(s + d, end)
        if a >= b:
            continue
        seg = {"type": it["type"], "at": a - start, "dur": b - a, "joined": False, "joins": False}
        if it["type"] == "block":
            seg.update(source=it["source"], audio=it.get("audio") or "lav", gain=it.get("gain") or 0,
                       **{"in": it["in"] + a - s, "out": it["in"] + b - s})
            p = out[-1] if out else None
            if p and p["type"] == "block" and p["source"] == seg["source"] and p["out"] == seg["in"] and p["audio"] == seg["audio"]:
                if p["gain"] == seg["gain"]:   # a split with nothing changed: one piece of media
                    p["out"], p["dur"] = seg["out"], p["dur"] + seg["dur"]
                    continue
                p["joins"] = seg["joined"] = True
        out.append(seg)
    return out, end - start


def _usable(path):
    # a cloud file that is online-only can read as zero bytes
    return bool(path) and os.path.isfile(path) and os.path.getsize(path) > 0


def _probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "stream=codec_type,width,height,channels,color_space,color_transfer", "-of", "json", path],
                       capture_output=True, text=True)
    try:
        streams = json.loads(r.stdout)["streams"]
    except (ValueError, KeyError):
        streams = []
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    return {"width": v.get("width", 0), "height": v.get("height", 0), "matrix": v.get("color_space"),
            "transfer": v.get("color_transfer"), "channels": next((s.get("channels") for s in streams if s.get("codec_type") == "audio"), 0)}


def inputs(doc, segs, draft=False, cache=None):
    """Which file each source's picture and sound come from. Returns (files, missing)."""
    files, missing = {}, []
    for seg in segs:
        if seg["type"] != "block":
            continue
        sid = seg["source"]
        src = doc["sources"][sid]
        picture = src["proxy"] if draft else src.get("camera")
        if (sid, "v") not in files:
            files[sid, "v"] = picture
            if not _usable(picture):
                missing.append(picture or f"{sid}: no camera original set")
        if (sid, seg["audio"]) in files:
            continue
        proxy = (src["proxy"], 0.0, 0.0)
        if seg["audio"] == "cam":
            copy = os.path.join(cache or "", f"{sid}.cam.m4a")
            if _usable(src.get("camera")) or not draft:
                sound = (src.get("camera"), 0.0, 0.0)
            else:   # without the extracted camera mic the editor plays the lav too
                sound = (copy, 0.0, 0.0) if _usable(copy) else proxy
        elif src.get("lav") and (_usable(src["lav"]) or not draft):
            sync = src.get("sync") or {}
            sound = (src["lav"], sync.get("a", 0.0), sync.get("b", 0.0))
        else:
            sound = proxy
        files[sid, seg["audio"]] = sound
        if not _usable(sound[0]) and sound[0] != picture:
            missing.append(sound[0] or f"{sid}: no sound file")
    return files, sorted(set(missing))


def check(p):
    """What the export panel needs: length, whether the originals are there, and whether 4K is worth offering."""
    if not p.doc["seq"]:
        raise OpError("the timeline is empty")
    segs, total = segments(p.doc)
    files, missing = inputs(p.doc, segs, cache=p.cache)
    widths = [_probe(f)["width"] for (_, kind), f in files.items() if kind == "v" and _usable(f)]
    return {"frames": total, "missing": missing, "sizes": [s for s, (w, _) in SIZES.items() if s == "1080p" or max(widths, default=0) >= w],
            "layers": len(p.doc["layers"]), "folder": folder().replace(os.path.expanduser("~"), "~", 1), "job": status(p)}


# ---------------------------------------------------------------- sound

def effect_filters(chain):
    """An effect chain as ffmpeg filters. Returns (filters, names of effects that are not supported)."""
    out, unknown = [], []
    for fx in chain:
        kind = fx.get("type")
        try:
            if kind == "eq":
                bands = {"warmth": "bass=f=220:g={:g}", "bass": "bass=f=100:g={:g}",
                         "presence": "equalizer=f=3500:t=q:w=0.9:g={:g}", "treble": "treble=f=8000:g={:g}"}
                for k, v in fx.items():
                    if k in bands:
                        out.append(bands[k].format(float(v)))
                    elif k != "type":
                        unknown.append(f"eq {k}")
            elif kind in ("highpass", "lowpass"):
                out.append(f"{kind}=f={float(fx['hz']):g}")
            elif kind == "gain":
                out.append(f"volume={float(fx['db']):g}dB")
            else:
                unknown.append(str(kind))
        except (KeyError, TypeError, ValueError):
            unknown.append(str(kind))
    return out, unknown


def sound_filter(seg, effects, start=0, mono=False):
    """The ffmpeg audio filter for one segment. `effects` are timeline ranges; `start` is where the export begins."""
    f = [f"aresample={RATE}", "aformat=sample_fmts=flt:channel_layouts=stereo"]
    if mono:   # both sides at full level, as the browser plays it; ffmpeg's own upmix is 3 dB quieter
        f.insert(1, "pan=stereo|c0=c0|c1=c0")
    if seg["gain"]:
        f.append(f"volume={seg['gain']:g}dB")
    track = "a1" if seg["audio"] == "cam" else "a2"
    for fx in effects:
        a, b = fx["start"] - start - seg["at"], fx["start"] - start + fx["dur"] - seg["at"]
        if fx["track"] != track or b <= 0 or a >= seg["dur"]:
            continue
        for flt in effect_filters(fx["chain"])[0]:
            whole = a <= 0 and b >= seg["dur"]
            f.append(flt if whole else f"{flt}:enable='between(t,{max(0, a) * FPS_DEN / FPS_NUM:.6f},{b * FPS_DEN / FPS_NUM:.6f})'")
    n = seg["dur"] * SAMPLES
    f += ["apad", f"atrim=end_sample={n}"]
    fade = min(round(FADE * RATE), n // 2)
    if not seg["joined"]:
        f.append(f"afade=t=in:ss=0:ns={fade}")
    if not seg["joins"]:
        f.append(f"afade=t=out:ss={n - fade}:ns={fade}")
    return ",".join(f)


def _write_sound(doc, segs, files, out_file, start, stop):
    """Every segment's sound, one after another, as 32-bit float stereo. Returns the peak (1.0 is full scale)."""
    peak, mono = 0.0, {}
    with open(out_file, "wb") as out:
        for seg in segs:
            stop()
            want = seg["dur"] * SAMPLES * 8
            if seg["type"] == "gap":
                out.write(bytes(want))
                continue
            path, a, b = files[seg["source"], seg["audio"]]
            if path not in mono:
                mono[path] = _probe(path)["channels"] == 1
            t = max(0.0, a + (1 + b) * seg["in"] * FPS_DEN / FPS_NUM)
            r = subprocess.run([*FFMPEG, "-ss", f"{t:.6f}", "-t", f"{seg['dur'] * FPS_DEN / FPS_NUM + 0.5:.3f}", "-i", path,
                                "-map", "0:a:0", "-af", sound_filter(seg, doc["audio_fx"], start, mono[path]), "-f", "f32le", "-"], capture_output=True)
            if r.returncode != 0:
                raise render.RenderError(f"sound of {os.path.basename(path)}: {r.stderr.decode()[-300:]}")
            data = r.stdout[:want]
            pcm = array.array("f")
            pcm.frombytes(data[: len(data) // 4 * 4])
            if pcm:
                peak = max(peak, max(pcm), -min(pcm))
            out.write(data + bytes(want - len(data)))
    return peak


# ---------------------------------------------------------------- picture

def _decoder(path, seg, size, pix_fmt, info):
    w, h = size
    # start a hair before the frame, so rounding in the file's timestamps can never skip it
    t = max(0.0, seg["in"] * FPS_DEN / FPS_NUM - 0.002)
    vf = (f"fps={FPS_NUM}/{FPS_DEN}:start_time=0,"
          f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos"
          f":in_color_matrix={'auto' if info['matrix'] not in (None, 'unknown') else 'bt709'}:out_color_matrix=bt709:out_range=tv,"
          f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,format={pix_fmt}")
    return [*FFMPEG, "-ss", f"{t:.6f}", "-i", path, "-map", "0:v:0", "-vf", vf, "-frames:v", str(seg["dur"]),
            "-f", "rawvideo", "-"]


@functools.cache
def _apple_prores():
    """Apple's own encoder, many times faster, when this ffmpeg has it."""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True)
    return "prores_videotoolbox" in r.stdout


def encoder_args(fmt, size, sound, layers, out_file):
    """layers: [(file, first frame inside the layer, frame it appears at, frames shown)], bottom first."""
    w, h = size
    pix, blend = ("yuv420p", "yuv420") if fmt == "h264" else ("yuv422p10le", "yuv422p10")
    fps = f"{FPS_NUM}/{FPS_DEN}"
    args = [*FFMPEG, "-f", "rawvideo", "-pix_fmt", pix, "-s", f"{w}x{h}", "-framerate", fps, "-color_range", "tv",
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-i", "pipe:0",
            "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i", sound]
    chain = [f"[0:v]settb={FPS_DEN}/{FPS_NUM},setpts=N[v0]"]
    for i, (path, skip, at, frames) in enumerate(layers):
        args += ["-i", path]
        chain.append(f"[{i + 2}:v]trim=start_frame={skip}:end_frame={skip + frames},settb={FPS_DEN}/{FPS_NUM},setpts=N+{at},"
                     f"scale={w}:{h}:flags=lanczos[l{i}]")
        chain.append(f"[v{i}][l{i}]overlay=eof_action=pass:repeatlast=0:format={blend}[v{i + 1}]")
    args += ["-filter_complex", ";".join(chain), "-map", f"[v{len(layers)}]", "-map", "1:a", "-r", fps,
             "-color_range", "tv", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]
    if fmt == "h264":
        args += ["-c:v", "libx264", "-preset", "medium" if h <= 1080 else "fast", "-crf", "18", "-pix_fmt", pix,
                 "-c:a", "aac", "-b:a", "320k", "-movflags", "+faststart", "-f", "mp4"]
    else:
        args += ["-c:v", "prores_videotoolbox", "-allow_sw", "1", "-profile:v", "hq", "-pix_fmt", "p210le"] if _apple_prores() else \
                ["-c:v", "prores_ks", "-profile:v", "3", "-vendor", "apl0", "-pix_fmt", pix]
        args += ["-c:a", "pcm_s24le", "-f", "mov"]
    return args + [out_file]


def _black(size, fmt):
    n = size[0] * size[1]
    if fmt == "h264":
        return b"\x10" * n + b"\x80" * (n // 2)
    return b"\x40\x00" * n + b"\x00\x02" * n


def _write_picture(segs, files, infos, size, fmt, pipe, stop, step):
    """Exactly `dur` frames per segment go down the pipe. Returns the frames a source was too short to give."""
    pix = "yuv420p" if fmt == "h264" else "yuv422p10le"
    black = _black(size, fmt)
    short = 0
    for seg in segs:
        frame, got = black, 0
        if seg["type"] == "block":
            path = files[seg["source"], "v"]
            with tempfile.TemporaryFile() as err:
                dec = subprocess.Popen(_decoder(path, seg, size, pix, infos[path]), stdout=subprocess.PIPE, stderr=err)
                try:
                    while got < seg["dur"]:
                        stop()
                        data = dec.stdout.read(len(black))
                        if len(data) < len(black):
                            break
                        frame = data
                        pipe.write(frame)
                        got += 1
                        step()
                finally:
                    dec.kill()
                    dec.wait()
                    dec.stdout.close()
                if not got:
                    err.seek(0)
                    raise render.RenderError(f"no picture from {os.path.basename(path)} at frame {seg['in']}: {err.read().decode()[-300:]}")
            short += seg["dur"] - got
        for _ in range(seg["dur"] - got):   # a gap, or the last frame held when the file ends early
            stop()
            pipe.write(frame)
            step()
    return short


# ---------------------------------------------------------------- one export

def run(doc, cache, out_file, fmt="h264", size="1080p", start=0, end=None, draft=False,
        progress=lambda stage, done, total: None, stop=lambda: None, slot=None):
    """Render to out_file. Returns {file, frames, seconds, bytes, warnings}."""
    segs, total = segments(doc, start, end)
    files, missing = inputs(doc, segs, draft, cache)
    if missing:
        raise OpError("cannot read: " + ", ".join(missing) + ("" if draft else ". Connect the drive, or export a draft from proxies."))
    infos = {f: _probe(f) for (_, kind), f in files.items() if kind == "v"}
    for f, i in infos.items():
        if i["transfer"] in HDR:
            raise OpError(f"{os.path.basename(f)} is HDR, which export cannot convert yet")
    wh, warnings = SIZES[size], []
    end = start + total

    layers = sorted((l for l in doc["layers"] if l["start"] < end and l["start"] + l["dur"] > start), key=lambda l: Z_ORDER.get(l["z"], 3))
    scale = wh[0] // STAGE[0]
    placed = []
    for i, l in enumerate(layers):
        master = os.path.join(cache, "renders", f"{layer_hash(l)}{'@2x' if scale == 2 else ''}.mov")
        if not os.path.exists(master):
            def on_frame(f, n):
                stop()
                progress(f"layer {i + 1} of {len(layers)}", f, n)
            with slot or threading.Lock():
                stop()
                try:
                    render.render_layer(l, master, kind="master", scale=scale, progress=on_frame)
                except render.RenderError as e:
                    raise render.RenderError(f"layer “{l['name']}”: {e}")
        a, b = max(l["start"], start), min(l["start"] + l["dur"], end)
        placed.append((master, a - l["start"], a - start, b - a))
        if l["z"] != "above_person":
            warnings.append(f"layer “{l['name']}” is drawn over the picture: there is no person matte yet")
    for fx in doc["audio_fx"]:
        unknown = effect_filters(fx["chain"])[1]
        if unknown and fx["start"] < end and fx["start"] + fx["dur"] > start:
            warnings.append(f"audio effect not applied: {', '.join(unknown)}")

    part = f"{out_file}.part"
    work = tempfile.mkdtemp(prefix="cuento-export-")
    enc = None
    try:
        progress("sound", 0, total)
        sound = os.path.join(work, "sound.f32")
        peak = _write_sound(doc, segs, files, sound, start, stop)
        if peak > 1:
            warnings.append("sound goes over full scale and will clip: lower the clip gain")
        done = [0]

        def step():
            done[0] += 1
            progress("video", done[0], total)

        with open(os.path.join(work, "log"), "w+b") as log:
            enc = subprocess.Popen(encoder_args(fmt, wh, sound, placed, part), stdin=subprocess.PIPE, stderr=log)
            try:
                short = _write_picture(segs, files, infos, wh, fmt, enc.stdin, stop, step)
                enc.stdin.close()
                code = enc.wait()
            except BrokenPipeError:
                code = enc.wait() or 1
            if code != 0:
                log.seek(0)
                raise render.RenderError(f"encode failed: {log.read().decode()[-400:]}")
        if short:
            warnings.append(f"{short} frames past the end of a source: the last picture is held")
        got = _count(part)
        if got != total:
            raise render.RenderError(f"the file has {got} frames, the timeline {total}")
        if os.path.exists(out_file):
            raise OpError(f"{out_file} already exists")
        os.rename(part, out_file)
        return {"file": out_file, "frames": total, "seconds": round(total * FPS_DEN / FPS_NUM, 2),
                "bytes": os.path.getsize(out_file), "warnings": warnings}
    finally:
        if enc and enc.poll() is None:
            enc.kill()
            enc.wait()
        if os.path.exists(part):
            os.remove(part)
        shutil.rmtree(work, ignore_errors=True)


def _count(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=nb_frames",
                        "-of", "csv=p=0", path], capture_output=True, text=True)
    n = r.stdout.strip().strip(",")
    return int(n) if n.isdigit() else None


# ---------------------------------------------------------------- background job, one at a time

_guard = threading.Lock()
_job = None


def status(p):
    j = _job
    return {k: v for k, v in j.items() if not k.startswith("_")} if j and j["project"] == p.name else None


def _target(p, fmt, draft, file):
    ext = FORMATS[fmt]
    if file:
        if not os.path.isabs(file) or not file.lower().endswith(ext) or not os.path.isdir(os.path.dirname(file)):
            raise OpError(f"file is an absolute path ending in {ext}, in a folder that exists")
        if os.path.exists(file):
            raise OpError(f"{file} already exists; pick a new name")
        return file
    os.makedirs(folder(), exist_ok=True)
    name = re.sub(r"[/:\\\0]+", "-", f"{p.name} {p.doc.get('version', 'A')}{' draft' if draft else ''} {time.strftime('%Y-%m-%d %H.%M.%S')}")
    return os.path.join(folder(), name + ext)


def start(p, format="h264", size="1080p", start=None, end=None, draft=False, file=None, slot=None):
    global _job
    if format not in FORMATS or size not in SIZES:
        raise OpError(f"format is one of {list(FORMATS)}, size one of {list(SIZES)}")
    doc = json.loads(json.dumps(p.doc))   # edits made while it runs do not change this export
    first, last = int(start or 0), None if end is None else int(end)
    segs, total = segments(doc, first, last)
    missing = inputs(doc, segs, draft, p.cache)[1]
    if missing:
        raise OpError("cannot read: " + ", ".join(missing))
    with _guard:
        if _job and _job["status"] == "running":
            raise OpError(f"an export of {_job['project']} is already running")
        job = _job = {"project": p.name, "status": "running", "stage": "starting", "done": 0, "total": total,
                      "file": _target(p, format, draft, file), "warnings": [], "error": None, "_cancel": False, "_sent": 0.0}

    def tell():
        p.notify({"type": "export", "job": status(p)})

    def progress(stage, done, n):
        changed = stage != job["stage"]
        job.update(stage=stage, done=done, total=n)
        if changed or time.monotonic() - job["_sent"] > 0.4:
            job["_sent"] = time.monotonic()
            tell()

    def stop():
        if job["_cancel"]:
            raise Cancelled()

    def work():
        try:
            r = run(doc, p.cache, job["file"], format, size, first, last, draft, progress, stop, slot)
            job.update(status="done", done=total, total=total, **r)
        except Cancelled:
            job.update(status="cancelled")
        except Exception as e:
            job.update(status="error", error=str(e))
        tell()

    threading.Thread(target=work, daemon=True).start()
    return status(p)


def cancel(p):
    if _job and _job["project"] == p.name and _job["status"] == "running":
        _job["_cancel"] = True
    return status(p)


def reveal(p):
    """Show the finished file in Finder."""
    j = status(p)
    if not j or j["status"] != "done" or not os.path.exists(j["file"]):
        raise OpError("no finished export to show")
    subprocess.run(["open", "-R", j["file"]])
    return j
