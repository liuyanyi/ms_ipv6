# ModelScope IO

面向 Windows 和 Linux 的 ModelScope 下载和模型同步工具。先生成 JSON 计划，审阅后再执行。下载时 CDN 直链默认强制走 IPv6，其余文件使用普通 IPv4 下载路径。

- 自动识别模型和数据集，也可手动指定类型。
- 使用轻量 `modelscope-hub` 客户端，无需安装完整 ModelScope SDK。
- 支持文件通配过滤、并发下载、已有文件跳过和覆盖。
- 提供 raw 域名 AAAA 解析测试与连接日志。
- 文件元数据可用时，下载完成后校验大小和 SHA-256。
- 实验性支持 Hugging Face → ModelScope 模型同步，固定源提交，提供只读核验和显式中断恢复。

版本变化见 [更新日志](CHANGELOG.md)。

> [开发交接](docs/handoff.md) · [命令与计划](docs/modelscope-io.md) · [仓库同步与恢复](docs/sync.md) · [S0 协议实验](docs/s0.md) · [S6 跨机与性能测试](docs/s6.md)。HTTP 发布仍要求单写者。中断后先核对完整对象，未完成文件从头重传。

## 安装

需要 **Python 3.10+**。在仓库根目录执行：

```bash
python -m pip install .
```

计划生成功能已包含在主依赖中，无需选择 `[plan]` extra。下列单行命令均可在 Windows PowerShell 和 Linux 终端执行。

## 快速开始

```bash
# 生成计划，自动识别仓库类型
ms-io plan download ms://Qwen/Qwen3-0.6B

# 离线审阅文件清单和预计下载量
ms-io show model__Qwen__Qwen3-0.6B.json

# 检查 CDN 直链域名的 IPv6 解析
ms-io test model__Qwen__Qwen3-0.6B.json --raw-dns auto

# 按计划下载
ms-io apply model__Qwen__Qwen3-0.6B.json --local-dir ./downloads/Qwen3-0.6B -v
```

数据集使用相同流程：

```bash
ms-io plan download ms://tencent-community/CL-bench
ms-io apply dataset__tencent-community__CL-bench.json --local-dir ./downloads/CL-bench
```

计划默认命名为 `{repo_type}__{repo_id}.json`，仓库 ID 中的 `/` 替换为 `__`。也可通过 `--output` 指定输出文件。

## HF → ModelScope 同步（实验性）

只支持模型仓库。下面的公开仓示例只读取目录、摘要和小文件，不执行发布。使用 `--hash-budget 0` 可关闭非空文件的补算读取，缺少可信摘要的路径会阻止执行。

```bash
ms-io plan sync hf://Qwen/Qwen3-0.6B ms://Qwen/Qwen3-0.6B --allow-pattern config.json --allow-pattern model.safetensors --hash-budget 1024 -o sync__review.json
ms-io show sync__review.json
ms-io status sync__review.json
ms-io verify sync__review.json --hash-budget 0
```

写入时将目标换成**自己管理的独立私有测试仓**，生成新计划。以下示例的目标 URI 是占位符。同步从环境读取 `MODELSCOPE_API_TOKEN` 和可选 `HF_TOKEN` 或 `HUGGINGFACE_API_TOKEN`。在 Git 工作区复制 `.env.example` 为 `.env`，仅在副本中填写令牌，通过 uv 显式加载。不要提交令牌、真实计划或实验回执。

```bash
uv run --no-sync --env-file .env ms-io plan sync hf://Qwen/Qwen3-0.6B ms://my-org/isolated-test --revision c1899de289a04d12100db370d81485cdf75e47ca --target-revision master --allow-pattern config.json --allow-pattern LICENSE -o sync__test.json
ms-io show sync__test.json
uv run --no-sync --env-file .env ms-io apply sync__test.json --single-writer --workers 1 --transfer-budget 12069
uv run --no-sync --env-file .env ms-io verify sync__test.json
```

审阅时关注 `CONFLICT`、`BLOCKED`、`EXTRA` 和 `upload_upper_bytes`。计划不上传、不建仓、不协商 LFS。实际流量还包括提交编码、元数据、补算与重试。即使所有模型文件都能跳过，首次 apply 也会写入目标 `.sync/`。额外文件会保留并导致严格核验失败。分批、创建私有仓和覆盖指定冲突的操作见[同步命令](docs/modelscope-io.md)。

**同一目标分支同时只允许一个发布进程。** `--single-writer` 表示已确认没有其他进程或人员写这个分支。一个进程可以用 `--workers 4` 并行传文件。中断后按原计划进行[文件级续传](docs/sync.md#文件级续传)，已提交的批次先核对，完整上传的对象确认可用后复用，未传完的文件从头重传。

示例中两份文件合计 12,069 字节。`--transfer-budget` 限制本次 apply 为传输读取的源文件字节，每次尝试前按文件大小预留，包含内联文件和重试。设为 0 可只尝试复用、跳过或发布空文件，仍可能写入锁和提交。预算不足时先查看 status。摘要补算由 `--hash-budget` 单独控制。

若需创建私有仓，规划时加 `--create-private --license Apache-2.0`，许可须与所选源匹配。站点可能自动创建 README.md 和 .gitattributes。此时首次 apply 会停止，应以实际仓库重新规划，去掉建仓选项。

在中国站私有仓实测时，LFS 上传和对象核对使用经核实的 `MODELSCOPE_LFS_ENDPOINT=https://lfs.modelscope.cn`。部分 LFS 路径会触发平台向 .gitattributes 追加规则。默认遇到范围外变化即停止。确需接受时，规划时排除该文件并显式使用 `--allow-lfs-attributes`。仅允许本批 LFS 路径的精确追加，详见[实测记录](docs/s0.md)。普通文本可能被平台转换换行，严格核验仍以源原始字节为准。

## 从 ms-ipv6 迁移

新发行包和命令为 `ms-io`，Python 包为 `ms_io`。此分支从源码安装，不提供旧命令别名。原 `plan` 改为 `plan download`，原 `download` 改为 `apply`，DNS 子命令仍用 `test`。旧版 v1 下载计划可直接用于 show、test 和 apply。

新计划包含 `kind=download`、`schema_version=1`、源 URI 和内容摘要 `plan_id`。只执行可信来源的计划，摘要用于检错。下载仍使用 master，未固定 Git 提交。需要追踪变更时重新生成计划。带查询参数的 CDN 直链只记录主机名，执行时重新获取，私有仓库需在执行环境配置凭据。任一文件下载失败时 apply 返回非零退出码。

## 生成计划

```text
ms-io plan download [auto|model|dataset] <repo_id> [选项]
```

仓库可写为 `ms://owner/repo` 或 `owner/repo`。省略类型时，分别查询模型和数据集元数据。只有一种类型可访问时自动选定；两种类型均可访问时，提示手动指定。仓库不存在或不可见时提示检查 ID、站点和权限；网络、认证或服务错误直接报错。

原有手动指定方式继续有效：

```bash
ms-io plan download model Qwen/Qwen3-0.6B
ms-io plan download dataset tencent-community/CL-bench
```

| 选项 | 说明 |
| --- | --- |
| `-o, --output FILE` | 指定计划输出路径 |
| `--allow-pattern PATTERN` | 只保留匹配的文件，可重复指定 |
| `--ignore-pattern PATTERN` | 排除匹配的文件，可重复指定，优先于允许规则 |
| `--token TOKEN` | 显式指定 ModelScope token |
| `-v, --verbose` | 输出详细日志 |

过滤规则区分大小写，按远端仓库的 `/` 路径匹配。目录模式可写为 `weights/`，文件模式可写为 `*.safetensors`：

```bash
ms-io plan download ms://Qwen/Qwen3-0.6B --allow-pattern "*.safetensors" --ignore-pattern "*.tmp" --output weights.json
```

认证优先级为：`--token`、环境变量 `MODELSCOPE_API_TOKEN`、Hub 客户端保存的凭据。公开仓库无需登录。可通过 `MODELSCOPE_ENDPOINT` 指定站点，例如 `https://modelscope.cn` 或 `https://modelscope.ai`。

Token 用于仓库查询和直链探测，不写入计划文件。后续下载需要认证且没有可用直链的文件时，仍受仓库权限限制。

## 执行下载

```text
ms-io apply <plan.json> --local-dir <DIR> [选项]
```

| 选项 | 说明 |
| --- | --- |
| `--local-dir DIR` | 下载根目录，必填 |
| `--workers N` | 并发数，默认 `4` |
| `--timeout SEC` | HTTP 超时秒数，默认 `60` |
| `--overwrite` | 重新下载已有目标文件，完成后替换 |
| `--no-skip-existing` | 关闭已有文件跳过；同时指定时以 `--overwrite` 为准 |
| `--raw-dns DNS` | raw 域名的 AAAA 解析方式，默认 `auto` |
| `--allow-raw-direct` | 直接下载 raw URL，跳过 AAAA 检查和 IPv6 强制 |
| `-v, --verbose` | 输出详细日志 |

重新执行时默认跳过已有目标文件；未完成文件从头下载。下载内容先写入 `.part` 临时文件，校验通过后替换目标文件。

```bash
ms-io apply weights.json --local-dir ./weights --workers 8 --timeout 120
ms-io apply weights.json --local-dir ./weights --overwrite
```

## IPv6 与 DNS

计划生成阶段通过主站 API 查询元数据和探测直链，按常规网络配置连接。下载阶段根据计划中的文件信息选择路径：

| 文件信息 | 默认下载方式 |
| --- | --- |
| 有 `raw_url` | 检查 raw 域名 AAAA，强制连接解析出的 IPv6 地址 |
| 无 `raw_url` | 使用原始 API URL，通过普通 IPv4 路径下载 |

`--raw-dns` 支持 `auto`、`system`、`aliyun`、`tencent`、`cloudflare`、`google`、`quad9` 和自定义 DNS 地址。`auto` 按阿里云、腾讯云、Cloudflare、Google、Quad9 的内置地址顺序探测，找到第一个可返回 AAAA 的 DNS 后停止。

`test` 子命令只检查 raw 域名解析，不下载文件。默认测试所有内置 DNS 和系统解析；相同域名会合并处理：

```bash
ms-io test weights.json
ms-io test weights.json --raw-dns auto
ms-io test weights.json --raw-dns aliyun --raw-dns system
```

如果接受使用 raw URL 直接连接，可显式开启：

```bash
ms-io apply weights.json --local-dir ./weights --allow-raw-direct
```

该选项会在下载前输出提示，并解除 raw 文件的 IPv6 强制。

## 常见问题

| 情况 | 处理 |
| --- | --- |
| 自动识别提示类型歧义 | 使用 `plan download model <repo_id>` 或 `plan download dataset <repo_id>` |
| 仓库不存在或不可见 | 核对 ID、站点、token 及仓库权限 |
| raw 域名没有 AAAA | 尝试指定 DNS；接受直接连接时使用 `--allow-raw-direct` |
| 解析成功但 IPv6 连接失败 | 检查本机 IPv6 出口，使用 `-v` 查看连接日志 |
| 计划没有 raw URL | 该文件将使用原始 API URL 下载 |
| 下载慢或超时 | 调整 `--workers`、`--timeout`，必要时更换 `--raw-dns` |
| 已有文件被跳过 | 使用 `--overwrite` 重新下载 |

查看完整参数或版本：

```bash
ms-io plan download --help
ms-io apply --help
ms-io show --help
ms-io test --help
ms-io --version
```

## 开发与发布

使用 uv 安装锁定的开发环境并运行离线检查：

```bash
uv sync --extra dev --locked
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync mypy src
uv run --no-sync pytest -q -k "not test_ipv6_connection"
```

真实 IPv6 连通性需在具备 IPv6 出口的本机单独验证，也可直接运行完整测试：

```bash
uv run --no-sync pytest -q
```

离线测试包含下载、DNS、同步规划、模拟双端服务、限流、并发传输、进程中断及严格核验。真实站点验证与离线测试分开进行。

GitHub Actions 仅在推送 `v*` 标签或手动运行发布工作流时执行 Windows/Linux × Python 3.10/3.12 检查。所有检查通过后才会构建并发布到 PyPI，任一组失败都会阻止发布。普通提交和 PR 不触发 CI；发布检查不依赖公网 IPv6 连通性。

本地构建与分发包检查：

```bash
uv build
uv run --no-sync twine check dist/*
```

Bash 环境也可使用 `scripts/` 中的构建和上传脚本。正式发布前同步 `pyproject.toml` 与 `src/ms_io/__init__.py` 的版本号，并将 [更新日志](CHANGELOG.md) 的“未发布”条目归入对应版本。

## 许可证

[MIT](LICENSE)
