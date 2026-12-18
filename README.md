# ModelScope IO

面向 Windows 和 Linux 的 ModelScope 下载和模型同步工具。先生成 JSON 计划，审阅后再执行。下载时 CDN 直链默认强制走 IPv6，其余文件使用普通 IPv4 下载路径。

- 自动识别模型和数据集，也可手动指定类型。
- 使用轻量 `modelscope-hub` 客户端，无需安装完整 ModelScope SDK。
- 支持查询模型分支、按版本分别规划、文件通配过滤、并发下载和离线预演。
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

# 查看计划中的全部文件，再按本地已有文件估算剩余下载量
ms-io show model__Qwen__Qwen3-0.6B.json
ms-io download model__Qwen__Qwen3-0.6B.json --local-dir ./downloads/Qwen3-0.6B --dry-run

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

`show` 统计整份计划。`download --dry-run` 只检查本地路径和大小，不联网、不建目录、不读文件内容。已有文件大小不符时会提示仍将跳过，并返回 2。只需补齐个别文件时，先移走对应文件。`--overwrite` 将覆盖选中范围内的**全部**已有文件，可先配合 `--dry-run` 查看代价。

未指定版本的下载计划默认命名为 `{repo_type}__{repo_id}.json`，仓库 ID 中的 `/` 替换为 `__`。也可通过 `-o` 或 `--output` 指定输出文件。下载默认跳过已有文件，重新下载时加 `--overwrite`。

## HF → ModelScope 同步（实验性）

目前只支持模型仓库。**`sync plan` 默认规划全部 HF 分支，`sync` 默认执行计划中的全部分支。** 规划只读 HF 元数据，固定源提交、文件范围和建仓许可。先保存计划，预演、执行和核验时再指定 MS 仓库。可以把同一份计划带到另一台机器，或用于多个目标。

| 想了解什么 | 命令 | 访问范围 |
|---|---|---|
| 一份计划包含哪些分支、各自写到哪里 | `ms-io sync plan hf://owner/repo -o all.json` | 只读 HF 分支与文件元数据，保存计划 |
| 这次选了哪些源文件 | `ms-io show PLAN` | 离线读计划 |
| 现在执行会改哪些文件、要读多少数据 | `ms-io sync PLAN TARGET --dry-run` | 只读 MS 元数据和 `.sync/` 控制文件 |
| 恢复还要读多少数据 | `ms-io sync PLAN TARGET --resume --dry-run` | 只读 MS，核对原计划和锁 |
| 目标文件是否一致、这次同步是否完成 | `ms-io sync status PLAN TARGET` | 只读 MS 元数据和 `.sync/` 控制文件 |

**跨机时只复制原计划 JSON。** 计划中没有模型正文和令牌。规划机只需访问 HF，预演和 `status` 只需访问 MS。正式执行或接管的机器需要能访问 HF 源站及文件分发地址、MS 目标站和上传站点。每台机器单独配置凭据。MS 写入需要 `MODELSCOPE_API_TOKEN`，受限 HF 仓库还需要 `HF_TOKEN` 或 `HUGGINGFACE_API_TOKEN`。

### 按硬件选择模型分支

不指定分支时，`main` 对应 MS 的 `master`，其余分支同名。不包含标签和 PR。`--all-branches` 仍可显式指定。规划后新增的分支需要重新规划，旧计划只执行原来选定的范围。

```bash
ms-io sync plan hf://local-inference-lab/DeepSeek-V4.1-Flash-1214-TrellisMX-2.35bpw-FLARE -o flare.json
ms-io show flare.json
ms-io sync flare.json ms://my-org/flare --dry-run
```

[FLARE 1214](https://huggingface.co/local-inference-lab/DeepSeek-V4.1-Flash-1214-TrellisMX-2.35bpw-FLARE) 在[本次检查](docs/s0.md#flare-多分支规划)中有三个分支。`main` 只有 5 个普通文件，`gb202` 和 `source` 分别约 396 GB 和 171 GB。`show` 离线查看映射、固定提交、文件数和许可，加 `-v` 展开文件。预演列出冲突、待创建的分支和本次读取量。

中国站正式同步时会为缺失的目标分支创建独立空分支，不继承 `master` 的文件或锁。其他站点需要预先准备好目标分支。若仓库也不存在，预演和执行都加 `--create-private`。本例 `source` 许可未识别，用整份计划建仓还需核对后显式指定 `--license`。

**正式执行前，请确认目标仓库以及约 566 GB 的首轮读取上界。** 分支按顺序发布，共享一次 `--transfer-budget`。任何分支失败都会停止，已完成的分支保留。

```bash
ms-io sync flare.json ms://my-org/flare
ms-io sync status flare.json ms://my-org/flare
```

只需要说明和某款硬件的权重时，用 `--branches` 缩小规划范围。也可以在规划时改名，或用原计划加 `--branch` 仅操作一个分支。

```bash
ms-io sync plan hf://local-inference-lab/DeepSeek-V4.1-Flash-1214-TrellisMX-2.35bpw-FLARE --branches main gb202 -o flare-gpu.json
ms-io sync plan hf://local-inference-lab/DeepSeek-V4.1-Flash-1214-TrellisMX-2.35bpw-FLARE --branches main gb202:blackwell -o flare-renamed.json
ms-io sync flare-renamed.json ms://my-org/flare --branch gb202 --dry-run
```

`--branch` 始终填 **HF 源分支**，即使目标改名为 `blackwell` 也填 `gb202`。中断后先用原计划核对 `sync status`，确认旧进程已停，再用 `--resume --dry-run` 查看整份计划的剩余工作。终止或授权覆盖必须用 `--branch` 指明一个分支。详见[恢复及共享预算](docs/sync.md#多分支同步)。

只同步一个指定分支也可用 `--branches gb202`。如需按标签或提交规划，用原有的 `--revision REF`，执行时用 `--target-revision BRANCH` 指定 MS 分支，省略时使用 MS 默认分支。重复 `--revision` 会生成多份独立计划，此时省略 `-o`。

从已有的 MS 模型分支下载时，为不同分支使用不同的本地目录，避免同名文件被跳过。显式选择模型分支后，计划会记录分支名和完整提交，目录与文件 API 地址使用该提交。生成下载计划时会探测文件直链。

```bash
ms-io download plan model ms://my-org/flare --revision gb202 -o model__gb202.json
ms-io download model__gb202.json --local-dir ./downloads/flare/gb202 --dry-run
```

### 在公开仓试用只读命令

```bash
ms-io sync plan hf://Qwen/Qwen3-0.6B --revision c1899de289a04d12100db370d81485cdf75e47ca --allow-pattern model.safetensors --allow-pattern tokenizer.json -o sync__review.json
ms-io show sync__review.json
ms-io sync sync__review.json ms://Qwen/Qwen3-0.6B --dry-run
ms-io sync status sync__review.json ms://Qwen/Qwen3-0.6B
```

这四步不下载模型正文，也不写仓库。[实测](docs/s0.md#v3-只读规划与目标核对)中两个 LFS 文件均为 `SKIP`，预计 HF 读取量为 0。`status` 报告 `verified=true`、`completed=false`。文件已一致，目标没有这份新计划的成功记录。

**判断整次同步是否完成看 `completed`。** 它要求文件一致、本计划的成功基线对应当前提交、当前无锁。`status` 退出码只表示文件核验结果。一致返回 0，缺失、多出、内容不同或无法核验返回 2，仍可读取 JSON 中的锁和差异。若成功后有人又提交了其他文件，原计划的 `completed` 可能变为 `false`。它描述当前提交，历史上成功的同步仍然有效。

预演在终端用 Rich 展示动作、冲突路径和读取量。超过 12 条时默认只列需核对的路径，加 `-v` 展开。重定向预演输出可取得全部文件的 JSON。单版本 `sync` 正式执行和 `sync status` 的标准输出仍为 JSON。多分支计划在终端以 Rich 汇总，重定向时输出一份完整 JSON。命令提示写到标准错误。`ready=true` 只表示未发现阻断项。`budget_status=uncertain` 表示预算需要依赖部分 LFS 复用，仍可能耗尽。详见[预演与预算](docs/modelscope-io.md#只读预演)。

### 用私有仓同步两个小文件

把 `ms://my-org/isolated-test` 换成自己管理的独立私有仓。同步写入使用 `MODELSCOPE_API_TOKEN`，HF 可用 `HF_TOKEN` 或 `HUGGINGFACE_API_TOKEN`。在源码工作区将 `.env.example` 复制为 `.env`，只在副本中填写凭据。以下示例用 uv 显式加载。不要提交令牌、真实计划或实验回执。

```bash
uv run --no-sync --env-file .env ms-io sync plan hf://Qwen/Qwen3-0.6B --revision c1899de289a04d12100db370d81485cdf75e47ca --allow-pattern config.json --allow-pattern LICENSE -o sync__test.json
uv run --no-sync --env-file .env ms-io sync sync__test.json ms://my-org/isolated-test --create-private --transfer-budget 12K --dry-run
```

确认目标、许可和预算后，去掉 `--dry-run` 正式执行。

```bash
uv run --no-sync --env-file .env ms-io sync sync__test.json ms://my-org/isolated-test --create-private --transfer-budget 12K
uv run --no-sync --env-file .env ms-io sync status sync__test.json ms://my-org/isolated-test
```

这两个文件合计 12,069 字节，`12K` 为 12,288 字节。`--transfer-budget` 接受整数字节或 `512K`、`128M`、`1.5G` 等写法，大小写均可，按 1024 进位，向下取整到字节。所有线程共享预算，每次尝试按整个文件预留，含内联和重试。**预算设为 0 仍可能建仓、写锁或提交。只读预演请用 `--dry-run`。**

### 第一次同步完整模型

后续示例假设凭据已在环境中。使用 `.env` 时给每条命令加上 `uv run --no-sync --env-file .env` 前缀。换成你管理的目标地址，省略路径筛选即可选择完整模型。

```bash
ms-io sync plan hf://Qwen/Qwen3-0.6B --revision c1899de289a04d12100db370d81485cdf75e47ca -o sync__full.json
ms-io show sync__full.json
ms-io sync sync__full.json ms://my-org/qwen-mirror --create-private --transfer-budget 2G --dry-run
```

`--create-private` 将目标限定为私有仓。已有私有仓可继续，已有公开仓或内部可见仓会停止。只有正式执行、带令牌确认缺仓且许可明确后才会新建私有仓。预演按空仓估计。许可未识别时，核对源仓许可，再在预演和执行时加 `--license ID`。

确认可接受预计流量及目标变更后再执行。`2G` 是示例预算，按实际可用额度调整。若提示需要分批，审阅中间版本可见的影响后，在预演和执行时都加 `--allow-batches`。

```bash
ms-io sync sync__full.json ms://my-org/qwen-mirror --create-private --transfer-budget 2G --workers 4
ms-io sync status sync__full.json ms://my-org/qwen-mirror
```

同步到新仓默认分支时，若平台自动生成的 `README.md`、`.gitattributes` 等文件在同步范围内，命令会在建仓后停止并列出路径。本次尚未写锁，先用 `status` 核对。仅当下列两条路径确实冲突且你允许用 HF 版本覆盖时，才使用这个示例。检查通过后去掉 `--dry-run` 普通启动。若初始化文件都在范围外，工具会保留它们并继续。

```bash
ms-io sync sync__full.json ms://my-org/qwen-mirror --create-private --transfer-budget 2G --overwrite-path README.md --overwrite-path .gitattributes --dry-run
```

### 跟进 HF 的最新版本

确认上一次已完成并保留原计划。这里沿用单版本同步，用 `--revision main` 固定 HF 的 `main` 最新提交。省略 `-o` 时文件名包含源仓、版本和计划 ID 前 12 位。

```bash
ms-io sync plan hf://Qwen/Qwen3-0.6B --revision main -o sync__latest.json
ms-io sync sync__latest.json ms://my-org/qwen-mirror --create-private --transfer-budget 2G --dry-run
```

新计划每次都重新读取和发布 HF 普通 Git 文件。只有 HF LFS 文件可以按目标摘要跳过或按对象去重。普通文件转 MS LFS 后即使可复用对象、省去 PUT，仍需从 HF 重读。重新运行已成功的原计划且目标提交未变时只做核验。

若 MS 上的 `README.md` 被单独修改，预演会列出 `CONFLICT`。只在核对后允许覆盖该文件时添加 `--overwrite-path README.md`，再次预演。若无冲突则省略该选项。`BLOCKED` 需要先解决证据不足等问题。`EXTRA` 是范围内的目标独有文件。工具会保留这些文件，并在写锁、传输和发布前停止。需要保留在范围外时，重新规划并用 `--ignore-pattern` 排除相应路径。详见[三方比较](docs/sync.md#从快照生成计划)。

```bash
# 仅适用于已确认要覆盖 README.md 的情况
ms-io sync sync__latest.json ms://my-org/qwen-mirror --create-private --transfer-budget 2G --overwrite-path README.md --dry-run
ms-io sync sync__latest.json ms://my-org/qwen-mirror --create-private --transfer-budget 2G --overwrite-path README.md
ms-io sync status sync__latest.json ms://my-org/qwen-mirror
```

### 非默认分支中断后恢复

**同一目标分支同时只允许一个发布进程。** 一个进程可用 `--workers 4` 并行传文件。以下独立示例假定中断任务从一开始就在 `staging` 分支上运行。接手机器需保留原计划和目标地址，每条命令都指定原分支。

```bash
ms-io sync status sync__latest.json ms://my-org/qwen-mirror --target-revision staging
```

- `completed=true` 时已完成。无锁且未完成时，确认旧进程已停、目标符合预期，再按原参数普通启动。
- `lock.matches_plan=true` 只说明锁匹配，无法判断旧进程是否存活。可先只读预演剩余工作量。确认旧进程已停止后，再决定恢复或终止。把 `RUN_ID` 替换为刚查到的 `lock.run_id`，或直接使用 CLI 打印的带 ID 命令。持有者变化时会停止。
- 锁不匹配时，核对原计划、仓库和分支。重新规划会产生新 ID，无法接管旧锁。

| 目的 | 命令 |
|---|---|
| 只读估算剩余 HF 读取量，不接管锁 | `ms-io sync sync__latest.json ms://my-org/qwen-mirror --target-revision staging --resume --run-id RUN_ID --dry-run --transfer-budget 2G` |
| 按已提交文件恢复，预算按剩余额度填写 | `ms-io sync sync__latest.json ms://my-org/qwen-mirror --target-revision staging --resume --run-id RUN_ID --transfer-budget 2G` |
| 终止本次同步并移除锁，保留已提交文件和旧基线 | `ms-io sync sync__latest.json ms://my-org/qwen-mirror --target-revision staging --abort --run-id RUN_ID` |

每次调用的 `--transfer-budget` 独立计算，重新指定剩余额度。恢复接管会更换锁 ID。若再次中断，重新查询 `status` 并采用新的 `--run-id`。`--abort` 不会关闭远端进程。[文件级续传](docs/sync.md#文件级续传)会重新确认完整对象，未传完且仍需上传的文件从头重传。首次接管同名同大小的普通文件若在执行时发现内容不同，会留下锁。决定覆盖前先终止并解锁，再以 `--overwrite-path` 预演，最后普通启动。

### 站点和传输说明

中国站通过同站点的 `.git/info/refs` HTTPS 请求确认分支头。仅在正式启动且需建分支时用 Git Smart HTTP 创建引用，无需安装 Git。私有仓 LFS 上传和对象核对使用经核实的 `MODELSCOPE_LFS_ENDPOINT=https://lfs.modelscope.cn`。HF 普通文件转 MS LFS 时逐个暂存，超过 8 MiB 使用系统临时目录。HF LFS 权重直接流式传输。

MS 目标文件核验依赖 API 提供的大小和 SHA-256。普通文件的预期摘要在执行时计算，尚无本计划的记录时同名同大小文件可能列入 `unverifiable`。`unverifiable_reasons` 会按路径说明缺少源摘要、目标摘要还是两者都缺。文本换行转换仍按原始字节严格核验。范围外 `.gitattributes` 的追加检查、[提交次数](docs/sync.md#提交次数)、[分段耗时](docs/sync.md#核验与报告)与[单写者约束](docs/sync.md#http-发布的单写者约束)见[同步设计](docs/sync.md)。实测见[小文件提交合并](docs/s0.md#小文件提交合并实测)。

## 从 ms-ipv6 迁移

新发行包和命令为 `ms-io`，Python 包为 `ms_io`。从源码安装后，用 `download plan` 生成下载计划，用 `download` 执行下载。旧版 v1 下载计划可直接用于 `show`、`download test` 和 `download`。同步使用 `sync plan` 和 `sync`，两个执行入口各自校验计划类型。

新下载计划包含 `kind=download`、`schema_version=1`、源 URI 和内容摘要 `plan_id`。新同步计划使用 `kind=sync` 和 `schema_version=3`。v1、v2 同步计划已绑定目标，继续使用 `ms-io sync PLAN` 和 `ms-io sync status PLAN`，无需追加地址。原动作与预算不变。只执行可信来源的计划，摘要用于检错。下载未指定 `--revision` 时沿用 `master`，未固定 Git 提交。需要追踪变更时重新生成计划。带查询参数的 CDN 直链只记录主机名，执行时重新获取，私有仓库需在执行环境配置凭据。任一文件下载失败时 download 返回非零退出码。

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
| `-o, --output FILE` | 指定单份计划输出路径 |
| `--revision REF` | 模型分支、40 位提交或数据集版本。可重复，每个版本单独生成计划。显式版本的默认文件名带版本与计划 ID |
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
| `--dry-run` | 离线预演下载、跳过、覆盖和路径阻断。加 `-v` 展示全部路径，重定向输出 JSON |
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
