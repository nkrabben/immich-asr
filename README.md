# Immich ASR

Transcribes the videos in Immich on your own CPU, and gives you a page to
proofread and search the transcripts. English only by default.

- **Where it runs:** on the Immich Docker host, as its own compose project
  attached to Immich's network. It is not part of Immich's compose file.
- **Reads:** videos through the Immich API. None of Immich's folders or its
  database are mounted or connected.
- **Writes:** only tags, only through the API: the ones you pick, and status tags if you
  switch them on.
- **State:** SQLite in the `asr-data` volume (`/data/asr.db`). Back this up: your
  corrections exist nowhere else.
- **Network:** the model is downloaded once from Hugging Face (about 650 MB, plus 30 MB
  for speakers, kept in the `asr-models` volume). Audio and transcripts never leave the host.

## Setup

Create an Immich API key (Account Settings → API Keys) with `asset.read` and
`asset.view`. For tags, add `tag.read`, `tag.create` and `tag.asset`. Then:

```bash
git clone https://github.com/nkrabben/immich-asr.git && cd immich-asr
cp example.env .env    # then edit .env
docker compose up -d --build
docker compose logs | grep "setup code"
```

Open `http://<host>:8081` and choose a password with the setup code.

To update: `git pull && docker compose up -d --build`.

| Variable | Meaning |
|---|---|
| `IMMICH_NETWORK` | Immich's Docker network, usually `immich_default` (`docker network ls`) |
| `ASR_PORT` | port for the web page [`8081`] |
| `IMMICH_URL` | Immich as seen from this container |
| `IMMICH_PUBLIC_URL` | the address you open Immich at, for links |
| `IMMICH_API_KEY` | the key from above |
| `ASR_CPUS` | transcription threads, at most one per CPU [all CPUs]; runs at low priority, so Immich goes first |
| `ASR_MEMORY` | memory limit [`3g`] |
| `ASR_MODEL` | `parakeet-v2` (English) or `parakeet-v3` (25 European languages) [`parakeet-v2`] |
| `SCAN_MINUTES` | how often to look for new videos [`60`] |
| `APP_PASSWORD` | sets the login here instead of in the browser; also the way back in if you forget it |
| `AUTH_DISABLED` | `true` for no login at all, on a trusted network only |

The Immich addresses and key can also be changed in Settings, which wins over
`.env`. A key entered there is stored unencrypted in `/data/asr.db`.

## Proofreading

- Tap a line to play it. The pencil (or `e`) edits it, `Enter` saves and `Esc` cancels.
- While editing a line, move its start or end by a tenth of a second (hold to keep going),
  or to where the video is now. Times are kept to a hundredth of a second.
- The bin deletes a line, and Undo brings it back. A video with every line deleted
  counts as no speech.
- Tap a speaker's name to change it, for one line, from there on, or for all their
  lines. Outlined names are people Immich recognised in the video.
- Dotted words are ones the model was unsure of. It can also be wrong and sure.
- Everything saves by itself. **Done** marks the video proofread and opens the next.
- The model's own text is never changed. Corrections are stored separately, with
  dates, and "Go back to the original text" is in the ⋯ menu.
- Transcripts of videos later deleted from Immich are kept, under "Removed".

Export one video from its ⋯ menu, or everything from Settings: `.vtt`, `.txt`,
and `.json` with the original text, the corrections, word timings, exact model
version, and Immich's checksum of the original.

## Clearer sound

Three buttons under the player change what you hear while proofreading:

- **Original**
- **Even volume** cuts low rumble and brings up quiet voices.
- **Less noise** also takes out noise such as fans, traffic and wind. It can make
  voices sound thinner, and does little about music or other people talking.

The first time, the app makes a copy of the video with the new sound, and the current
sound plays on until it's ready. Even volume takes seconds. Less noise took about 5
seconds per minute of video in tests, and longer while videos are being transcribed.
Copies are kept in the `asr-data` volume, up to about 2 GB; the ones used longest ago
go first. Nothing changes in Immich, and the transcript stays as it is.

## Speakers

After transcribing, the app compares the voice of each line and groups the ones that
sound alike as "Speaker 1", "Speaker 2" and so on, for you to name. If it finds too
many or too few, use "Find speakers again" in the ⋯ menu and say how many there are.

It works best with clear speech and lines of more than a second. Expect mistakes with
wind, music, people talking over each other, and voices that are much alike. Speakers
aren't recognised from one video to the next, and voice prints are never stored.
Search can be limited to one person, and exports include the names.

## Tags

- **Your own tags:** the Tags button under a transcript lists your Immich tags. Tap
  one to add it, or type a new one. New tags are lower case; a tag that already
  exists is used as it is. To see only part of your tags, set a parent tag in
  Settings: you then see and edit only the tags under it, including ones added in
  Immich, and new ones are created in it.
- **Status tags** follow each video: `transcript/to review`, `transcript/done` and
  `transcript/no speech`. They are off at first. In Settings, "Dry run" lists what
  would be tagged, and "On" does it. You can rename them, or leave one empty to
  not use it.

Without a parent tag, only tags this app added can be removed. Settings has a log of every change and
a button to take off everything the app added.

## Benchmark

```bash
docker compose run --rm -T asr bench > bench.md
```

Optional: try the model on a few videos first. Stop the app while it runs
(`docker compose stop`) if memory is tight. Progress shows in the terminal. `bench.md` gets the speed, peak memory, an
estimate for the whole library, and the transcripts with links to each video.
A copy, plus JSON with word timings and confidence, is kept in
`/data/bench/` in the `asr-data` volume. `bench.md` holds what people said in
your videos, so don't commit it.

| Option | Meaning |
|---|---|
| `--limit 10` | how many videos |
| `--min-seconds 10` | skip shorter ones |
| `--seed 1` | change it to test different videos |
| `--model parakeet-v2` | `parakeet-v2` (English) or `parakeet-v3` (multilingual) |

## How it works

Every hour the app lists Immich's videos and starts a separate worker process if
any are new. The sound is read straight from Immich's playable version, so
no copy of the video is saved and long videos need no disk space. Silero VAD finds the speech, NVIDIA Parakeet (int8, through
[onnx-asr](https://github.com/istupakov/onnx-asr)) transcribes it, and words are
grouped into caption-sized lines. A 3D-Speaker model (CAM++) then compares voices. When the queue is empty the worker exits, which
gives its memory back. Model versions are pinned to exact commits.

## Limitations

- Hidden, trashed and locked videos are skipped.
- A video that changes in Immich after it was transcribed isn't transcribed again.
- Immich routes and fields were checked against its API spec for 3.4.1 and 4.0.
- The models have their own licenses: Parakeet is CC BY 4.0, Silero VAD
  is MIT, 3D-Speaker is Apache 2.0, and GTCRN
  (noise removal) is MIT.

## Development

```bash
(cd web && npm ci && npm run check && npm run build)
uv run pytest    # browser tests need a system Chromium and web/build
```
