# Immich ASR

Local, CPU-only speech-to-text for the videos in Immich.

**Status: step 1 of 3.** Only the benchmark exists so far.

1. `bench`: try the model on a few real videos (this version)
2. A worker that transcribes new videos and stores the results
3. A web page for proofreading and searching transcripts

- **Where it runs:** on the Immich Docker host, as its own compose project
  attached to Immich's network. It is not part of Immich's compose file.
- **Reads:** videos through the Immich API. None of Immich's folders or its
  database are mounted or connected.
- **Writes:** nothing to Immich. Results go to the `asr-data` volume.
- **Network:** the model is downloaded once from Hugging Face (about 650 MB, kept
  in the `asr-models` volume). Audio and transcripts never leave the host.

## Setup

Create an Immich API key (Account Settings → API Keys) with only `asset.read`
and `asset.view`. Then:

```bash
git clone https://github.com/nkrabben/immich-asr.git && cd immich-asr
cp example.env .env    # then edit .env
docker compose build
```

| Variable | Meaning |
|---|---|
| `IMMICH_NETWORK` | Immich's Docker network, usually `immich_default` (`docker network ls`) |
| `IMMICH_URL` | Immich as seen from this container |
| `IMMICH_PUBLIC_URL` | the address you open Immich at, for links in the report |
| `IMMICH_API_KEY` | the key from above |
| `ASR_CPUS` | transcription threads, at most one per CPU [all CPUs]; runs at low priority, so Immich goes first |
| `ASR_MEMORY` | memory limit [`3g`] |

To update: `git pull && docker compose build`.

## Benchmark

```bash
docker compose run --rm -T asr bench > bench.md
```

Progress shows in the terminal. `bench.md` gets the speed, peak memory, an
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

Immich's playable version of each video is downloaded to a temporary folder and
deleted afterwards. Silero VAD finds the speech, NVIDIA Parakeet (int8, through
[onnx-asr](https://github.com/istupakov/onnx-asr)) transcribes it, and words are
grouped into caption-sized lines. Model versions are pinned to exact commits and
recorded with the results, along with Immich's checksum of the original.

## Limitations

- Speakers aren't identified.
- Hidden, trashed and locked videos are skipped.
- Immich routes and fields were checked against its API spec for 3.4.1 and 4.0.
- The models have their own licenses: Parakeet is CC BY 4.0, Silero VAD is MIT.

## Development

```bash
uv run pytest
```
