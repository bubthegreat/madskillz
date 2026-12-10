# /// script
# requires-python = ">=3.11"
# dependencies = ["mido>=1.3", "numpy>=1.26", "lameenc>=1.7"]
# ///
"""song_sketch: TOML song spec -> MIDI + mp3 guide track + Suno prompt files.

Everything deterministic happens here so the agent only writes the spec:
arrangement (strum, bass, brass, drums), melody (explicit or auto-generated),
a numpy synth render, mp3 encoding, Suno field validation and prompt files.

Run: uv run song_sketch.py SPEC.toml [--out DIR] [--no-audio]
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

import mido
import numpy as np

PPQ = 480
BAR = PPQ * 4
SR = 44100
PCS = {"C": 0, "C#": 1, "Db": 1, "D": 2, "D#": 3, "Eb": 3, "E": 4, "F": 5, "F#": 6, "Gb": 6,
       "G": 7, "G#": 8, "Ab": 8, "A": 9, "A#": 10, "Bb": 10, "B": 11}
QUAL = {"": (0, 4, 7), "m": (0, 3, 7), "7": (0, 4, 7, 10), "m7": (0, 3, 7, 10),
        "maj7": (0, 4, 7, 11), "sus4": (0, 5, 7), "dim": (0, 3, 6)}
CHORD_RE = re.compile(r"^([A-G][#b]?)(maj7|m7|sus4|dim|m|7)?$")
NOTE_RE = re.compile(r"^([A-G][#b]?)(-?\d)$")
MAJOR, MINOR = (0, 2, 4, 5, 7, 9, 11), (0, 2, 3, 5, 7, 8, 10)
ROLES = ("intro", "verse", "pre", "chorus", "bridge", "tag")
REGISTER = {"low": 55, "mid": 58, "high": 62}  # melody centre (MIDI note)
ROLE_REGISTER = {"verse": "low", "pre": "mid", "chorus": "high", "tag": "high"}
LIMITS = {"title": 256, "style": 1000, "negative_style": 1000, "lyrics": 5000}  # Suno field caps
SYL_BREAK = "·"  # optional silent syllable break inside a word: pipe·line

KICK, SNARE, CLAP, HAT, LTOM, MTOM, HTOM, CRASH, HCONGA, LCONGA, SHAKER = 36, 38, 39, 42, 45, 47, 50, 49, 63, 64, 70
# part -> (channel, GM program, mix gain, pan 0=left..1=right)
PARTS = {"lead": (0, 65, 0.9, 0.5), "strum": (1, 24, 0.33, 0.3), "bass": (2, 32, 0.7, 0.5),
         "brass": (3, 61, 0.3, 0.7), "drums": (9, None, 0.6, 0.5)}


class SpecError(Exception):
    pass


@dataclass(frozen=True)
class Chord:
    root: int
    ivs: tuple[int, ...]

    def voicing(self, low: int) -> list[int]:
        return sorted(low + (self.root + iv - low) % 12 for iv in self.ivs)


@dataclass
class Sec:
    label: str
    key: str                              # section type name in the spec
    role: str
    bars: list[list[tuple[Chord, int]]]   # per bar: (chord, first eighth slot)
    sung: list[str]                       # lines that get melody notes
    text: list[str]                       # every lyric line, for the prompt
    transpose: int
    melody: list[str]
    register: str

    def chord_at(self, bar: int, slot: int) -> Chord:
        current = self.bars[bar][0][0]
        for ch, start in self.bars[bar]:
            if slot >= start:
                current = ch
        return current


def parse_chord(name: str, transpose: int) -> Chord:
    m = CHORD_RE.match(name)
    if not m:
        raise SpecError(f"bad chord '{name}' (use e.g. D, Bm, E7, Am7, Cmaj7, Gsus4, Bdim)")
    return Chord((PCS[m[1]] + transpose) % 12, QUAL[m[2] or ""])


def parse_note(name: str) -> int:
    m = NOTE_RE.match(name)
    if not m:
        raise SpecError(f"bad note '{name}' (use e.g. F#3, Bb4; C4 = middle C)")
    return PCS[m[1]] + 12 * (int(m[2]) + 1)


def syllables(line: str) -> int:
    """Heuristic English syllable count. Hyphens and the middle dot split words."""
    total = 0
    for word in re.split(rf"[\s\-—{SYL_BREAK}]+", line):
        w = re.sub(r"[^a-z']", "", word.lower())
        if not re.sub(r"'", "", w):
            continue
        bonus = 1 if re.search(r"[^aeiouy]n't$", w) else 0   # didn't, couldn't
        w = w.replace("'", "")
        count = len(re.findall(r"[aeiouy]+", w))
        if count > 1 and w.endswith("e") and not w.endswith(("ee", "ye")) and not re.search(r"[^aeiouy]le$", w):
            count -= 1
        if count > 1 and w.endswith("ed") and not w.endswith(("ted", "ded")):
            count -= 1
        total += max(count, 1) + bonus
    return total


def load(spec: dict) -> tuple[dict, list[Sec]]:
    for field in ("title", "bpm", "key", "style", "sections", "form"):
        if field not in spec:
            raise SpecError(f"spec is missing '{field}'")
    key = str(spec["key"])
    minor = key.endswith("m")
    if key.removesuffix("m") not in PCS:
        raise SpecError(f"bad key '{key}' (use e.g. D or Bm)")
    cfg = {"title": spec["title"], "bpm": float(spec["bpm"]), "key_pc": PCS[key.removesuffix("m")],
           "minor": minor, "swing": bool(spec.get("swing", False)), "seed": spec.get("seed", 1),
           "bpl": int(spec.get("bars_per_line", 2)), "style": " ".join(spec["style"].split()),
           "negative_style": " ".join(spec.get("negative_style", "").split())}
    secs = []
    for n, entry in enumerate(spec["form"], 1):
        name = entry.get("use")
        if name not in spec["sections"]:
            raise SpecError(f"form entry {n}: unknown section '{name}'")
        sd = spec["sections"][name]
        role = sd.get("role") or next((r for r in ROLES if name.startswith(r)), "verse")
        if role not in ROLES:
            raise SpecError(f"section '{name}': role must be one of {', '.join(ROLES)}")
        tr = int(entry.get("transpose", 0))
        bars = []
        for bar in sd["chords"].split("|"):
            names = bar.split()
            if len(names) not in (1, 2, 4):
                raise SpecError(f"section '{name}': a bar holds 1, 2 or 4 chords, got '{bar.strip()}'")
            bars.append([(parse_chord(c, tr), i * 8 // len(names)) for i, c in enumerate(names)])
        text = [ln.strip() for ln in entry.get("lyrics", "").splitlines() if ln.strip()]
        vocal = entry.get("vocal", "sing" if text else "none")
        sung = [ln for ln in text if not ln.startswith("(")] if vocal == "sing" else []
        label = entry.get("label", name.title())
        if len(sung) * cfg["bpl"] > len(bars):
            raise SpecError(f"{label}: {len(sung)} sung lines need {len(sung) * cfg['bpl']} bars, section has {len(bars)}")
        register = sd.get("register", ROLE_REGISTER.get(role, "mid"))
        if register not in REGISTER:
            raise SpecError(f"section '{name}': register must be low, mid or high")
        secs.append(Sec(label, name, role, bars, sung, text, tr, sd.get("melody", []), register))
    return cfg, secs


# ---------------------------------------------------------------- melody

def scale_pcs(cfg: dict, tr: int, ch: Chord) -> set[int]:
    """Key scale, bent to fit a chord tone that sits outside the key."""
    pcs = {(cfg["key_pc"] + tr + i) % 12 for i in (MINOR if cfg["minor"] else MAJOR)}
    for iv in ch.ivs:
        tone = (ch.root + iv) % 12
        if tone in pcs:
            continue
        if iv in (4, 7, 11):
            pcs.discard((tone - 1) % 12)   # raised degree replaces the natural one
        elif iv in (3, 10):
            pcs.discard((tone + 1) % 12)   # lowered degree replaces the natural one
        pcs.add(tone)
    return pcs


def onsets(k: int, bpl: int, label: str) -> list[int]:
    """Eighth-note slots for k syllables: runs of eighths, last syllable held on beat 3."""
    slots = bpl * 8
    if k > slots:
        raise SpecError(f"{label}: a line has ~{k} syllables, max {slots} per line; split it")
    final, rest = slots - 4, k - 1
    n_last = min(4, rest // bpl)
    early = rest - n_last
    per = [early // (bpl - 1) + (1 if i < early % (bpl - 1) else 0) for i in range(bpl - 1)] if bpl > 1 else []
    if k == 1 or bpl == 1 or any(c > 8 for c in per):
        return list(range(k))
    out: list[int] = []
    for i, c in enumerate(per):
        start = i * 8 + (0 if c == 8 else 1)
        out += range(start, start + c)
    return out + list(range(final - n_last, final)) + [final]


def auto_line(cfg: dict, sec: Sec, li: int, k: int) -> list[tuple[int, int, int]]:
    """Seeded stepwise walk that lands on chord tones on beats 1 and 3. Lines 1/3 and 2/4 share a contour."""
    rng = random.Random(f"{cfg['seed']}|{sec.key}|{li % 2}")
    bpl = cfg["bpl"]
    centre = REGISTER[sec.register] + sec.transpose
    slots = onsets(k, bpl, sec.label)
    out, prev = [], None
    for j, s in enumerate(slots):
        ch = sec.chord_at(li * bpl + s // 8, s % 8)
        pcs = scale_pcs(cfg, sec.transpose, ch)
        allowed = [p for p in range(centre - 7, centre + 8) if p % 12 in pcs]
        tones = [p for p in allowed if (p - ch.root) % 12 in ch.ivs]
        if prev is None:
            pitch = min(tones, key=lambda x: (abs(x - centre), x))
        else:
            idx = min(range(len(allowed)), key=lambda q: abs(allowed[q] - prev))
            step = rng.choice([-2, -1, -1, 0, 1, 1, 2, 1 if j < k / 2 else -1])
            pitch = allowed[max(0, min(len(allowed) - 1, idx + step))]
            if s % 4 == 0 or j == k - 1:
                pitch = min(tones, key=lambda x: (abs(x - pitch), x))
        nxt = slots[j + 1] if j + 1 < k else s + 4
        out.append((s, min(nxt - s, 4, bpl * 8 - s), pitch))
        prev = pitch
    return out


def explicit_line(sec: Sec, li: int, text: str) -> list[tuple[int, int, int]]:
    out = []
    for tok in text.split():
        m = re.match(r"^(\d+):([^/]+)(?:/(\d+))?$", tok)
        if not m:
            raise SpecError(f"{sec.label} melody line {li + 1}: bad token '{tok}' (use slot:NOTE or slot:NOTE/len)")
        out.append((int(m[1]), int(m[3] or 1), parse_note(m[2]) + sec.transpose))
    return out


# ---------------------------------------------------------------- arrangement

def arrange(cfg: dict, secs: list[Sec]):
    off = 320 if cfg["swing"] else 240
    notes = {p: [] for p in PARTS}      # part -> [(start, end, pitch, velocity)]
    markers, warnings = [], []

    def tick(bar: int, slot: int) -> int:
        bar, slot = bar + slot // 8, slot % 8
        return bar * BAR + (slot // 2) * PPQ + (off if slot % 2 else 0)

    def hit(part: str, bar: int, slot: int, pitch: int, vel: int, length: int = 60) -> None:
        notes[part].append((tick(bar, slot), tick(bar, slot) + length, pitch, vel))

    bar0 = 0
    for sec in secs:
        markers.append((bar0 * BAR, sec.label))
        nbars, role = len(sec.bars), sec.role
        big = role in ("chorus", "tag")
        for i in range(nbars):
            b, last = bar0 + i, i == nbars - 1
            stop = last and role in ("pre", "tag")          # stop-time bar
            light = role == "intro" and i < nbars // 2      # strum + claps only
            chord = lambda slot: sec.chord_at(i, slot)      # noqa: E731

            # strum: down on the beat, up on the off-beat
            if stop:
                slots = [0] if role == "pre" else [0, 3]
            elif role == "bridge":
                slots = [0, 3] if i % 2 == 0 else [0]
            else:
                slots = [0, 2, 3, 4, 6, 7]
            for s in slots:
                v = chord(s).voicing(57)
                for n_, p in enumerate(reversed(v) if s % 2 else v):
                    notes["strum"].append((tick(b, s) + n_ * 8, tick(b, s) + (400 if stop else 200), p, 62 if s % 2 else 78))

            # bass: root on 1, fifth on 3, pickup into the next bar
            root = 36 + chord(0).root
            if stop:
                notes["bass"].append((tick(b, 0), tick(b, 2), root, 100))
                if role == "tag":
                    notes["bass"].append((tick(b, 3), tick(b, 5), root, 108))
            elif not light:
                notes["bass"].append((tick(b, 0), tick(b, 3), root, 100))
                third = 36 + chord(4).root
                if chord(4) != chord(0):
                    notes["bass"].append((tick(b, 4), tick(b, 7), third, 96))
                else:
                    notes["bass"].append((tick(b, 4), tick(b, 6), root + 7 if root + 7 <= 50 else root - 5, 90))
                if role != "bridge" or i % 2:
                    nxt = 36 + (sec.bars[i + 1][0][0].root if not last else chord(0).root)
                    notes["bass"].append((tick(b, 7), tick(b, 8) - 20, nxt - 1, 84))

            # brass: answers the hook in big sections, short replies elsewhere
            if big:
                hits = [0, 3] if stop or i % 2 else [4, 5]
            elif role == "bridge":
                hits = [] if i % 2 else [0]
            elif role == "pre":
                hits = [0] if last else ([6, 7] if i == nbars - 2 else [])
            elif role == "intro":
                hits = [0, 3, 6] if last else ([6, 7] if i == nbars - 2 else [])
            else:
                hits = [5, 6] if i % 2 else []
            for s in hits:
                for p in chord(s).voicing(64):
                    hit("brass", b, s, p, 104 if big else 88, 150)

            # drums
            if stop:
                hit("drums", b, 0, KICK, 112)
                hit("drums", b, 0, CRASH, 100)
                if role == "pre":
                    for s, p in ((5, HTOM), (6, MTOM), (7, LTOM)):
                        hit("drums", b, s, p, 100)
                else:
                    hit("drums", b, 3, KICK, 118)
                    hit("drums", b, 3, CRASH, 112)
                continue
            if role == "bridge":   # log-drum style tom groove
                for s, p in ((0, LTOM), (1, LTOM), (3, MTOM), (4, LTOM), (6, HTOM), (7, MTOM)):
                    hit("drums", b, s, p, 96)
                for s in (2, 6):
                    hit("drums", b, s, CLAP, 104)
                hit("drums", b, 0, KICK, 108)
                continue
            for s in range(8):
                hit("drums", b, s, HAT, 52 if s % 2 else 74)
                if big:
                    hit("drums", b, s, SHAKER, 60)
            for s in (2, 6):
                hit("drums", b, s, CLAP, 100)
                if not light:
                    hit("drums", b, s, SNARE, 96)
            if not light:
                hit("drums", b, 0, KICK, 108)
                hit("drums", b, 4, KICK, 108)
                hit("drums", b, 3, LCONGA, 80)
                hit("drums", b, 7, HCONGA, 84)
                if last:
                    for s, p in ((5, HTOM), (6, MTOM), (7, LTOM)):
                        hit("drums", b, s, p, 98)
            if i == 0 and big:
                hit("drums", b, 0, CRASH, 104)

        # lead melody
        for li, line in enumerate(sec.sung):
            k = syllables(line)
            if li < len(sec.melody):
                line_notes = explicit_line(sec, li, sec.melody[li])
                if len(line_notes) != k:
                    warnings.append(f"{sec.label} line {li + 1}: {len(line_notes)} melody notes, ~{k} syllables: {line}")
            else:
                line_notes = auto_line(cfg, sec, li, k)
            lb = bar0 + li * cfg["bpl"]
            for s, length, pitch in line_notes:
                notes["lead"].append((tick(lb, s), tick(lb, s + length) - 25, pitch, 100))
        bar0 += nbars
    return notes, markers, bar0, warnings


def write_midi(path: Path, cfg: dict, notes: dict, markers: list) -> None:
    mf = mido.MidiFile(type=1, ticks_per_beat=PPQ)
    tr = mido.MidiTrack()
    tr.append(mido.MetaMessage("track_name", name=cfg["title"], time=0))
    tr.append(mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(cfg["bpm"]), time=0))
    tr.append(mido.MetaMessage("time_signature", numerator=4, denominator=4, time=0))
    now = 0
    for at, text in markers:
        tr.append(mido.MetaMessage("marker", text=text, time=at - now))
        now = at
    mf.tracks.append(tr)
    for part, (channel, program, _, _) in PARTS.items():
        tr = mido.MidiTrack()
        tr.append(mido.MetaMessage("track_name", name=part, time=0))
        if program is not None:
            tr.append(mido.Message("program_change", channel=channel, program=program, time=0))
        events = []
        for start, end, pitch, vel in notes[part]:
            events.append((start, 1, pitch, vel))
            events.append((max(end, start + 30), 0, pitch, 0))
        now = 0
        for at, on, pitch, vel in sorted(events, key=lambda e: (e[0], e[1])):
            tr.append(mido.Message("note_on" if on else "note_off", channel=channel, note=pitch, velocity=vel, time=at - now))
            now = at
        mf.tracks.append(tr)
    mf.save(path)


# ---------------------------------------------------------------- synth

def additive(pitch: int, n: int, amps: list[float], decay: list[float] | None = None, vibrato: float = 0.0) -> np.ndarray:
    freq = 440.0 * 2 ** ((pitch - 69) / 12)
    t = np.arange(n) / SR
    phase = 2 * np.pi * freq * t
    if vibrato:
        phase -= freq * vibrato / 5.5 * np.cos(2 * np.pi * 5.5 * t)
    out = np.zeros(n)
    for h, amp in enumerate(amps, 1):
        if h * freq < SR / 2:
            out += amp * np.sin(h * phase) * (np.exp(-decay[h - 1] * t) if decay else 1.0)
    return out


def ramp(n: int, attack: float, release: float) -> np.ndarray:
    env = np.ones(n)
    a, r = min(int(attack * SR), n // 2), min(int(release * SR), n // 2)
    if a:
        env[:a] = np.linspace(0, 1, a)
    if r:
        env[-r:] = np.linspace(1, 0, r)
    return env


def voice(part: str, pitch: int, n: int) -> np.ndarray:
    if part == "lead":
        return additive(pitch, n, [1, .5, .35, .2, .12, .08], vibrato=0.004) * ramp(n, .02, .06)
    if part == "strum":
        n = max(n, SR // 2)
        return additive(pitch, n, [1 / h for h in range(1, 9)], [3 + 1.5 * h for h in range(1, 9)]) * ramp(n, .003, .05)
    if part == "bass":
        return additive(pitch, n, [1, .4, .15], [2.0] * 3) * ramp(n, .005, .04)
    return additive(pitch, n, [1 / h for h in range(1, 11)]) * ramp(n, .03, .05)   # brass


def drum(note: int) -> np.ndarray:
    rng = np.random.default_rng(note)
    n = int({KICK: .25, SNARE: .2, CLAP: .2, HAT: .06, SHAKER: .08, CRASH: 1.2}.get(note, .3) * SR)
    t = np.arange(n) / SR
    hiss = np.diff(rng.standard_normal(n + 1))    # high-passed noise
    if note == KICK:
        return np.sin(2 * np.pi * (45 * t + 2.5 * (1 - np.exp(-30 * t)))) * np.exp(-14 * t)
    if note == SNARE:
        return .8 * rng.standard_normal(n) * np.exp(-28 * t) + .5 * np.sin(2 * np.pi * 190 * t) * np.exp(-35 * t)
    if note == CLAP:
        bursts = sum(np.exp(-90 * np.clip(t - d, 0, None)) * (t >= d) for d in (0, .012, .024))
        return .35 * hiss * bursts * np.exp(-12 * t)
    if note == HAT:
        return .35 * hiss * np.exp(-90 * t)
    if note == SHAKER:
        return .2 * hiss * np.exp(-50 * t)
    if note == CRASH:
        return .3 * hiss * np.exp(-4 * t)
    freq = {LTOM: 90, MTOM: 120, HTOM: 150, LCONGA: 200, HCONGA: 300}.get(note, 150)
    return np.sin(2 * np.pi * freq * (t + .02 * (1 - np.exp(-40 * t)))) * np.exp(-(25 if note in (LCONGA, HCONGA) else 10) * t)


def render_mp3(path: Path, cfg: dict, notes: dict, total_bars: int) -> None:
    import lameenc

    spt = 60 / cfg["bpm"] / PPQ   # seconds per tick
    mix = np.zeros((int(total_bars * BAR * spt * SR) + 2 * SR, 2))
    cache: dict = {}
    for part, (_, _, gain, pan) in PARTS.items():
        for start, end, pitch, vel in notes[part]:
            n = int((end - start) * spt * SR)
            key = (part, pitch) if part == "drums" else (part, pitch, n)
            if key not in cache:
                cache[key] = drum(pitch) if part == "drums" else voice(part, pitch, n)
            wave = cache[key] * gain * vel / 127
            at = int(start * spt * SR)
            mix[at:at + len(wave), 0] += wave * (1 - pan)
            mix[at:at + len(wave), 1] += wave * pan
    mix *= 0.89 / np.abs(mix).max()
    enc = lameenc.Encoder()
    enc.set_bit_rate(192)
    enc.set_in_sample_rate(SR)
    enc.set_channels(2)
    enc.set_quality(2)
    path.write_bytes(enc.encode((mix * 32767).astype(np.int16).tobytes()) + enc.flush())


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec", type=Path)
    ap.add_argument("--out", type=Path, help="output directory (default: <spec dir>/<slug>)")
    ap.add_argument("--no-audio", action="store_true", help="skip the mp3 render")
    args = ap.parse_args()
    try:
        cfg, secs = load(tomllib.loads(args.spec.read_text()))
        notes, markers, total_bars, warnings = arrange(cfg, secs)
        lyrics = "\n\n".join("\n".join([f"[{s.label}]"] + [ln.replace(SYL_BREAK, "") for ln in s.text]) for s in secs)
        fields = {"title": cfg["title"], "style": cfg["style"], "negative_style": cfg["negative_style"], "lyrics": lyrics}
        for name, cap in LIMITS.items():
            if len(fields[name]) > cap:
                raise SpecError(f"{name} is {len(fields[name])} chars, Suno allows {cap}")
    except (SpecError, tomllib.TOMLDecodeError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    slug = re.sub(r"[^a-z0-9]+", "-", cfg["title"].lower().replace("'", "")).strip("-")
    out = args.out or args.spec.parent / slug
    out.mkdir(parents=True, exist_ok=True)
    seconds = round(total_bars * 4 * 60 / cfg["bpm"])
    write_midi(out / f"{slug}.mid", cfg, notes, markers)
    if not args.no_audio:
        render_mp3(out / f"{slug}.mp3", cfg, notes, total_bars)
    (out / "suno.json").write_text(json.dumps(fields | {"duration": seconds}, indent=2, ensure_ascii=False) + "\n")
    (out / "suno-prompt.md").write_text(
        f"# {cfg['title']}\n\nUpload `{slug}.mp3` to Suno, choose Cover, then paste the fields below.\n\n"
        f"## Style\n\n{cfg['style']}\n\n## Exclude styles\n\n{cfg['negative_style'] or '(none)'}\n\n## Lyrics\n\n{lyrics}\n")

    print(f"ok: {out}")
    print(f"  {slug}.mid" + ("" if args.no_audio else f", {slug}.mp3") + ", suno.json, suno-prompt.md")
    print(f"  {total_bars} bars, {seconds // 60}:{seconds % 60:02d}, style {len(cfg['style'])}/1000, lyrics {len(lyrics)}/5000 chars")
    for w in warnings:
        print(f"  warn: {w}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
