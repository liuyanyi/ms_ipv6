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
ms-io download plan ms://Qwen/Qwen3-0.6B

# 离线审阅文件清单和预计下载量
ms-io show model__Qwen__Qwen3-0.6B.json

# 检查 CDN 直链域名的 IPv6 解析
ms-io download test model__Qwen__Qwen3-0.6B.json --raw-dns auto

# 按计划下载
ms-io download model__Qwen__Qwen3-0.6B.json --local-dir ./downloads/Qwen3-0.6B -v
```

数据集使用相同流程：

```bash
ms-io download plan ms://tencent-community/CL-bench
ms-io download dataset__tencent-community__CL-bench.json --local-dir ./downloads/CL-bench
```

下载计划默认命名为 `{repo_type}__{repo_id}.json`，仓库 ID 中的 `/` 替换为 `__`。也可通过 `-o` 或 `--output` 指定输出文件。下载默认跳过已有文件，重新下载时加 `--overwrite`。

## HF → ModelScope 同步（实验性）

只支持模型仓库。**先用 HF 地址生成计划，再在执行或查询时指定 MS 地址。** `sync plan` 只读 HF 元数据，无需 MS 地址和令牌。同一份计划可以带到另一台机器，也能用于多个目标仓。下面用公开仓的 LFS 权重演示只读核对。

```bash
ms-io sync plan hf://Qwen/Qwen3-0.6B --allow-pattern model.safetensors -o sync__review.json
ms-io show sync__review.json
ms-io sync status sync__review.json ms://Qwen/Qwen3-0.6B
```

下载和同步都可以省略 `-o`。例如 `ms-io sync plan hf://Qwen/Qwen3-0.6B` 会在当前目录生成 `sync__Qwen__Qwen3-0.6B__<计划ID前12位>.json`，命令末尾会显示实际路径。脚本需要固定文件名时使用 `-o`。

`sync status` 只访问 MS，按计划逐个核对目标文件，输出 JSON。文件一致返回 `0`。缺失、多出、内容不同或无法核验时返回 `2`，仍会列出差异、锁和基线。要确认同步已完成，同时检查 `verified=true`、`baseline_recorded=true` 和 `lock=null`。

中国站通过同站点的 `.git/info/refs` HTTPS 请求确认分支头，无需安装 Git。执行报告中的 `commit_count` 与[分段耗时](docs/sync.md#核验与报告)可用于定位等待。符合条件的小批次可将锁与内容一起提交，核验通过后再记录成功并解锁。详见[提交次数](docs/sync.md#提交次数)和[小文件实测](docs/s0.md#小文件提交合并实测)。

**每份新计划都重新发布 HF 普通 Git 文件，只有 HF LFS 文件可根据目标快照跳过或按对象去重。** 普通文件在执行时读取，校验 Git 对象 ID 并计算 SHA-256。若 MS 用 LFS 存储它并确认对象已存在，仍提交文件引用，可省去 PUT。已提交批次恢复时无需重传，同一份成功计划在原提交上重放也只做核验。MS 端核验只用 API 提供的文件大小与 SHA-256。

若普通文件尚无本计划的上传记录，`status` 可以判断路径和大小，同大小文件可能列入 `unverifiable`。首次接管同名且同大小的普通文件会检查原始内容是否相同。内容不同则停止，保留目标文件。详见[冲突与接管](docs/sync.md#从快照生成计划)。

下面只同步两个小文件。请将执行和查询命令的目标 URI 换成**自己管理的独立私有测试仓**。同步从环境读取 `MODELSCOPE_API_TOKEN` 和可选 `HF_TOKEN` 或 `HUGGINGFACE_API_TOKEN`。在 Git 工作区复制 `.env.example` 为 `.env`，仅在副本中填写令牌，通过 uv 显式加载。不要提交令牌、真实计划或实验回执。

```bash
uv run --no-sync --env-file .env ms-io sync plan hf://Qwen/Qwen3-0.6B --revision c1899de289a04d12100db370d81485cdf75e47ca --allow-pattern config.json --allow-pattern LICENSE -o sync__test.json
ms-io show sync__test.json
uv run --no-sync --env-file .env ms-io sync sync__test.json ms://my-org/isolated-test --target-revision master --workers 1 --transfer-budget 12K
uv run --no-sync --env-file .env ms-io sync status sync__test.json ms://my-org/isolated-test
```

`show` 显示源版本、建仓许可、文件清单和首轮读取与上传上界。执行时才根据 MS 目标快照和上次成功清单确定冲突、跳过及发布批次。冲突会在写入前列出。实际流量还包括提交编码、元数据和重试。即使所有模型文件都能跳过，首次执行同步也会写入目标 `.sync/`。额外文件会保留并导致严格核验失败。分批、创建私有仓和覆盖指定冲突的操作见[同步命令](docs/modelscope-io.md)。

### 同步中断后

**同一目标分支同时只允许一个发布进程。** 一个进程可用 `--workers 4` 并行传文件。普通 `sync` 遇到已有锁就停止。以下命令假定凭据已加载到当前环境。若使用 `.env`，请沿用上面的 `uv run --no-sync --env-file .env` 前缀。先运行 `ms-io sync status sync__test.json ms://my-org/isolated-test`，确认旧进程已停止且 `lock.matches_plan` 为 true，再按目的选择一项操作。

| 目的 | 命令 | 结果 |
|---|---|---|
| 继续原计划 | `ms-io sync sync__test.json ms://my-org/isolated-test --resume` | 接管锁，按已提交批次恢复，严格核验成功后自动解锁 |
| 终止本次同步 | `ms-io sync sync__test.json ms://my-org/isolated-test --abort` | 只移除这份计划的锁，已提交文件和旧成功基线保留。下次启动重新检查目标 |

恢复和终止都要求存在匹配的锁。若在准备小文件时中断且尚未提交，确认旧进程已停、无锁且目标符合预期后直接重跑原命令。自动化脚本可加 `--run-id RUN_ID` 指定刚刚查询到的 `lock.run_id`，持有者变化时命令会停止。`--abort` 不会关闭另一台机器上的进程。HTTP 提交仍有[并发限制](docs/sync.md#http-发布的单写者约束)。

[文件级续传](docs/sync.md#文件级续传)先核对已提交的批次，完整上传的对象重新确认可用后复用，未传完的文件从头重传。

### 同步预算与仓库选项

示例中两份文件合计 12,069 字节，`12K` 的预算是 12,288 字节。`--transfer-budget` 接受整数字节数或 `512K`、`128M`、`1.5G` 等写法。K、M、G 不区分大小写，按 1024 进位，不足一字节的部分向下取整。每次尝试前按整份文件预留，所有线程共享预算，包含内联文件和重试。设为 0 仍可能写锁和提交。只读核对用 `sync status`。

HF 普通文件在 MS 上可能需要用 LFS 存储。客户端逐个暂存这类文件，超过 8 MiB 时使用系统临时目录，处理完关闭并清理。HF LFS 权重仍直接流式传输。

若需创建私有仓，在执行时加 `--create-private`。

```bash
ms-io sync sync__test.json ms://my-org/new-model --create-private --transfer-budget 12K
```

规划时从 HF 元数据识别许可并写入 `license`，不下载 README 或 LICENSE。执行时只有在确认缺仓后才创建。若许可无法唯一识别，先核对源许可，再给执行命令加 `--license ID`。已有仓库的权限和许可保持不变。新仓自动生成的 README.md 和 `.gitattributes` 如果均在同步范围外，工具会保留它们并继续。若有初始化文件在范围内，先停止，请用 `sync status` 核对。

在中国站私有仓实测时，LFS 上传和对象核对使用经核实的 `MODELSCOPE_LFS_ENDPOINT=https://lfs.modelscope.cn`。若已有仓库的 `.gitattributes` 在同步范围外且能核实原文，新计划自动允许 MS 为本批 LFS 文件精确追加规则。其他范围外变化仍会停止同步。范围内的 `.gitattributes` 与普通文件一样严格核验，详见[规则检查](docs/sync.md#数据传输与发布)。普通文本可能被平台转换换行，严格核验仍以源原始字节为准。

## 从 ms-ipv6 迁移

新发行包和命令为 `ms-io`，Python 包为 `ms_io`。从源码安装后，用 `download plan` 生成下载计划，用 `download` 执行下载。旧版 v1 下载计划可直接用于 `show`、`download test` 和 `download`。同步使用 `sync plan` 和 `sync`，两个执行入口各自校验计划类型。

新下载计划包含 `kind=download`、`schema_version=1`、源 URI 和内容摘要 `plan_id`。新同步计划使用 `kind=sync` 和 `schema_version=3`。v1、v2 同步计划已绑定目标，继续使用 `ms-io sync PLAN` 和 `ms-io sync status PLAN`，无需追加地址。原动作与预算不变。只执行可信来源的计划，摘要用于检错。下载仍使用 master，未固定 Git 提交。需要追踪变更时重新生成计划。带查询参数的 CDN 直链只记录主机名，执行时重新获取，私有仓库需在执行环境配置凭据。任一文件下载失败时 download 返回非零退出码。

## 生成计划

```text
ms-io download plan [auto|model|dataset] <repo_id> [选项]
```

仓库可写为 `ms://owner/repo` 或 `owner/repo`。省略类型时，分别查询模型和数据集元数据。只有一种类型可访问时自动选定；两种类型均可访问时，提示手动指定。仓库不存在或不可见时提示检查 ID、站点和权限；网络、认证或服务错误直接报错。

原有手动指定方式继续有效：

```bash
ms-io download plan model Qwen/Qwen3-0.6B
ms-io download plan dataset tencent-community/CL-bench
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
ms-io download plan ms://Qwen/Qwen3-0.6B --allow-pattern "*.safetensors" --ignore-pattern "*.tmp" --output weights.json
```

认证优先级为：`--token`、环境变量 `MODELSCOPE_API_TOKEN`、Hub 客户端保存的凭据。公开仓库无需登录。可通过 `MODELSCOPE_ENDPOINT` 指定站点，例如 `https://modelscope.cn` 或 `https://modelscope.ai`。

Token 用于仓库查询和直链探测，不写入计划文件。后续下载需要认证且没有可用直链的文件时，仍受仓库权限限制。

## 执行下载

```text
ms-io download <plan.json> --local-dir <DIR> [选项]
```

| 选项 | 说明 |
| --- | --- |
| `--local-dir DIR` | 下载根目录，必填 |
| `--workers N` | 并发数，默认 `4` |
| `--timeout SEC` | HTTP 超时秒数，默认 `60` |
| `--overwrite` | 重新下载已有目标文件，完成后替换 |
| `--raw-dns DNS` | raw 域名的 AAAA 解析方式，默认 `auto` |
| `--allow-raw-direct` | 直接下载 raw URL，跳过 AAAA 检查和 IPv6 强制 |
| `-v, --verbose` | 输出详细日志 |

重新执行时默认跳过已有目标文件。未完成文件从头下载。下载内容先写入 `.part` 临时文件，校验通过后替换目标文件。

```bash
ms-io download weights.json --local-dir ./weights --workers 8 --timeout 120
ms-io download weights.json --local-dir ./weights --overwrite
```

## IPv6 与 DNS

计划生成阶段通过主站 API 查询元数据和探测直链，按常规网络配置连接。下载阶段根据计划中的文件信息选择路径：

| 文件信息 | 默认下载方式 |
| --- | --- |
| 有 `raw_url` | 检查 raw 域名 AAAA，强制连接解析出的 IPv6 地址 |
| 无 `raw_url` | 使用原始 API URL，通过普通 IPv4 路径下载 |

`--raw-dns` 支持 `auto`、`system`、`aliyun`、`tencent`、`cloudflare`、`google`、`quad9` 和自定义 DNS 地址。`auto` 按阿里云、腾讯云、Cloudflare、Google、Quad9 的内置地址顺序探测，找到第一个可返回 AAAA 的 DNS 后停止。

`download test` 只检查 raw 域名解析，不下载文件。默认测试所有内置 DNS 和系统解析，相同域名会合并处理。

```bash
ms-io download test weights.json
ms-io download test weights.json --raw-dns auto
ms-io download test weights.json --raw-dns aliyun --raw-dns system
```

如果接受使用 raw URL 直接连接，可显式开启：

```bash
ms-io download weights.json --local-dir ./weights --allow-raw-direct
```

该选项会在下载前输出提示，并解除 raw 文件的 IPv6 强制。

## 常见问题

| 情况 | 处理 |
| --- | --- |
| 自动识别提示类型歧义 | 使用 `download plan model <repo_id>` 或 `download plan dataset <repo_id>` |
| 仓库不存在或不可见 | 核对 ID、站点、token 及仓库权限 |
| raw 域名没有 AAAA | 尝试指定 DNS；接受直接连接时使用 `--allow-raw-direct` |
| 解析成功但 IPv6 连接失败 | 检查本机 IPv6 出口，使用 `-v` 查看连接日志 |
| 计划没有 raw URL | 该文件将使用原始 API URL 下载 |
| 下载慢或超时 | 调整 `--workers`、`--timeout`，必要时更换 `--raw-dns` |
| 已有文件被跳过 | 使用 `--overwrite` 重新下载 |

查看完整参数或版本：

```bash
ms-io download plan --help
ms-io download --help
ms-io sync plan --help
ms-io sync --help
ms-io sync status --help
ms-io show --help
ms-io download test --help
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
