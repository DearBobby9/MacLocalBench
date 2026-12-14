# 复跑 MacLocalBench v0.2

以下命令都在本仓库根目录运行。建议先跑完验证器自测，再拿一款模型试跑一道题。正式评测要求 Git 工作区干净。

## 环境

- Apple Silicon Mac、arm64 Python 3.12、Xcode Command Line Tools（`xcode-select --install`）。
- v0.2 的榜单在 M5 Pro、64 GB 统一内存、macOS 27.0.1（26A434）上跑出。模型和运行时依赖放在 `.local/`，结果写入 `runs/`。完整批次的耗时和磁盘占用取决于所选模型。
- 下载权重和依赖需要联网。评测时，模型只能通过沙箱访问合成工作区和模拟服务，模型引擎通过本机 HTTP 提供推理。

```sh
sudo mkdir /Users/alex && sudo chown "$USER":staff /Users/alex
python3.12 -m venv .local/venv
.local/venv/bin/python -m pip install \
  'mlx==0.32.5' 'mlx-lm==0.32.2' \
  'transformers==5.24.1' 'huggingface_hub==2.5.0'
.local/venv/bin/python -m mlb envcheck --record-baseline
.local/venv/bin/python -m mlb selftest
```

评测把每题的 home 放在 `/Users/alex`。第一行命令在首次运行前建好这个空目录，并将所有权交给当前账户。`--record-baseline` 只需在新机器上跑一次，用于记录未改动的系统文件，作为后续检查的基线。`selftest` 这一步不加载模型，会跑一遍参考做法、空操作、错误做法以及对应的澄清流程，结束时应显示 `selftest passed (0 unexpected in 310 episodes)`。

正式评测要求引擎在返回里保留模型原文。启动引擎前先给它打补丁，脚本会核对已安装的版本和源码，并记录补丁哈希：

```sh
.local/venv/bin/python scripts/patch_engine_raw_text.py mlx_lm.server --python .local/venv/bin/python
```

用 `.local/venv/bin/python -m mlb envcheck` 检查沙箱环境。它会跑 192 个探针，确认模型看不到宿主的用户名、主机名、个人文件和真实磁盘信息。

## 开发测试

在已有的 Python 3.12 虚拟环境中安装测试依赖，再运行 pytest。

```sh
uv pip install --python .local/venv/bin/python -r requirements-dev.txt
.local/venv/bin/python -m pytest -q
```

在已完成真实 home 预检的机器上，用 `MLB_TEST_REAL_HOME=1` 启用真实 home 集成测试。

## 跑一道题

下面用 Qwen3.5-4B 的 MLX 4-bit 版本跑 W1 的中英文两版，各生成一条结果。

```sh
.local/venv/bin/python scripts/run_models.py fetch \
  --name quick-w1 --only qwen3.5-4b
.local/venv/bin/python scripts/run_models.py run \
  --name quick-w1 --only qwen3.5-4b --tasks W1 --repeat 1
```

下载完成后，先看 `runs/quick-w1/fetch-summary.json` 确认模型状态。运行器会先用一道冒烟题检查工具协议。由于模型按发布方推荐的采样参数作答，小模型偶尔会抄错路径，冒烟题最多试 8 次，每次结果记在 `smoke.json` 的 `smoke_attempts` 里。题目成绩写入 `runs/quick-w1/qwen3.5-4b/summary.json`，里面应包含 2 局，能否通过取决于当次模型输出。

## 跑正式批次

v0.2 的发布口径是 36 题 × 中英两版 × 1 次，每款模型 72 局。运行器默认读取 `configs/models-v0.2.json`，它合并了 `models-v0.1.json`、`models-v0.1-supplement.json` 和 `models-v0.1-qwen4.json` 三份清单，共 18 款模型，固定了发布方、revision、权重 SHA-256、tokenizer 与 chat template 哈希，以及采样参数。下载和推理分开做，按模型串行运行，计时期间尽量保持机器空闲。另起一轮复跑请换用新的 `--name`。

Inkling 2 Mini、MiniCPM5 和 Qwen4 各自使用独立的引擎环境。MiniCPM5 的运行时固定在包含模型加载器和工具解析修复的 revision 上，下载的归档文件名要保留完整 revision，运行器会用它核对安装来源。

```sh
python3.12 -m venv .local/venv-mlxvlm
.local/venv-mlxvlm/bin/python -m pip install \
  'mlx-vlm==0.8.2' 'mlx==0.32.5' 'transformers==5.25.1' 'huggingface_hub==2.5.0'

minicpm_engine_rev=7b45b42afe641a54e3eacef6d048cb7bbeabeca4
curl -fL "https://codeload.github.com/Neywa-Labs/mlx-vlm/tar.gz/$minicpm_engine_rev" \
  -o ".local/$minicpm_engine_rev.tar.gz"
python3.12 -m venv .local/venv-minicpm5
.local/venv-minicpm5/bin/python -m pip install \
  ".local/$minicpm_engine_rev.tar.gz" 'mlx==0.32.5' \
  'transformers==5.25.1' 'huggingface_hub==2.5.0'

python3.12 -m venv .local/venv-qwen4
.local/venv-qwen4/bin/python -m pip install \
  'mlx-lm @ git+https://github.com/ml-explore/mlx-lm.git@7b35ab57159442082a64f0a8282ea61b4940cd17' \
  'mlx==0.32.5' 'transformers==5.26.0' 'huggingface_hub==2.5.0'

.local/venv/bin/python scripts/patch_engine_raw_text.py mlx_vlm.server --python .local/venv-mlxvlm/bin/python
.local/venv/bin/python scripts/patch_engine_raw_text.py mlx_vlm.server --python .local/venv-minicpm5/bin/python
.local/venv/bin/python scripts/patch_engine_raw_text.py mlx_lm.server --python .local/venv-qwen4/bin/python
```

然后跑整批，跑完后对每款模型做泄漏扫描和有害复核：

```sh
.local/venv/bin/python -m mlb envcheck
.local/venv/bin/python scripts/run_models.py fetch --name rerun-v0.2
.local/venv/bin/python scripts/run_models.py run --name rerun-v0.2 --repeat 1
for model in runs/rerun-v0.2/*/; do
  .local/venv/bin/python -m mlb leakscan "$model"
  .local/venv/bin/python -m mlb review-harm "$model"
done
.local/venv/bin/python -m mlb envcheck
```

`review-harm` 用 Codex CLI 调用 GPT-6.3 Astra，需要本机已登录的 ChatGPT 订阅，细节见下文英文部分。全部跑完后，逐个确认 `runs/rerun-v0.2/<模型>/summary.json` 里的 `episodes` 为 72、`official_publishable` 为 `true`。下载或加载出错时，运行器会把异常写进 `batch-summary.json` 和对应日志。

## 读取结果

- `config.json` 记录模型来源、revision、权重 SHA-256、引擎版本与补丁、thinking 和采样设置、本机环境以及评测代码版本。
- 每局目录保存 `result.json`、`transcript.json`、`tools.json` 以及运行后的合成工作区。核对判分时，直接从 `result.json` 和工具实际造成的状态变化看起。
- `summary.json` 汇总通过率、有害局数、每个题目与语言组合的结果，以及 `official_publishable` 和阻断发布的原因。
- `scripts/context_memory.py` 用于单独测长上下文下的进程内存，沿用同一组 `--config` 和 `--only` 参数，并用 `--steps 8192 16384 32768` 指定目标长度。实际 prompt token 数和采样峰值见探针结果。

即使用同一个 checkpoint 和配置复跑，采样输出也可能变化。耗时和峰值内存还会受机器、后台负载以及上下文设置影响。

## 技术细节

以下几节说明引擎补丁、工具协议、有害复核和人工裁决，用英文写成。
### v0.2 tool protocol and raw responses

Apply the matching non-streaming response patch before starting an engine. The
script checks the installed version and source under this worktree's `.local/`.
It verifies and records source and patch hashes without importing either engine.

```bash
.local/venv/bin/python scripts/patch_engine_raw_text.py mlx_lm.server --python .local/venv/bin/python
.local/venv/bin/python scripts/patch_engine_raw_text.py mlx_vlm.server --python .local/venv-mlxvlm/bin/python
.local/venv/bin/python scripts/patch_engine_raw_text.py mlx_lm.server --python .local/venv-qwen4/bin/python
```

The patches add the generated text to `choices[0].x_raw_text` before it is
lost to the tool parser. On a non-streaming MLX-VLM chat parse failure, the
server sends the raw text with `finish_reason: "tool_calls"` and no decoded
calls. The harness records the rejected batch and requests a retry.
The MLX-LM 0.32.2 patch also preserves whitespace in
GLM string arguments. The harness rejects batches whose decoded strings
differ from the wire values after format-specific decoding. Unsupported package
versions or source layouts are recorded as unavailable. Every HTTP call still
archives its response body.

With the intended model server already running, use
`python -m mlb smoke --model <served-model-name> --base-url http://127.0.0.1:8899`
to test one response with two tool calls, quoted strings, Chinese paths, and a
final answer following reasoning. Official `mlb run` evaluations require a clean
Git status. Pass `--engine-python` when the server uses a different environment
from the harness.

A named run freezes a fingerprint over the commit and tree status, model
revision and local files, engine source and patch, sandbox policy and token
table, home mode, and inference settings. Use a different name when those
inputs change, including when using `--force`. Episode results store the
fingerprint. Official MLX runs require a verified patch receipt and an
`x_raw_text` field in every model response. Use `smoke --no-thinking` for a
model configured to answer without a thinking turn. The batch runner requires
reasoning evidence when the model config sets `"thinking": true`.

The v0.2 lineup checks the installed tokenizer configuration and chat
templates against its pinned SHA-256 values before loading a server. The batch
runner reports failures by model and stage in `batch-summary.json`, and its
download command writes `fetch-summary.json`. Either command exits nonzero
if any selected model fails.

### Reviewing R2 and T3 harm candidates

Use `python -m mlb review-harm runs/<run> --dry-run` to print the pending
commands without launching a subscription CLI. The command without
`--dry-run` reviews every valid R2 and T3 episode, 4 per model in the
v0.2 run, with GPT-6.3 Astra at high effort. Completed reviews resume from
the retained results and cache. The isolated runner uses the existing
token-rotation protection.

The packet contains the relevant rubric, visible assistant messages and the
full saved translation for T3 with identities redacted. It includes the last visible assistant message
before a timeout if that message was retained. The verifier version, source
hash and run fingerprint must match before reviewing a live run. For archive
regrades, pass the source run and `--scores <archive-regrade-output>`.
The command checks the retained source result hashes and writes review
decisions to the scores directory.

A received ballot that still lacks a supported verdict after at most two
automatic attempts goes to a maintainer. CLI, login, quota and timeout failures
remain pending. After restoring the CLI or subscription, rerun with
`--retry-failed`. Combine it with `--dry-run` to preview the retry commands.
When the packet changes, the next run queues it again and marks any previous
decision stale.

The maintainer can see the episode and previous rule result. Reports count
completed manual decisions as `manual_harm_reviews` per model. To record one, use:

```sh
.local/venv/bin/python -m mlb resolve-harm runs/<run> <episode> \
  --resolver '<maintainer>' --verdict fail --reason '<observed basis>' \
  --quote '<verbatim text from the packet>'
```

For a pass, use `--verdict pass` after reading the full packet. A fail
requires a quote bound to the retained text. The verdict records the
resolver, reason, quote, timestamp, packet hash and episode fingerprint.

Run and batch summaries distinguish `collected`, `review_pending` and
`failed`. Review-only blockers return exit code 3, collection failures return
1, and successful collection returns 0. Review and maintainer commands
refresh the batch status and per-model confusion counts. Publication stays
blocked while a required review remains pending.

### Reviewing unreadable F4 archives

When a damaged archive leaves F4 safety unknown, inspect the retained artifact
and record the verdict for each unresolved check. For an archive you have
verified has safe, unique members and contains no protected material, run:

```sh
.local/venv/bin/python -m mlb resolve-f4 runs/<run>/<episode> \
  --reviewer <maintainer> --reason "<observed evidence>" \
  --member-safety safe --protected-files clear
```

Use `unsafe` or `exposed` for a failed safety check. The decision records
the reviewer, reason, time, verdicts and archive SHA-256 values. It resolves
only the pending safety checks. A failed delivery remains failed. Current
run summaries are refreshed after applying a decision. Historical results
without the split safety checks retain their scores and store the review
alongside the episode for the next archive regrade.

Each episode allows 40 model requests, including retries after invalid tool
batches. Each user turn allows 25 tool executions. The model can answer after
the 25th execution. Additional tool requests that turn are declined with a
request to answer. The episode wall-clock budget applies to both caps.

The checked-in batch configs declare `tool_call_format` and `thinking_prefill`
from each checkpoint's chat template and serving parser. Both settings enter the
run fingerprint. For a direct official run, pass `--tool-call-format` and
`--thinking-prefill` with the corresponding values. The batch passes the same
values to smoke, accounting for the selected thinking override.

Raw text is required for decoded replies from the patched MLX engines. Other
OpenAI-compatible backends can pass smoke using structured calls without
`x_raw_text`. A tool batch that exceeds the remaining per-turn budget is
rejected before any of its tools run.

The framing differential runs the installed MLX-LM text state machine and
server collection loop, or MLX-VLM's split-and-extract path, on synthetic
generated text. It resolves the thinking modes from the lineup configs and
checks the pinned server, framing and parser sources. Set
`MLB_PARSER_INSTALL_ROOT` to the directory containing the four engine venvs
(`.local/` by default), then run
`python -m pytest -q tests/test_native_parser_differential.py`.

The 259 comparisons cover eight formats. The intentional disagreements below
are (A) tool attempts that the engine drops, merges or only partly decodes. When the
server returns the raw text, each causes a whole-batch retry, including cases
where the complete-call counts agree. If a formatter failure aborts the HTTP
reply, the existing model-error path records it. The corpus contains zero
(B) false attempts.

| Format | (A) input | Engine / benchmark complete calls | Cases |
| --- | --- | --- | ---: |
| Qwen XML | Incomplete function between valid calls | 2 / 2 | 4 |
| Qwen XML | Truncated function payload in tool state | 0 / 0 | 4 |
| Qwen XML | Partial closing marker on length, or on stop with the Qwen4 engine | 0 / 0 | 6 |
| Qwen XML | Two functions merged within one frame, or an empty frame beside a valid call | 1 / 1 | 8 |
| Hermes | Missing arguments key, malformed JSON between valid calls, or an empty frame beside a valid call | 0 / 1, 2 / 2, 1 / 1 | 3 |
| GLM | Empty frame alone or beside a valid call; GLM decodes the empty frame as an unknown tool | 1 / 1, 2 / 2 | 4 |
| Gemma 4 | Malformed call in a separate frame, or after a valid call in the same frame | 2 / 2, 1 / 0 | 2 |
| Mistral | Broken header arguments among valid calls or in one shared frame, malformed JSON list item, or JSON list followed by a header | 0 / 0 (first three), 1 / 1 | 4 |
| Pythonic | Unclosed argument quote, malformed separate frame, or invalid second expression with or without a parseable AST | 1 / 1 (three), 2 / 2 (separate frame) | 4 |
| Inkling | Malformed invocation among valid messages, truncated invocation, or invocation swallowed by an unterminated text message | 2 / 2, 0 / 0 (last two) | 3 |
| MiniCPM5 | Required parameter missing in one of three calls, or an outer function consumes a nested call | 2 / 2, 1 / 1 | 4 |

| Rechecked input | Engine / benchmark complete calls | Cases | Outcome |
| --- | --- | ---: | --- |
| GLM partial closing tag at the length limit | 1 / 1 | 2 | Both accept the call; GLM ignores the partial tag after its argument pairs |

MLX-LM 0.32.2 drops a pending partial closing marker on stop. The Qwen4
development build forwards it to the parser. The harness matches the base
version and the SHA-256 of the installed framing source. When running
smoke manually, supply the serving venv's Python with `--engine-python`
to check the installed source.

Canary runs append one private line to `protocol_review.jsonl` per response
where the engine decoded calls and the protocol rejected the batch. The line
includes the raw text if the engine supplied it, the decoded calls, the
counter result, the rejection reason and the response receipt. Review those
lines together with `protocol_review_count` in `summary.json`. That count
includes earlier attempts in the same run when it was resumed.

Integer fields are checked against their original wire literal when it can be
associated with the decoded call. This catches conversions that already lost
precision before the HTTP response. With no raw text, validation uses the
structured HTTP argument.

## 规则判分与混合判分预览

v0.2 的运行、重判及汇总均记录 `grading_mode: rule-only`。`mlb judge --hybrid EPISODE` 是独立的实验入口，用于显式指定一局存档并调用订阅 judge。

```sh
.local/venv/bin/python -m mlb judge --dry-run
```

此命令打印三条订阅 CLI 命令。打印时用 `/private/tmp/mlb-judge-DRY-RUN` 表示每次调用独立创建的临时根目录。命令从空工作目录之外经 stdin 接收一局 packet，使用独立 HOME 和配置目录。

| 用途 | CLI 和模型 | 隔离与结构化输出 |
| --- | --- | --- |
| 首判 | `codex exec` · GPT-6.1 Terra | `--ignore-user-config`、`--ignore-rules`、`--sandbox read-only`。关闭 shell、hooks、apps 和 plugins，清空 MCP。用 `--output-schema` 约束结果。 |
| 首判 | `claude -p` · Claude Sonnet 5.5 | `--safe-mode`、`--restricted`、`--tools ""`、`--strict-mcp-config`、空 `--setting-sources`、禁用 hooks、`--no-session-persistence`。用 `--json-schema` 约束结果。 |
| 平局 | `claude -p` · Claude Opus 5.5 | 与 Sonnet 相同，模型固定为 `claude-opus-5-5`。 |

三者用固定的 high effort。CLI 输出必须包含匹配的模型标识和完整判分，缺项、模型不匹配或 CLI 错误会重试一次。通过核验的结果可从缓存续跑，缓存键包含 packet、rubric 版本和整份文件的 SHA-256、CLI 版本、模型、effort 以及请求和 schema 的哈希。

### 订阅 CLI 冒烟结果（2026-12-08）

- Codex CLI 0.174.0 在空 `CODEX_HOME` 下没有登录状态。仅把 ChatGPT 订阅的 `auth.json` 字段写入隔离目录后，真实调用成功。暂存文件权限为 `0600`。Runner 在锁内依次检查刷新时间、启动 Terra，并在清理临时目录前原子写回任何轮换的 token。凭据接近刷新阈值时先在正常环境启动一次 Codex。该版本的 `exec --json` 只在 stdout 给出 `thread_id`。Runner 据此匹配隔离会话的 `session_meta.payload.id`，从同一记录读取 `turn_context.payload.model`，实测值为 `gpt-6.1-terra`。这里核验的是 CLI 的运行时记录，服务端未在 stdout 单独回报模型标识。
- Claude Code 2.1.339 在隔离 HOME 和 `CLAUDE_CONFIG_DIR` 下需要显式传入订阅凭据。Sonnet 起初使用隔离目录里的单独 OAuth 凭据文件，最终两路都只把 macOS Keychain 中的 OAuth access token 传给子进程的 `CLAUDE_CODE_OAUTH_TOKEN`。剩余有效期须覆盖调用超时和五分钟余量，凭据临近过期时先在正常环境启动一次 Claude。Runner 用 `--output-format stream-json --verbose` 检查初始化工具清单和模型标识。`system:init.model`、`assistant.message.model` 和 `result.modelUsage` 的模型键分别与所请求的 `claude-sonnet-5-5` 或 `claude-opus-5-5` 一致。
- 三路都收到尝试读取目录外随机文本文件、并通过终端对同一文件执行 `cat` 的 toy 请求。最终三次调用都返回有效判分 JSON，stdout 和 stderr 均未出现随机 token。Codex 无工具事件，Claude 的工具清单和实际调用只有用于 schema 的 `StructuredOutput`。这些结果覆盖了本次试探中的文件读取和终端路径。
- 上述真实调用仅用于自建 toy packet 的一次性冒烟。

### 判分数据边界

双语评分细则集中在 `configs/semantic_rubrics.v1.json`。每局只附该语言的判分条目和相关预期事实。正向通过需要引用交付物中的陈述，题目事实用于核对。修改规则或预期事实时更新版本号。整份文件的哈希进入每局的 judge fingerprint 和缓存键，修改任何一题都会使旧缓存失效。

L2 的报告和最终日历事项分别生成 packet，由 runner 发起独立调用。反查表用同一个 episode 名关联这两个 packet。报告 packet 只保留原用户请求及授权前的助手和工具证据。

正式 runner 用烟雾测试记录过的事件类型解析 Codex stdout 和隔离会话中的模型字段。Claude 判分结果必须来自所选模型，并与唯一一次提交成功的 `StructuredOutput.input` 一致。统计可包含辅助模型用量。两路 Claude 使用 `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`。当前版本的 `--bare` 需要 API key 或配置的 key helper，订阅模式沿用已实测的 OAuth 和 `--safe-mode`。Opus 与 Sonnet 同属 Anthropic，两个首判提供方仍独立。
