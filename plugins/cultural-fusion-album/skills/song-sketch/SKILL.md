---
name: song-sketch
description: >-
  Use when the user wants one original song made in Suno and steered by a guide track
  ("a song that sounds like <style> but about <topic>," "a parody-style song for my team,"
  "I need an mp3 or MIDI to upload to Suno," "make Suno follow my melody"). The agent writes
  one small TOML spec (lyrics, chords, style). A Python script does the rest: arrangement,
  melody, MIDI, mp3 guide track, and paste-ready Suno fields. Then the mp3 is uploaded to
  Suno and covered in the target style.
---

# Song Sketch

Turns "a song like <style> about <topic>" into an **original** song: a TOML spec in, and a
MIDI file, an mp3 guide track and Suno prompt fields out. Suno accepts audio uploads as mp3
or mp4, so the mp3 is the file to upload. The MIDI is a by-product for a DAW.

**Token rule: the spec is the only thing the agent writes.** Python does everything else.
Do not compose note lists by hand unless the user asks for a specific tune. Do not read the
generated files back, except `suno.json` once if you call the Suno MCP. Read only the
script's summary on stdout.

## Hard rules

- **Style-alike, never a copy.** Borrow genre, tempo, groove, instruments and attitude. Never
  reproduce an existing song's melody or lyrics, and never ask the script to. Suno runs a
  copyright check on uploads, and a match fails.
- **No names in `style`.** Describe the sound. Do not name an artist, a song, a film or a
  show. Suno rejects named styles.
- **Confirm before spending credits.** Each Suno generation uses the user's credits.

## 1. Write the spec

Copy `examples/paved-road.toml` and change it. Fields:

| Field | Meaning |
| --- | --- |
| `title`, `bpm`, `key` | `key` is a major key (`"D"`) or a minor key (`"Bm"`). |
| `swing` | `true` for a shuffle feel. Default `false`. |
| `style` | Suno style tags, up to 1000 characters. |
| `negative_style` | Optional. Styles to steer away from. |
| `seed` | Optional. Change it to get a different auto-melody. |
| `bars_per_line` | Bars each lyric line fills. Default 2. |
| `[sections.NAME]` | A reusable section. `chords` uses `\|` between bars, with 1, 2 or 4 chords per bar. |
| `role` | `intro`, `verse`, `pre`, `chorus`, `bridge` or `tag`. Taken from the section name if it starts with one. The role picks the groove: `bridge` is drums and bass, `pre` and `tag` end on a stop, `chorus` and `tag` are the loud ones. |
| `register` | `low`, `mid` or `high`. Where the auto-melody sits. Defaults by role. |
| `melody` | Optional. One string per lyric line, tokens `slot:NOTE/len`, slots are eighth notes from 0. Only for a tune the user specified. |
| `[[form]]` | The song order. `use` names a section. Optional `label`, `lyrics`, `transpose` (semitones, for a key change), `vocal` (`"rap"` means no melody notes). |

Lyric rules: one line per `bars_per_line` bars. A line may hold at most 8 syllables per bar.
A line that starts with `(` is spoken and gets no notes. If the script miscounts a word's
syllables, mark the break with a middle dot (`pipe·line`). The dot is removed from the output.

Chord types: major (`D`), `m`, `7`, `m7`, `maj7`, `sus4`, `dim`.

## 2. Run the script

```bash
uv run "${CLAUDE_PLUGIN_ROOT}/skills/song-sketch/scripts/song_sketch.py" SPEC.toml --out OUTDIR
```

It writes four files to `OUTDIR` and prints a short summary:

- `<slug>.mp3`: the guide track to upload.
- `<slug>.mid`: the same arrangement as MIDI (lead, strum, bass, brass, drums).
- `suno-prompt.md`: style, exclude styles and lyrics, ready to paste.
- `suno.json`: the same fields for the Suno MCP.

An `error:` line means the spec is wrong. Fix the spec and run again. A `warn:` line means a
hand-written melody line and its lyric line differ in length. `--no-audio` skips the mp3 for
a fast check.

## 3. Make the song in Suno

**By hand:** the user uploads the mp3 at suno.com (Upload Audio), picks Cover, and pastes the
fields from `suno-prompt.md`.

**With the Suno MCP** (bundled with this plugin; sign in with `/mcp`):

1. `audio-upload-create` with the title. Send the file: `curl -T OUTDIR/<slug>.mp3 "<upload_url>"`.
2. `audio-upload-complete` with the session id. Poll `audio-retrieve` until `complete`.
3. Ask the user to confirm. Then `audio-covers-create` with the clip id and the `title`,
   `style` and `lyrics` from `suno.json`. Send `negative_style` only if the plan allows
   advanced controls (a 403 means it does not; retry without it).
4. Report the song links. Offer one retry with a new `seed` or an edited `style`.

The guide track is a plain synth render. It carries melody, chords, tempo and form. The
sound and the voice come from `style`.
