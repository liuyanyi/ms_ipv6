# ModelScope IO · 命令与计划

下载和实验性同步 CLI 用法见 [README](../README.md)。独立私有仓的写入验证和边界见 [S0 记录](s0.md)。恢复与验收规则见[仓库同步与恢复](sync.md)。

ModelScope IO 是社区维护的 ModelScope 下载与仓库迁移工具。发行包与 CLI 使用 `ms-io`，Python 导入名为 `ms_io`。GitHub 仓库更名和 PyPI 发布单独处理。

## 先审阅，再执行

用 `download plan` 或 `sync plan` 生成本地 JSON，规划阶段只读远端。用 `show` 离线审阅后，可将原计划复制到另一台机器执行。`download` 和 `sync` 分别校验计划类型和执行参数。`download` 下的 `plan`、`test` 和 `sync` 下的 `plan`、`status` 在紧跟命令名时表示子命令。同名计划文件可用相对路径指定，例如 `./status`。

两种计划都可用 `-o FILE` 或 `--output FILE` 指定文件名。省略时写入当前目录，仓库 ID 中的 `/` 替换为 `__`。

| 计划 | 默认文件名 |
|---|---|
| 下载，未指定版本 | `{repo_type}__{repo_id}.json` |
| 同步，默认全部分支或使用 `--branches` | `sync__{源仓ID}__{plan_id前12位}.json` |
| 显式指定 `--revision` | `{model、dataset 或 sync}__{仓库ID}__{版本名}__{plan_id前12位}.json` |

版本名中的斜杠等特殊字符换为下划线，最多保留 48 个字符。文件名不含协议前缀，超过 255 个 UTF-8 字节时仅保留类型前缀与完整计划 ID。同步计划会打印实际路径。每次生成 v3 或 v4 源计划都产生新的计划 ID。可复制同一份计划到另一台机器，也可用于不同目标。恢复时保留原文件，指定原目标和分支。

### 下载到本地

```bash
ms-io download plan ms://Qwen/Qwen3-0.6B -o qwen.json
ms-io show qwen.json
ms-io download qwen.json --local-dir ./models/Qwen3-0.6B
```

下载也接受原有的 `Qwen/Qwen3-0.6B` 简写。沿用模型与数据集自动识别、显式类型选择、路径过滤和 IPv6 下载策略。下载目标目录及 DNS 选项属于执行环境。下载默认沿用 `master`。显式选择模型分支时，先解析到完整提交。旧下载计划仍可读取，缺少固定版本时注意分支移动的风险。

### 仓库间同步（实验性）

```bash
ms-io sync plan hf://example/model --revision gb202 -o gb202.json
ms-io show gb202.json
ms-io sync gb202.json ms://my-org/model-gb202 --dry-run
ms-io sync gb202.json ms://my-org/model-gb202 --workers 1
ms-io sync status gb202.json ms://my-org/model-gb202
```

中国站通过 [Git Smart HTTP](https://git-scm.com/docs/gitprotocol-http) 读取分支引用。无需安装 Git、配置额外凭据或更改命令。网络代理需要放行同站点的 `.git/info/refs` GET。配置了 `MODELSCOPE_API_TOKEN` 时，仅向本站点发送带该令牌的 OAuth2 Basic 请求头，引用查询不携带 Cookie、不跟随跳转。其他端点沿用 REST 分支列表。发布耗时的分项说明见[核验与报告](sync.md#核验与报告)。

示例中的仓库名为占位符。`sync plan` 只接受 HF 源 URI，固定源提交并筛选文件。`sync` 和 `sync status` 接受计划文件和 MS 目标 URI。规划无需 MS 凭据，预演和查询无需 HF 凭据。

| 来源 | 目标 | 范围 |
|---|---|---|
| `hf://owner/repo` | `ms://owner/repo` | 首版，仅模型仓库 |
| `ms://owner/repo` | `hf://owner/repo` | 预留，首版明确拒绝 |
| 其他组合 | 任意 | 拒绝，不推断为本地上传或双向同步 |

URI 仅标识平台与仓库。拒绝凭据、查询串、片段、额外路径和路径穿越。源分支、标签或提交由 `--revision` 指定，省略时解析源默认分支。目标必须是分支，已有仓库默认使用其默认分支，新仓默认 `master`。中国站允许在正式同步时[新建独立目标分支](sync.md#创建独立目标分支)。源站点记录在计划中，执行同步时必须一致。MS 站点由执行环境指定。恢复时还要匹配远端锁记录的目标站点、仓库和分支。

## 多分支仓库

**默认规划全部 HF 分支，执行时默认同步整份计划。** 不含标签和 PR。即使 HF 仓库只有一个分支，也生成 v4 计划。执行只使用计划中已固定的分支与提交，规划后新增的分支需要重新规划。旧计划仍按原范围执行。

```bash
ms-io sync plan hf://example/model -o multi.json
ms-io show multi.json
ms-io sync multi.json ms://my-org/model --dry-run
ms-io sync multi.json ms://my-org/model
ms-io sync status multi.json ms://my-org/model
```

| 目的 | `sync plan` 的选择参数 | 结果 |
|---|---|---|
| 同步全部分支 | 省略参数，或显式指定 `--all-branches` | 一份计划，`main → master` 优先，其余按名称排序并保持同名 |
| 同步选定分支 | `--branches main gb202 source` | 一份计划，依次写入 `master`、`gb202`、`source` |
| 重命名或消除同名冲突 | `--branches main master:hf-master gb202:blackwell` | 一份计划，目标依次为 `master`、`hf-master`、`blackwell` |
| 独立规划多个版本 | `--revision main --revision v1` | 每个版本一份计划，不能共用 `-o`。可选分支、标签或完整提交 |

三种参数 `--branches`、`--all-branches`、`--revision` 互斥。前两种从一次 HF 分支列表固定完整提交，执行时不再发现新分支。`--branches` 可重复，顺序保留。同一 HF 分支只能选择一次。目标不能重名或发生路径前缀冲突。若源仓同时有 `main` 和 `master`，需像上表示例那样显式改名。包含和排除规则对各分支相同。

**执行时只传一次目标仓库。** 省略 `--branch` 操作整份多分支计划，指定时填写计划中的 HF 源分支。下例即使写到 `blackwell`，选择时仍然使用 `gb202`。

```bash
ms-io sync plan hf://example/model --branches main gb202:blackwell -o gpu.json
ms-io sync gpu.json ms://my-org/model --branch gb202 --dry-run
ms-io sync status gpu.json ms://my-org/model --branch gb202
```

- 中国站正式启动时按映射自动创建缺失分支。新分支从独立空提交开始，不继承默认分支的文件、锁或成功记录。其他站点需已有目标分支。缺仓时须使用 `--create-private`，只有所有分支许可均可识别且一致时才可自动选用该许可，否则须传 `--license`，即使只选择了一个分支。
- 预演、状态查询和终止都不创建分支。整组预检通过后按顺序执行，共用一次读取预算，各自维护锁和成功基线。首个分支失败时停止，已发布内容保留。整组 `--resume` 会复核成功分支、接管匹配的锁并启动剩余分支。`--branch HF --resume` 只接管该分支已有的匹配锁。见[恢复条件和预算](sync.md#多分支同步)。
- 多分支的预演、执行和状态在终端显示 Rich 汇总。`show -v` 展开源文件，预演和状态用 `-v` 展开动作或差异。重定向多分支预演、执行或状态时，标准输出是一份 JSON。顶层含 `plan_id`、`source`、`target`、`branches[]`，单选仍保留数组。每行包含 `source_branch`、`target_branch`、成员 `plan_id` 和逐分支报告。预演用 `create_branches` 列出所有待创建分支。`verified` 和 `completed` 分别要求所有所选分支文件核验通过和全部完成。
- 显式使用 `--revision REF` 生成 v3 单版本计划。要保持原先只同步 HF 主分支的用法，指定 `--revision main`，如源仓主分支另有名称则替换为实际名称。单版本使用 `--target-revision` 指定 MS 目标分支，省略时使用 MS 默认分支。多分支计划的映射已经固定，不能再传 `--target-revision`。下载仍按每个 `--revision` 独立规划。参见 [FLARE 用例](../README.md#按硬件选择模型分支)。

## 命令契约

| 命令 | 行为 |
|---|---|
| `--version` | 打印版本后退出 |
| `download plan` / `sync plan` | 同步规划只访问 HF，固定源提交并识别许可。下载规划访问 MS 并探测直链。两者均不写远端 |
| `show PLAN` | 离线审阅下载或同步计划，显示文件清单及统计。v3、v4 列出许可和首轮流量上界，v4 还列出分支映射 |
| `download PLAN --local-dir DIR` | 只接受下载计划。下载到本地，默认跳过已有文件，使用 `--overwrite` 重新下载并替换 |
| `download PLAN --local-dir DIR --dry-run` | 只查看本地路径、已有文件大小及待下载字节数。允许与 `--overwrite` 合用 |
| `download test PLAN` | 只检查下载计划中的 raw 域名 AAAA 解析，不写文件。`--raw-dns` 可重复指定 |
| `sync PLAN ms://owner/repo --dry-run` | 只读预演普通启动。按目标快照列出动作、冲突和首轮读取量，不建仓、不写锁、不协商 LFS |
| `sync PLAN ms://owner/repo` | 读取 MS 目标快照和历史基线，确定文件动作，检查冲突后执行。有锁时停止。相同计划在成功提交上只读复核 |
| `sync PLAN ms://owner/repo --resume --dry-run` | 只读核对匹配的锁、原执行策略和文件。估算剩余读取量，不接管锁 |
| `sync PLAN ms://owner/repo --resume` | 使用原计划接管匹配的锁，核对已提交批次后从剩余文件继续 |
| `sync PLAN ms://owner/repo --abort` | 终止这次同步，只删除匹配的锁，保留模型文件和上次成功基线 |
| `sync status PLAN ms://owner/repo` | 只读核对范围内的目标文件，输出差异、锁和成功基线状态。文件一致返回 0，有差异或证据不足返回 2 |

### 下载预演

```bash
ms-io download model__gb202.json --local-dir ./models/gb202 --dry-run
ms-io download model__gb202.json --local-dir ./models/gb202 --overwrite --dry-run
```

`show` 统计整个计划。`download --dry-run` 仅读取计划和本地文件系统元数据，不创建下载器、目录或临时文件，不检查 DNS，不校验正文和可用空间。终端使用 Rich，大于 12 项时默认只显示异常路径。加 `-v` 展开全部文件，重定向输出完整 JSON。报告不含下载链接。

| 字段 | 含义 |
|---|---|
| `files[].action` | `DOWNLOAD` 新增，`SKIP` 已存在并跳过，`OVERWRITE` 覆盖，`BLOCKED` 路径冲突或不可用 |
| `files[].size`、`local_size`、`size_mismatch` | 计划字节数和本地字节数。未知或不存在时为 null。两边都已知但不同才标记大小不符 |
| `summary.known_download_bytes`、`unknown_download_sizes` | 仅统计新增与覆盖。已知字节总和与未知大小的文件数分别报告，不计重试 |
| `summary.skipped_size_mismatches` | 仍将跳过的大小不符文件数。正式下载默认按存在性跳过，不会自动覆盖 |

有路径阻断或将跳过大小不符的文件时 `ready=false`，返回 2。其他有效预演返回 0，非法计划等错误返回 1。大小相同也不能证明内容一致。已有分支同名文件时建议使用不同的本地目录。

### 同步参数

| 参数 | 适用范围与语义 |
|---|---|
| `-o FILE` | sync plan 可选。自动命名符合 Git 忽略的 `sync__*.json`。只执行可信来源的计划 |
| `--allow-pattern`、`--ignore-pattern` | sync plan 可重复。区分大小写，目录模式以 `/` 结尾，排除优先 |
| `--revision REF` | `sync plan` 指定 HF 分支、标签或固定提交。可重复，多版本时省略 `-o` |
| `--branches HF[:MS] ...` | `sync plan` 按给定顺序将多个分支合为一份计划，可重复使用 |
| `--all-branches` | 显式使用 `sync plan` 的默认行为，固定全部 HF 分支。`main → master`，其余同名 |
| `--branch HF` | 多分支计划只操作一个 HF 源分支。`--abort`、`--run-id`、`--overwrite-path` 必须指定所属分支 |
| `--target-revision BRANCH` | 单版本计划选择一个 MS 分支。中国站普通启动会创建显式指定的缺失分支。接管和终止时也要指定原分支 |
| `--dry-run` | 预演普通启动，或与 `--resume` 合用预演恢复。与 `--abort` 互斥。只有恢复预演可带 `--run-id` |
| `--overwrite-path PATH` | `sync` 启动时可重复。仅接受冲突或首次接管时要求内容一致的精确路径，包含目标独立删除。MS 已有文件缺少 SHA-256 时不能强制覆盖 |
| `--create-private` | 仅允许私有目标。已有公开仓和内部可见仓会停止。正式启动时带令牌两次确认缺仓后才创建。新仓默认分支为 `master` |
| `--license ID` | 仅配合 `--create-private` 指定建仓许可，显式值优先。省略时采用源计划中识别的许可 |
| `--allow-batches` | `sync` 启动时授权分批发布，中间版本可见。实际动作超出单批预算且未授权时，写入前报错 |
| `--transfer-budget SIZE` | 预演时对比首轮读取估计，执行或恢复时限制源内容读取量。所有分支、批次、线程、内联和重试共用，按整文件预留。省略时仍遵守计划上界和重试次数限制。设为 0 时不读取非空源文件，仍允许建仓、建分支、写锁、提交和核验 |
| `--workers N`、`--timeout SEC` | 同步默认 1 个传输线程，HTTP 超时默认 60 秒。下载默认 4 个线程 |
| `--resume` | 确认旧进程已经停止后恢复。锁须与原计划和当前分支头匹配，成功接管后生成新的运行 ID |
| `--abort` | 终止并解锁。下次普通启动重新检查目标。与 `--resume` 互斥，不接受传输预算或 worker 设置 |
| `--run-id RUN_ID` | 可选，仅与 `--resume` 或 `--abort` 一起使用。传入 `sync status` 中的 `lock.run_id`，若持有者已变则拒绝操作 |

`--transfer-budget` 支持非负整数字节或带 K、M、G 的十进制数，大小写均可，按 1024 进位并向下取整到字节。比如 `512K` 为 524,288 字节，`1.5G` 为 1,610,612,736 字节。恢复时按本次可用额度重新指定。

```bash
# 正常启动
ms-io sync gb202.json ms://my-org/model-gb202 --transfer-budget 1.5G

# 仅在中断并确认旧进程已停、原计划仍持锁时恢复
ms-io sync gb202.json ms://my-org/model-gb202 --resume --transfer-budget 512M
```

恢复和终止只使用原同步的目标与策略，不能再传建仓、覆盖和分批参数。新计划自动检查符合条件的[范围外 LFS 规则追加](sync.md#数据传输与发布)。如果要保留目标仓库的规则文件，在规划时用 `--ignore-pattern .gitattributes` 或筛选要同步的文件。未排除的规则文件仍按范围内文件核验。

### 只读预演

```bash
ms-io sync gb202.json ms://my-org/model-gb202 --target-revision master --dry-run --transfer-budget 1.5G
```

`show` 离线看源计划，`--dry-run` 回答按这些参数启动会发生什么，`sync status` 核对当前文件和锁。预演可使用普通启动时的分支、私有仓保护、建仓许可、逐路径覆盖、分批和预算选项。检查过程中只对 MS 发出 GET，读取元数据、分支引用和必要的 `.sync/` 控制文件。不会读取 HF 或 MS 模型正文、协商 LFS 对象、创建仓库或分支、持锁、发布或改写计划。末尾重新核对目标分支头与可见性。公开目标支持匿名预演，实际同步仍需令牌。

恢复预演使用 `sync PLAN TARGET --resume --dry-run [--run-id RUN_ID]`，可用 `--transfer-budget` 指定本次剩余额度。单分支接管必须有原计划的有效锁，不能更改建仓、覆盖和分批策略。整组恢复的 `--allow-batches` 只对尚未启动的分支生效。只读重建原动作并核对已提交文件，不接管锁、不重算源版本。如有需要逐字核对的范围外 `.gitattributes` 改动，预演给出提示，正式恢复时才读取原文。

在终端中，`sync plan`、`show` 和预演使用 Rich 展示。预演最多 12 条时直接列出全部路径，超过时默认只列 `CONFLICT`、`BLOCKED`、`EXTRA` 与执行时待核对的路径，加 `-v` 可展开。重定向或通过管道读取时，单版本 `sync plan` 与 `show` 保留制表符分隔的清单，预演提供完整 JSON，包含下列字段。

| 字段 | 解释 |
|---|---|
| `dry_run`、`ready` | `dry_run=true`。`ready=true` 表示未发现已知的阻断条件，无法保证实际写入权限、对象复用或最终核验结果 |
| `resume`、`lock`、`committed_batches` | 恢复预演列出匹配锁的 `run_id` 与已提交批数，已提交路径为 `SKIP`，`committed_batch` 保留原批次。`summary.batches` 与读取量只计剩余工作 |
| `budget_status` | `unlimited` 未传本次预算，`sufficient` 可覆盖首轮上界，`uncertain` 需复用部分 LFS 对象，`insufficient` 低于必读量。`ready=true` 仍可能为 `uncertain` |
| `target`、`baseline` | 目标地址、站点、分支、可见性和当前提交。`baseline` 为同源成功记录的计划 ID 和源提交，无可用同源记录时为 null |
| `create_branch` | 将新建独立分支时为 true，终端显示“待新建 MS 分支”，`target.commit=null`。与 `create_private` 分别报告，两者可以同时为 true |
| `create_private`、`license`、`replay` | 预计会创建私有仓时列出许可。原计划已在当前提交成功且仍能核验时 `replay=true`，全部跳过、读取量为 0 |
| `files[]` | 逐文件的 `path`、`size`、`publish`、`transfer`、`batch` 和 `reason`。首次接管同大小普通文件时标记 `require_match=true`，执行时读取 HF 才能判定是否一致 |
| `summary` | `create`、`update`、`skip`、`conflicts`、`blocked`、`extra` 为各动作的路径数。`require_match` 是待核对路径数，`batches` 仅计内容批次 |
| `summary.required_read_bytes` | 首轮必读的 HF 字节数，包括内联文件及转为 MS LFS 的普通文件。即使对象可复用，后者也要读取一次 |
| `summary.pending_lfs_bytes` | 等待 MS 协商的 HF LFS 字节数。相同对象只计一次，跳过和计划内重复引用不再计入 |
| `summary.read_upper_bytes` | 上两项之和。只统计已安排批次的文件，排除冲突与阻断路径。解决冲突后重新预演。重试、编码开销和控制文件不计在内 |
| `transfer_budget`、`needs_allow_batches`、`issues`、`warnings` | 本次读取预算、是否仍需授权分批、阻断原因和风险提醒 |

没有已知阻断时返回 0。冲突、证据不足、会导致严格核验失败的目标独有文件、未授权的必要分批或预算低于必读量时仍输出预演报告，返回 2。预算落在必读量和首轮上界之间时提示复用风险。普通预演遇锁、恢复预演缺锁或锁不匹配、权限不足、目标移动、私有仓保护不满足、缺仓未授权或建仓许可不明时停止并返回 1。命令行参数错误返回 2。

范围内的目标独有文件 `EXTRA` 会保留并阻止发布。请先核对范围，必要时使用 `--ignore-pattern` 重新规划。`--overwrite-path` 不会删除目标独有文件。冲突和建仓初始化提示均先给出预演命令。

预演不会保留目标快照或授权下次写入。确认后保留原选项并去掉 `--dry-run`，正式启动会重新核对目标。即使全部文件为 `SKIP`，首次同步仍可能写入成功基线。`--transfer-budget 0` 也允许写入。

### 新建私有仓库的许可

```bash
ms-io sync plan hf://Qwen/Qwen3-0.6B --revision main --allow-pattern config.json -o sync__new.json
ms-io show sync__new.json
ms-io sync sync__new.json ms://my-org/new-model --create-private
```

规划从同一次 HF 版本查询中读取 `cardData.license` 和 `license:` 标签。只有单一、无冲突且能映射到 ModelScope 具体许可的标识才自动采用，例如 [HF 模型卡许可](https://huggingface.co/docs/hub/repositories-licenses) 中的 `apache-2.0` 对应 `Apache-2.0`。单元素列表也可识别。未声明、多许可、字段冲突、`other` 或未知标识均记为 `null`，仍能生成计划。只有确需建仓时才要求核对源许可并在执行命令中用 `--license ID` 指定。工具不会下载 README 或 LICENSE 推测许可，也不会默认填入 Apache-2.0。

多分支计划逐一识别许可，所有分支均可识别且一致时才自动采用。审阅 `license` 后再执行。计划中的许可参与计划 ID 计算，显式 `--license` 优先。已有仓库的权限和许可不变。指定 `--create-private` 后，目标若已存在且为公开或内部可见仓，预演和启动都会在列目录前拒绝。目标为已有私有仓时无需提供建仓许可。仓库中的 LICENSE 文件仍按路径筛选和普通文件规则同步。

新建仓库后先确认私有可见性。若要另建独立分支，默认分支上的初始化文件原样保留，内容同步只触及新分支。使用默认分支时检查初始化内容。平台初始化文件全在范围外时，以实际初始提交为起点继续。范围内存在初始化文件、出现控制记录或权限不符时停止，保留原状。此时可能已建好仓库，本次尚未提交文件或锁。先按提示用 `sync status` 核对。确认无锁且允许覆盖相应冲突后，给普通启动命令逐个加 `--overwrite-path PATH`，可以先带 `--dry-run` 复核。不要使用 `--resume`。

### 站点与凭据

跨机带走原始 JSON 即可，计划不含正文和凭据。源规划只需访问 HF，目标预演和查询只需访问 MS。正式发布和恢复需要访问 HF 文件分发地址、MS 及上传站点。接手机器需单独配置访问令牌和网络。锁记录不表示进程仍存活。接管后换用新锁 ID，再次中断时重新查询 `status`。

执行端从当前环境读取 `HF_ENDPOINT` 和 `MODELSCOPE_ENDPOINT`，默认分别为 `https://huggingface.co` 与 `https://modelscope.cn`。两端只接受可信 HTTPS 站点。令牌随各自站点请求发送。跨域 GET 和 HEAD 不自动转发凭据，PUT 与 POST 不跟随重定向。若服务要求向单独的上传站点发送 MS 令牌，须独立核实站点后在执行环境显式设置 `MODELSCOPE_LFS_ENDPOINT`，不得从计划或签名链接推断。中国站私有仓实测值为 `https://lfs.modelscope.cn`。该配置也限定 Git LFS 下载授权可用于哪个站点的 HEAD 请求。

### 文件核验与退出码

`sync status` 只访问 MS，将目标分支当前快照与计划固定的 HF 源文件逐一对比。它不会刷新源版本、发布文件、解锁或推进成功基线。它只读取 MS 元数据与 `.sync/` 控制记录。中国站缺少指定分支，或带令牌确认目标仓库不存在时，报告 `branch_exists=false`、`commit=null`，所选文件全部缺失，返回 2。仅缺分支时保留仓库 `target.visibility`，缺仓时此字段为 null。当前分支存在时报告 `branch_exists=true`。正式同步结果的 `branch_created` 表示本次是否新建了独立分支。

```bash
ms-io sync status gb202.json ms://my-org/model-gb202
```

目标文件的大小和 SHA-256 取自 MS API。HF LFS 文件的预期摘要保存在计划中。HF 普通文件的预期摘要在上传时由源字节计算，随批次写入锁，成功后由本计划的清单提供。首次执行前、尚未完成的批次或终止后，普通文件即使同名同大小也可能列入 `unverifiable`。MS 缺少文件摘要时不会回读模型文件。`unverifiable_reasons` 按路径区分 `missing_source_digest`（缺少源摘要）、`missing_target_digest`（缺少 MS 摘要）、`missing_both_digests`（两者均缺）。终端提示给出中文原因。

单版本 `sync status` 和正式 `sync PLAN ms://owner/repo` 在标准输出提供 JSON。多分支在终端显示汇总，重定向时输出 JSON，以下逐分支字段位于 `branches[]`。错误和下一步操作提示写到标准错误。逐分支的 `completed=true` 同时要求 `verified=true`、`baseline_recorded=true` 和 `lock=null`。文件全部一致时 `verified=true`，退出码为 0。缺失、多出、内容不同或无法核验时仍输出报告，退出码为 2。同步中断后尚有缺失文件时也会返回 2，脚本应继续读取报告中的锁信息。执行或协议错误返回 1，命令参数错误由 argparse 返回 2。启动时已知的冲突在发布前列出并停止。首次接管同大小普通文件时，只有执行中读到源内容才能发现摘要差异，此时可能已持锁。

每个分支 `sync status` 中的 `baseline_recorded` 表示本计划的成功记录是否对应当前提交。后续手工提交可使 `completed=false`，即使原计划当时已成功。`lock` 为空表示当前未见锁。有锁时，`lock.matches_plan` 表示锁与计划和目标分支头能否对应，进程是否仍在运行需另行确认。即使所有文件一致，也可能尚未提交成功记录并解锁。`target_moved` 表示目标相对本次同步起点的变化，尚未绑定目标时为 null。`committed_batches` 无法确认时为 null，`uncommitted_blobs` 为 unknown。终止成功返回 `aborted=true`、`completed=false`，`released` 为移除的锁持有者 ID。

CLI 只在能够确认锁与本计划匹配时给出带 `--run-id` 的接管或终止命令。提交结果未确认时先查 `status`。确认旧进程已停后再操作。提示中的命令保留计划、目标和已知分支，在 Windows 使用 PowerShell 引用，在其他平台使用 POSIX shell 引用。若使用 uv 加载凭据，复制时沿用原来的 `uv run --no-sync --env-file .env` 前缀。按可用额度调整读取预算。

同步计划固定源提交。源分支移动不影响当前执行，追踪新版本需要再次生成计划。首次执行时选择目标。执行期间目标发生意外变化时停止，并在可用时报告变化路径。恢复采用[文件级续传](sync.md#文件级续传)，核对已提交批次并重新确认完整对象。未传完且仍需上传的文件从头重传。恢复不重新解析 HF 分支，也不会按最新目标重新安排已确认的批次。

### WSL 网络

在 WSL 的 NAT 模式下，Windows 的 127.0.0.1 不能直接当作 Linux 的代理地址。本机代理允许通过宿主网关访问 10808 端口。可在 WSL 的项目目录临时运行以下只读检查。换机器时先核对端口、网络模式和可信代理地址。

```bash
(
  gateway=$(ip -4 route show default | awk 'NR == 1 {print $3}')
  test -n "$gateway" || exit 1
  unset http_proxy https_proxy HTTP_PROXY all_proxy ALL_PROXY no_proxy
  export HTTPS_PROXY="http://$gateway:10808"
  export NO_PROXY="localhost,127.0.0.1,modelscope.cn,.modelscope.cn"
  ms-io sync plan hf://Qwen/Qwen3-0.6B --revision c1899de289a04d12100db370d81485cdf75e47ca --allow-pattern tokenizer.json --allow-pattern model.safetensors -o sync__proxy.json &&
  ms-io sync status sync__proxy.json ms://Qwen/Qwen3-0.6B
)
```

这里 HF 使用代理，MS 中国站及其子域直连。括号限制环境修改的作用域。示例要求 Linux 环境已安装 ms-io，只访问公开仓库，无需令牌。使用其他 MS 站点时应单独确认其直连域名。不要把本机网关、代理凭据或临时链接写入计划。

## 计划格式与兼容性

下载与同步共享外层字段，按 `kind` 校验各自的必填信息。以下为单版本同步源计划的字段。

| 字段 | 约束 |
|---|---|
| `schema_version`、`kind` | 单版本同步计划为 `3`、`sync`，下载计划仍为 `1`、`download`。拒绝未知版本与类型 |
| `plan_id`、`created_at` | 对规范 JSON 求 SHA-256，排除摘要自身与派生统计。v3 纳入微秒精度的创建时间，区分重新规划与原计划重放。摘要用于检错，不能替代签名 |
| `source` | HF URI、站点、仓库类型、用户引用与固定提交 |
| `license` | 从该版本元数据识别出的建仓许可。不能唯一确定时为 null |
| `scope` | 区分大小写的包含和排除规则，排除优先 |
| `files` | 相对路径、HF 元数据、预计的 MS 存储类型与传输方式。源证据不足时标记 BLOCKED |
| `summary` | 文件数、原始总大小、首轮读取与上传上界、阻断项数量 |

**多分支源计划为 `4`、`sync`。** 顶层 `source` 只含 HF 仓库、站点与类型。各成员共用 `scope` 和 `created_at`。`branches[]` 按执行顺序保存 `source_branch`、`target_branch`、`commit`、`license`、`files`、`summary`、`plan_id`。按成员还原 v3 源计划，独立校验其清单和摘要。顶层汇总分支数和各成员统计，许可不唯一或无法识别时为 null。外层摘要覆盖除自身外的所有字段，包括映射、顺序与统计。新计划不会把目标仓库地址写进文件。

使用 UTF-8 JSON。计算摘要前按路径排序，拒绝重复键、重复路径和文件目录冲突。执行前复算摘要，按清单重建传输估计与统计。源计划不含 MS 地址、目标快照、历史基线、覆盖许可或发布批次，执行时不会改写本地计划。

`files[].source.storage` 区分 HF Git 与 LFS。`files[].storage` 表示预计的 MS 存储方式。普通文件记录 Git 对象 ID、大小及 `sha256=null`，执行时校验原始字节并计算摘要。对首次接管的同名同大小普通文件，执行时要求源摘要与 MS 目标摘要一致，除非已显式授权覆盖。

`logical_bytes` 累计所选源文件字节。两个 `*_upper_bytes` 仅统计首轮模型原始字节，不含 Base64、JSON、控制文件和重试。普通文件逐路径计入上界。HF LFS 写到 MS LFS 时，同一分支内的同一对象按完整大小估算一次，重复路径记为 `REUSE`。首次引用的 `UNKNOWN` 在执行中根据实际目标和协商结果确定。

执行时固定 MS 分支、可见性、起始提交、旧基线和范围外文件，按三方比较计算发布策略。锁与成功记录中的 `binding` 保存目标起点、策略、批次数与执行摘要，支持[跨机恢复](sync.md#文件级续传)。同一份源计划在不同目标上的锁和成功记录相互独立。

**兼容已有同步计划。** v1、v2 已固定目标仓库，可用 `ms-io sync PLAN --dry-run` 预演，继续使用 `ms-io sync PLAN`、`ms-io sync status PLAN`、`ms-io sync PLAN --resume` 和 `ms-io sync PLAN --abort`。不能追加目标地址或更换策略。保留原计划 ID、动作、批次和预算。v1 可能已包含普通文件摘要，仍按原决定跳过。处理完旧锁后，可重新生成 v3 单版本或 v4 多分支源计划。

运行时限额可小于计划估算。每次读取 HF 文件前，在所有线程间共同预留该文件的原始字节数。HF LFS 对象在读取前已确认可复用时不占用预算。HF 普通文件即使随后由 MS 引用已有对象也计入预算，从暂存文件重试 PUT 不重复计费。失败或中途断开后保留该次预留，防止并发重试超额。预算不足会停止，已有锁和已提交的批次保留。跨进程接管使用新的限额，使用者需按剩余流量指定。调整该选项不改变计划 ID。

计划不包含令牌、临时签名 URL、运行进度或机器专属缓存路径。凭据从执行环境读取，兼容 `MODELSCOPE_API_TOKEN`、`HUGGINGFACE_API_TOKEN` 和 `HF_TOKEN`。不同站点隔离凭据，跨域跳转不得自动转发令牌。并发、超时和缓冲预算不影响计划身份。

## 实现边界

沿用 Python、uv 和现有下载模块。共享平台访问、路径过滤、摘要和计划读写。下载执行器负责本地文件与 IPv6，仓库同步执行器负责远端发布。差异计算只消费快照与策略，可离线测试。首版不引入 SQLite、常驻服务或通用存储插件系统。
