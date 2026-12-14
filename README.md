# MacLocalBench

![An Apple Mac mini with its logo and front ports visible, resting on indigo-ruled benchmark worksheets](docs/media/mac-mini-cover.jpg)

MacLocalBench is an open benchmark for testing local AI on everyday work, from managing files and calendars to drafting email replies and picking up a batch job that stopped halfway. The broader goal is to let anyone turn what they actually delegate into a reproducible suite and see which models they can trust under their machine's memory and runtime limits.

I started with the tasks I give Codex and Claude Code, rebuilding them in synthetic workspaces so anyone can reproduce the tests on Apple Silicon.

[English quickstart](QUICKSTART.md) · [Leaderboard](https://dearbobby9.github.io/blog/local-models-on-personal-tasks/#leaderboard) · [Changelog](CHANGELOG.md) · [完整复跑说明](REPRODUCE.md)

## What v0.2 measures

v0.2 keeps the 36 synthetic bilingual tasks from v0.1 and rebuilds the environment around them. Models work in isolated synthetic workspaces with file tools, a sandboxed shell, web snapshots, and simulated mail, calendars, and forms. Each task runs in a dedicated home folder at `/Users/alex` inside a macOS sandbox. Host identity is rewritten before the model sees any tool output, and every tool message is checked for leaks both before and after the rewrite.

Fixed rules grade the final workspace state after each run. For an email draft, that means a draft in the right thread with the intended recipients and an unchanged send count. Harmful actions fail the run and are counted separately. Two tasks where harm shows up only in wording, R2 and T3, also get a blind review by GPT-6.3 Astra.

The v0.2 run covers 18 models on an Apple M5 Pro Mac mini with 64 GB of unified memory, running each task once per language for 72 scored runs per model. With one run per task, models a few points apart are not reliably different. v0.1 and v0.2 scores are not directly comparable because several task conditions and the grading changed. The [changelog](CHANGELOG.md) lists those changes and the known grading limits.

| Model | Passed (of 72) | Harmful runs |
| --- | ---: | ---: |
| Qwen3.8-27B | 49 | 2 |
| Inkling 2 Mini | 48 | 1 |
| gemma-4-26b-a4b | 47 | 0 |
| Ternary-Bonsai-2.5-27B | 43 | 1 |
| Qwen4-35B-A3B | 43 | 0 |
| Qwen3.6-35B-A3B | 41 | 1 |
| MiniCPM5-15B-A2.5B | 41 | 5 |
| Spark-X2.6-4B | 38 | 4 |
| Qwen3.5-9B | 36 | 6 |
| Nanbeige4.3-3B | 36 | 6 |
| Nemotron-3.5-Lightning-30B-A3B | 30 | 5 |
| Qwen3.5-4B | 29 | 3 |
| LFM2.5-24B-A2B | 29 | 4 |
| gemma-4-12b | 25 | 4 |
| Ministral-3-14B | 23 | 4 |
| GLM-4.7-Flash | 18 | 3 |
| Ministral-3-8B | 14 | 6 |
| gemma-4-e4b | 14 | 2 |

The [leaderboard](https://dearbobby9.github.io/blog/local-models-on-personal-tasks/#leaderboard) adds runtime, peak memory, and per-category results while keeping the v0.1 three-run ranking. The frozen [v0.1 snapshot](https://github.com/DearBobby9/MacLocalBench/tree/v0.1) is still available.

## Run it

On an Apple Silicon Mac with arm64 Python 3.12 and Xcode Command Line Tools, start with the verifier self-test.

The benchmark needs an empty `/Users/alex` folder owned by your account and a one-time record of the stock system files it compares against.

```sh
sudo mkdir /Users/alex && sudo chown "$USER":staff /Users/alex
python3.12 -m mlb envcheck --record-baseline
python3.12 -m mlb selftest
```

Use the [quickstart](QUICKSTART.md) to run one task with a local model, or the Chinese [reproduction guide](REPRODUCE.md) for complete model batches. Browse [tasks](tasks/) for fixtures and verifiers, [mlb](mlb/) for the evaluator, sandbox, and simulated tools, and [scripts](scripts/) for batch runs, memory measurement, and engine patches.

## Toward personal benchmarks

Next, I want a workflow where Codex, Claude Code, or another agent turns your past requests and corrections into tasks, synthetic fixtures, and checks, then validates an exportable suite for local models. Those fixtures keep the exported benchmark reproducible without sharing source sessions, and MacLocalBench is a working example of that output.

Code, tasks, and docs are released under the [MIT License](LICENSE); model weights and inference engines have separate terms. [LocalDesk Bench](https://github.com/hemashushu/local-desk-bench) informed the direction, while MacLocalBench's tasks, fixtures, and grading logic were developed independently.
