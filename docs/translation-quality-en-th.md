# English → Thai translation: preliminary CPU measurements

These are partial results for [#1200](https://github.com/fossasia/voxbento/issues/1200), not a default-model recommendation. Two M2M100 models completed one run each; the rest of the comparison is outstanding. Do not extrapolate these numbers to other languages, hardware, concurrent rooms, or GPU servers.

## Results

The first 200 English → Thai sentence pairs of the [FLORES-200 devtest split](https://github.com/facebookresearch/flores/tree/main/flores200) were translated one at a time. Quality is corpus chrF (character n-grams, order 6, beta 2, whitespace ignored) as implemented in the repository harness, **not chrF++ or BLEU**. Latency is elapsed time per call, with the first call used as a warm-up and excluded; percentiles use nearest rank. Lower latency and higher chrF are better.

| Model (CPU int8) | chrF | Failed / 200 | p50 (s) | p95 (s) |
|---|---:|---:|---:|---:|
| M2M100 418M | 37.3 | 0 | 1.10 | 2.22 |
| M2M100 1.2B | 42.4 | 0 | 2.96 | 6.43 |

On this sample, the 1.2B model scored higher but was slower. These are automatic reference-match scores, not human assessments; one run on a non-idle machine is insufficient to select a production default. Each run also flagged one output with the harness's extra-text length/newline heuristic, which does not establish that the output actually contained extra text.

## Method and provenance

- Run on 2026-12-01 local time on an Apple M3 with 16 GB RAM. Both runs used the local provider in separate processes, CTranslate2 CPU int8, one inter-thread, two intra-threads, beam size 1 and maximum decoding length 256. They ran sequentially, with system load averages changing during the runs; these latency figures are not controlled capacity measurements.
- Repository revision [`595bf6df099f7c9b25eb02ab13809c741bf367b9`](https://github.com/fossasia/voxbento/tree/595bf6df099f7c9b25eb02ab13809c741bf367b9). The harness had a local change that separately timed and displayed the warm-up call; it did not alter translation, scoring, or measured sentence latency. That extra load-time column is not used here.
- The environment inspected after the runs used Python 3.13.9, CTranslate2 4.9.1, Transformers 5.24.1, tokenizers 0.23.1, huggingface-hub 1.33.0 and sentencepiece 0.2.3; package versions match the revision's lockfile.
- Quantized models: [`jncraton/m2m100_418M-ct2-int8` at `7c1b2620a4e58dacecbd8bf89cfd6da7eb9eb7b0`](https://huggingface.co/jncraton/m2m100_418M-ct2-int8/tree/7c1b2620a4e58dacecbd8bf89cfd6da7eb9eb7b0) and [`jncraton/m2m100_1.2B-ct2-int8` at `e50078df6be13a88592b70ea42f4d74c2082e448`](https://huggingface.co/jncraton/m2m100_1.2B-ct2-int8/tree/e50078df6be13a88592b70ea42f4d74c2082e448); both model cards declare MIT.
- FLORES-200 is CC BY-SA 4.0. The archive SHA-256 matched the harness's pinned `b8b0b76783024b85797e5cc75064eb83fc5288b41e9654dabc7be6ae944011f6`; all 200 source/reference pairs in each saved output were checked against the extracted devtest files. The saved outputs were rescored with the harness and matched the table; sentence text and translations are not reproduced here.

To repeat the two runs at that revision, with the locked development dependencies installed, run each command in a separate process. The harness downloads the pinned dataset and model revisions if missing; this requires network access and sufficient disk and memory. Latency will differ by machine and load.

```sh
uv run --locked python tests/translation_quality_harness.py --target th --sentences 200 --candidate local:m2m100_418M
uv run --locked python tests/translation_quality_harness.py --target th --sentences 200 --candidate local:m2m100_1.2B
```

## Still needed

The NLLB run completed but emitted a tokenizer warning saying its regex could cause incorrect tokenization, so its score is not included in the comparison. The MADLAD run did not produce a completed report and also emitted that warning. Resolve the warnings and rerun before comparing those models. OPUS-MT has no permissively licensed English → Thai model per the issue; other requested languages and self-hosted candidates remain untested here. There are no GPU measurements and no CPU or GPU default is established.
