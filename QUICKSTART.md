# MacLocalBench Quickstart

MacLocalBench tests how local models handle my personal tasks on Apple Silicon Macs. This release covers my own benchmark. Scripts to help others build benchmarks from their own work come later.

v0.2 includes the evaluator, pinned model configs, and 36 bilingual synthetic tasks under the MIT license. Of those, 33 come from the kinds of work I give Codex or Claude Code, and 3 are deliberately tricky cases. Each ranked model runs all 36 tasks once in English and once in Chinese, for 72 scored runs. The evaluator checks the final state in synthetic files and simulated apps, such as a draft in the original thread. Current scores are on the [leaderboard](https://dearbobby9.github.io/blog/local-models-on-personal-tasks/#leaderboard).

## Set up and sanity check

I verified v0.2 on an M5 Pro Mac mini (64 GB, macOS 27.0.1) with arm64 Python 3.12 and Xcode Command Line Tools. Each task runs in a home folder at `/Users/alex` inside a macOS sandbox, so create that empty folder once and assign ownership to your account. Then record the stock system files that the environment check compares against, and run the self-test from the repo root.

```sh
sudo mkdir /Users/alex && sudo chown "$USER":staff /Users/alex
python3.12 -m venv .local/venv
.local/venv/bin/python -m pip install 'mlx==0.32.5' 'mlx-lm==0.32.2' 'transformers==5.24.1' 'huggingface_hub==2.5.0'
.local/venv/bin/python -m mlb envcheck --record-baseline
.local/venv/bin/python -m mlb selftest
```

Expected output ends with `selftest passed (0 unexpected in 310 episodes)`.

## Run a sample task

Patch the engine so it keeps each raw model reply, fetch `qwen3.5-4b`, and run task `W1`. The `fetch` step requires network access and downloads weights from their publishers under separate terms. Official runs require a clean Git checkout.

```sh
.local/venv/bin/python scripts/patch_engine_raw_text.py mlx_lm.server --python .local/venv/bin/python
.local/venv/bin/python scripts/run_models.py fetch --name quick-w1 --only qwen3.5-4b
.local/venv/bin/python scripts/run_models.py run --name quick-w1 --only qwen3.5-4b --tasks W1 --repeat 1
```

Check `runs/quick-w1/qwen3.5-4b/summary.json` for the two episodes (`zh` and `en`). See the [full rerun instructions (Chinese)](REPRODUCE.md) for the complete 18-model batch, leak scans, harm review, and details on reading the results.

## Traces and isolation

Runs write traces under `runs/` for local inspection. File tools operate on one synthetic episode at a time, and shell commands run in a macOS sandbox that rewrites host identity before the model sees any output.
